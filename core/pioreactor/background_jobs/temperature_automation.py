# -*- coding: utf-8 -*-
from contextlib import suppress
from threading import Event
from threading import RLock
from time import sleep
from typing import Any
from typing import cast

import click
from pioreactor import bioreactor
from pioreactor import error_codes
from pioreactor import exc
from pioreactor import hardware
from pioreactor import structs
from pioreactor import types as pt
from pioreactor import whoami
from pioreactor.automations.base import AutomationJob
from pioreactor.logging import create_logger
from pioreactor.structs import Temperature
from pioreactor.utils import clamp
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.pwm import PWM
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.utils.timing import to_datetime
from pioreactor.whoami import get_pioreactor_model


class classproperty(property):
    def __get__(self, obj: object, objtype: type | None = None) -> Any:
        assert self.fget is not None
        return self.fget(objtype)


def is_20ml_v1() -> bool:
    return (
        get_pioreactor_model().model_name.startswith("pioreactor_20ml")
        and get_pioreactor_model().model_version == "1.0"
    )


class TemperatureAutomationJob(AutomationJob):
    """
    This is the super class that Temperature automations inherit from.
    The `execute` function, which is what subclasses will define, is updated every time a new temperature is computed.
    Temperatures are updated every `INFERENCE_EVERY_N_SECONDS` seconds.

    To change setting over MQTT:

    `pioreactor/<unit>/<experiment>/temperature_automation/<setting>/set` value

    """

    @classproperty
    def INFERENCE_SAMPLES_EVERY_T_SECONDS(cls) -> float:
        return 5.0

    @classproperty
    def MAX_TEMP_TO_REDUCE_HEATING(cls) -> float:
        return get_pioreactor_model().max_temp_to_reduce_heating

    @classproperty
    def MAX_TEMP_TO_DISABLE_HEATING(cls) -> float:
        return get_pioreactor_model().max_temp_to_disable_heating

    @classproperty
    def MAX_TEMP_TO_SHUTDOWN(cls) -> float:
        return get_pioreactor_model().max_temp_to_shutdown

    @classproperty
    def INFERENCE_N_SAMPLES(cls) -> int:
        return 29 if is_20ml_v1() else 21

    @classproperty
    def INFERENCE_EVERY_N_SECONDS(cls) -> float:
        return 225.0 if is_20ml_v1() else 200.0

    latest_temperature = None
    previous_temperature = None

    automation_name = "temperature_automation_base"  # is overwritten in subclasses
    job_name = "temperature_automation"

    published_settings: dict[str, pt.PublishableSetting] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        # this registers all subclasses of TemperatureAutomationJob
        if (
            hasattr(cls, "automation_name")
            and getattr(cls, "automation_name") != "temperature_automation_base"
        ):
            available_temperature_automations[cls.automation_name] = cls

    def __init__(
        self,
        unit: pt.Unit,
        experiment: pt.Experiment,
        **kwargs: Any,
    ) -> None:
        super(TemperatureAutomationJob, self).__init__(unit, experiment)

        self.add_to_published_settings(
            "temperature", {"datatype": "Temperature", "settable": False, "unit": "℃"}
        )

        self.add_to_published_settings(
            "heater_duty_cycle",
            {"datatype": "float", "settable": False, "unit": "%"},
        )

        self._exit_event = Event()
        # Guards _requested_heater_duty_cycle, _inferring and every write to the heater PWM.
        # Reentrant because lifecycle hooks and safety checks can nest heater updates.
        self._heater_state_lock = RLock()

        if not hardware.is_heating_pcb_present():
            self.clean_up()
            raise exc.HardwareNotFoundError("Heating PCB must be attached to Pioreactor HAT")

        if whoami.is_testing_env():
            from pioreactor.utils.mock import MockTMP1075 as TMP1075
        else:
            from pioreactor.utils.temps import TMP1075  # type: ignore

        # the model can't change while this job runs, so don't re-read it for every temperature sample.
        self._max_temp_to_shutdown = self.MAX_TEMP_TO_SHUTDOWN
        self._max_temp_to_disable_heating = self.MAX_TEMP_TO_DISABLE_HEATING
        self._max_temp_to_reduce_heating = self.MAX_TEMP_TO_REDUCE_HEATING

        self.inference_total_time = self.INFERENCE_SAMPLES_EVERY_T_SECONDS * self.INFERENCE_N_SAMPLES
        assert self.INFERENCE_EVERY_N_SECONDS > self.inference_total_time
        # PWM is on for (INFERENCE_EVERY_N_SECONDS - inference_total_time) seconds
        # the ratio of time a PWM is on is equal to (INFERENCE_EVERY_N_SECONDS - inference_total_time) / INFERENCE_EVERY_N_SECONDS

        # heater_duty_cycle is the power on the heater right now (published).
        # _requested_heater_duty_cycle is the power the automation (or a safety check) asked for.
        # Pausing and inference change only the former, so there is nothing to save and restore.
        self.heater_duty_cycle = 0.0
        self._requested_heater_duty_cycle = 0.0
        self._inferring = False
        self._reduced_heating_this_inference = False
        self.pwm = self.setup_pwm()

        self.heating_pcb_tmp_driver = TMP1075(address=hardware.get_temp_address())

        self.latest_temperature_at = current_utc_datetime()

    def __post__init__(self) -> None:
        # Timers can trigger execute(), so start them only after subclass __init__ has finished.
        self.read_external_temperature_timer = RepeatedTimer(
            53,
            self.read_external_temperature,
            job_name=self.job_name,
            run_immediately=False,
            logger=self.logger,
        ).start()

        self.publish_temperature_timer = RepeatedTimer(
            int(self.INFERENCE_EVERY_N_SECONDS),
            self.infer_temperature,
            job_name=self.job_name,
            run_after=self.INFERENCE_EVERY_N_SECONDS
            - self.inference_total_time,  # This gives an automation a "full" PWM cycle to be on before an inference starts.
            run_immediately=True,
        ).start()

        super().__post__init__()

    def on_init_to_ready(self) -> None:
        if whoami.is_testing_env() or self.seconds_since_last_active_heating() >= 10:
            # if we turn off heating and turn on again, without some sort of time to cool, the first temperature looks wonky
            self.temperature = Temperature(
                temperature=self.read_external_temperature(),
                timestamp=current_utc_datetime(),
            )

            self._set_latest_temperature(self.temperature)

    @staticmethod
    def seconds_since_last_active_heating() -> float:
        with local_intermittent_storage("temperature_and_heating") as cache:
            if "last_heating_timestamp" in cache:
                return (
                    current_utc_datetime() - to_datetime(cast(str, cache["last_heating_timestamp"]))
                ).total_seconds()
            else:
                return 1_000_000

    def turn_off_heater(self) -> None:
        self._update_heater(0)
        self.pwm.clean_up()

        # we re-instantiate it as some other process may have messed with the channel.
        self.pwm = self.setup_pwm()
        self.pwm.change_duty_cycle(0)
        self.pwm.clean_up()

    def update_heater(self, new_duty_cycle: float) -> bool:
        """
        Request a new heater duty cycle. During a temperature inference or while paused the heater
        stays off, and the request is applied when that ends. Will not update if another task has
        locked the heater's PWM channel.

        Returns true if the request was accepted, else returns false
        """

        if not self.pwm.is_locked():
            return self._update_heater(new_duty_cycle)
        else:
            return False

    def update_heater_with_delta(self, delta_duty_cycle: float) -> bool:
        """
        Change the requested heater duty cycle by `delta_duty_cycle` amount. See `update_heater`.
        """
        return self.update_heater(self._requested_heater_duty_cycle + delta_duty_cycle)

    def read_external_temperature(self) -> float:
        return self._check_if_exceeds_max_temp(self._read_external_temperature())

    ########## Private & internal methods

    def _read_external_temperature(self) -> float:
        """
        Read the current temperature from our sensor, in Celsius
        """
        running_sum, running_count = 0.0, 0
        try:
            # check temp is fast, let's do it a few times to reduce variance.
            for i in range(6):
                running_sum += self.heating_pcb_tmp_driver.get_temperature()
                running_count += 1
                sleep(0.05)

        except OSError as e:
            self.logger.debug(e, exc_info=True)
            raise exc.HardwareNotFoundError(
                "Is the Heating PCB attached to the Pioreactor HAT? Unable to find temperature sensor."
            )

        averaged_temp = running_sum / running_count

        with local_intermittent_storage("temperature_and_heating") as cache:
            cache["heating_pcb_temperature"] = averaged_temp
            cache["heating_pcb_temperature_at"] = current_utc_timestamp()

        return averaged_temp

    def _update_heater(self, new_duty_cycle: float) -> bool:
        with self._heater_state_lock:
            self._requested_heater_duty_cycle = clamp(0.0, round(float(new_duty_cycle), 2), 100.0)
            return self._apply_heater()

    def _apply_heater(self) -> bool:
        # The heater is off while inferring, paused or shutting down; otherwise it runs at the requested power.
        with self._heater_state_lock:
            heater_may_run = (
                self.state in (self.INIT, self.READY)
                and not self._inferring
                and not self._exit_event.is_set()
            )
            return self._set_heater_pwm(self._requested_heater_duty_cycle if heater_may_run else 0.0)

    def _set_heater_pwm(self, duty_cycle: float) -> bool:
        if self.pwm.is_cleaned_up:
            return False

        try:
            self.pwm.change_duty_cycle(duty_cycle)
        except (exc.PWMError, ValueError):
            if self.pwm.is_cleaned_up:
                return False
            raise
        finally:
            # PWM records an applied change before publishing its own telemetry.
            # A signal handler can finish disconnecting the job during that write.
            if self.state != self.DISCONNECTED:
                self.heater_duty_cycle = self.pwm.duty_cycle

        if self.heater_duty_cycle == 0.0:
            with local_intermittent_storage("temperature_and_heating") as cache:
                cache["last_heating_timestamp"] = current_utc_timestamp()

        return True

    def _check_if_exceeds_max_temp(self, temp: float) -> float:
        if temp > self._max_temp_to_shutdown:
            self.logger.error(
                f"Temperature of heating surface has exceeded {self._max_temp_to_shutdown}℃ - currently {temp}℃. This is beyond our recommendations. Shutting down Raspberry Pi to prevent further problems. Take caution when touching the heating surface and wetware."
            )
            self._update_heater(0)

            self.blink_error_code(error_codes.PCB_TEMPERATURE_TOO_HIGH)

            from subprocess import call

            call("sudo shutdown now --poweroff", shell=True)

        elif temp > self._max_temp_to_disable_heating:
            self.blink_error_code(error_codes.PCB_TEMPERATURE_TOO_HIGH)

            self.logger.warning(
                f"Temperature of heating surface has exceeded {self._max_temp_to_disable_heating}℃ - currently {temp}℃. This is beyond our recommendations. The heating PWM channel will be forced to 0. Take caution when touching the heating surface and wetware."
            )

            self._update_heater(0)

        elif temp > self._max_temp_to_reduce_heating:
            self.logger.debug(
                f"Temperature of heating surface has exceeded {self._max_temp_to_reduce_heating}℃ - currently {temp}℃. This is close to our maximum recommended value. The heating PWM channel will be reduced to 90% its current value. Take caution when touching the heating surface and wetware."
            )

            with self._heater_state_lock:
                # an inference samples the temperature many times in a row: reduce once per inference, not per sample.
                if not (self._inferring and self._reduced_heating_this_inference):
                    self._reduced_heating_this_inference = self._inferring
                    self._update_heater(self._requested_heater_duty_cycle * 0.9)

        return temp

    def on_disconnected(self) -> None:
        super().on_disconnected()
        self._exit_event.set()

        with suppress(AttributeError):
            self.publish_temperature_timer.cancel()
            self.read_external_temperature_timer.cancel()

        # this comes after, in case the automation changes dc after publishing the temp.
        with suppress(AttributeError):
            with self._heater_state_lock:
                self.turn_off_heater()

    def on_sleeping(self) -> None:
        super().on_sleeping()
        self.publish_temperature_timer.pause()
        # turns the heater off but keeps the requested power for when we resume.
        self._apply_heater()

    def on_sleeping_to_ready(self) -> None:
        super().on_sleeping_to_ready()
        self.publish_temperature_timer.unpause()

    def on_ready(self) -> None:
        super().on_ready()
        # resume at the requested power after a pause (the state is READY only once this hook runs).
        self._apply_heater()

    def setup_pwm(self) -> PWM:
        hertz = 16  # technically this doesn't need to be high: it could even be 1hz. However, we want to smooth it's
        # impact (mainly: current sink), over the second. Ex: imagine freq=1hz, dc=40%, and the pump needs to run for
        # 0.3s. The influence of when the heat is one on the pump can be significant in a power-constrained system.
        heater_channel = hardware.get_heater_pwm_channel()
        pin = hardware.get_pwm_to_pin_map()[heater_channel]
        pwm = PWM(
            pin,
            hertz,
            unit=self.unit,
            experiment=self.experiment,
            pub_client=self.pub_client,
            logger=self.logger,
        )
        pwm.start(0)
        return pwm

    @staticmethod
    def _get_room_temperature() -> float:
        # The legacy estimator assumes 22 °C unless a subclass provides an ambient source.
        return 22.0

    def infer_temperature(self) -> None:
        """
        1. turn off heater, keeping the requested power
        2. start recording temperatures from the sensor
        3. After collected M samples, pass to a model to approx temp
        4. assign temp to publish to ../temperature
        5. turn the heater back on at the requested power (which safety checks or the automation may have changed)
        """

        # this will pause heating for (N_sample_points * time_between_samples) seconds
        N_sample_points = self.INFERENCE_N_SAMPLES
        time_between_samples = self.INFERENCE_SAMPLES_EVERY_T_SECONDS

        features: dict[str, Any] = {}

        # figure out a better way to estimate this... luckily inference is not too sensitive to this parameter.
        # users can override this function with something more accurate later.
        features["room_temp"] = self._get_room_temperature()

        # the amount of liquid in the vial is a factor!
        features["volume"] = bioreactor.get_bioreactor_value(self.experiment, "current_volume_ml")

        # turn off active heating, and start recording decay
        with self._heater_state_lock:
            # add how much heat/energy we just applied
            features["previous_heater_dc"] = self.heater_duty_cycle
            self._inferring = True
            self._reduced_heating_this_inference = False
            self._apply_heater()

        time_series_of_temp = []

        try:
            for i in range(N_sample_points):
                time_series_of_temp.append(self.read_external_temperature())
                sleep(time_between_samples)

                if self._exit_event.is_set():
                    # if our state changes in this loop, exit. Note that the finally block is still called.
                    return

        finally:
            # update heater first before publishing the temperature. Why? A downstream process
            # might listen for the updating temperature, and update the heater (pid_thermostat),
            # and if we update here too late, we may overwrite their changes.
            with self._heater_state_lock:
                self._inferring = False
                self._apply_heater()

        features["time_series_of_temp"] = time_series_of_temp
        self.logger.debug(f"{features=}")

        model = get_pioreactor_model()
        try:
            if model.model_name.startswith("pioreactor_20ml"):
                if model.model_version == "1.0":
                    inferred_temperature = self.approximate_temperature_20_1_0(features)
                elif model.model_version >= "1.1":
                    inferred_temperature = self.approximate_temperature_20_2_0(features)
            elif model.model_name.startswith("pioreactor_40ml"):
                inferred_temperature = self.approximate_temperature_20_2_0(features)
            else:
                self.logger.warning(
                    "Approximating temperature inference for non-pioreactor models using pioreactor_40ml."
                )
                inferred_temperature = self.approximate_temperature_20_2_0(features)

            self.temperature = Temperature(
                temperature=round(inferred_temperature, 2),
                timestamp=current_utc_datetime(),
            )
            self._set_latest_temperature(self.temperature)

        except Exception as e:
            self.logger.debug(e, exc_info=True)
            self.logger.error(e)

    @staticmethod
    def approximate_temperature_20_1_0(features: dict[str, Any]) -> float:
        """
        models

            temp = b * exp(p * t) + c * exp(q * t) + room_temp

        Reference
        -------------
        https://www.scribd.com/doc/14674814/Regressions-et-equations-integrales
        page 71 - 72


        Extensions
        --------------

        1. It's possible that we can determine if the vial is in the sleeve by examining the heat loss coefficient.
        2. We have prior information about what p, q are => we have prior information about A, B. We use this.
           From the equations, B = p + q, A = -p * q, so weak prior in B ~ Normal(-0.143, ...), A = Normal(-0.00042, ....)
        3. Room temp has a moderate impact on inference: ~0.30C over a wide range of values
        """

        if features["previous_heater_dc"] == 0:
            return features["time_series_of_temp"][-1]

        import numpy as np
        from numpy import exp

        times_series = features["time_series_of_temp"]
        room_temp = features["room_temp"]
        n = len(times_series)
        y = np.array(times_series) - room_temp
        x = np.arange(n)  # scaled by factor of 1/10 seconds

        # first regression
        S = np.zeros(n)
        SS = np.zeros(n)
        for i in range(1, n):
            S[i] = S[i - 1] + 0.5 * (y[i - 1] + y[i]) * (x[i] - x[i - 1])
            SS[i] = SS[i - 1] + 0.5 * (S[i - 1] + S[i]) * (x[i] - x[i - 1])

        # priors chosen based on historical data, penalty values pretty arbitrary, note: B = p + q, A = -p * q
        A_penalizer, A_prior = 100.0, -0.0012
        B_penalizer, B_prior = 50.0, -0.325

        M1 = np.array(
            [
                [
                    (SS**2).sum() + A_penalizer,
                    (SS * S).sum(),
                    (SS * x).sum(),
                    (SS).sum(),
                ],
                [(SS * S).sum(), (S**2).sum() + B_penalizer, (S * x).sum(), (S).sum()],
                [(SS * x).sum(), (S * x).sum(), (x**2).sum(), (x).sum()],
                [(SS).sum(), (S).sum(), (x).sum(), n],
            ]
        )
        Y1 = np.array(
            [
                (y * SS).sum() + A_penalizer * A_prior,
                (y * S).sum() + B_penalizer * B_prior,
                (y * x).sum(),
                y.sum(),
            ]
        )

        try:
            A, B, _, _ = np.linalg.solve(M1, Y1)
        except np.linalg.LinAlgError:
            raise ValueError(f"Error in temperature inference. {x=}, {y=}")

        if (B**2 + 4 * A) < 0:
            # something when wrong in the data collection - the data doesn't look enough like a sum of two expos
            raise ValueError(f"Error in temperature inference. {x=}, {y=}")

        p = 0.5 * (
            B + np.sqrt(B**2 + 4 * A)
        )  # usually p ~= -0.0000 to -0.0100, but is a function of the temperature (Recall it describes the heat loss to ambient)
        q = 0.5 * (
            B - np.sqrt(B**2 + 4 * A)
        )  # usually q ~= -0.130 to -0.160, but is a not really a function of the temperature. Oddly enough, it looks periodic with freq ~1hr...

        # second regression
        M2 = np.array(
            [
                [exp(2 * p * x).sum(), exp((p + q) * x).sum()],
                [exp((q + p) * x).sum(), exp(2 * q * x).sum()],
            ]
        )
        Y2 = np.array([(y * exp(p * x)).sum(), (y * exp(q * x)).sum()])
        try:
            b, c = np.linalg.solve(M2, Y2)
        except np.linalg.LinAlgError:
            raise ValueError(f"Error in temperature inference. {x=}, {y=}")

        alpha, beta = b, p

        # this weighting is from evaluating the "average" temp over the period: 1/n int_0^n R + a*exp(b*s) ds
        # cast from numpy float to python float
        return float(room_temp + alpha * exp(beta * n))
        # return float(room_temp + alpha * (exp(beta * n) - 1)/(beta * n))

    @staticmethod
    def approximate_temperature_20_2_0(features: dict[str, Any]) -> float:
        """
        This uses linear regression from historical data
        """
        if features["previous_heater_dc"] == 0:
            return features["time_series_of_temp"][-1]

        X = [features["previous_heater_dc"]] + features["time_series_of_temp"]

        # normalize to ~1.0, as we do this in training.
        X = [x / 35.0 for x in X]

        # add in non-linear features
        X.append(X[1] ** 2)
        X.append(X[20] * X[0])

        coefs = [
            -1.37221255e01,
            1.50807347e02,
            1.52808570e01,
            -7.17124615e01,
            -8.15352596e01,
            -5.82053398e01,
            -8.49915201e01,
            -3.69729300e01,
            -8.51994806e-02,
            1.12635670e01,
            3.37434235e01,
            3.36348041e01,
            4.25731033e01,
            6.72551219e01,
            8.37883314e01,
            6.29508694e01,
            4.95735854e01,
            1.86594862e01,
            3.12848519e-01,
            -3.82815596e01,
            -5.62834504e01,
            -9.27840943e01,
            -7.62113224e00,
            8.18877406e00,
        ]

        intercept = -6.171633633597331

        def dot_product(vec1: list[float], vec2: list[float]) -> float:
            if len(vec1) != len(vec2):
                raise ValueError(f"Vectors must be of the same length. Got {len(vec1)=}, {len(vec2)=}")
            return sum(x * y for x, y in zip(vec1, vec2))

        return dot_product(coefs, X) + intercept

    def _set_latest_temperature(self, temperature: structs.Temperature) -> None:
        # Note: this doesn't use MQTT data (previously it use to)
        self.previous_temperature = self.latest_temperature
        self.latest_temperature = temperature.temperature
        self.latest_temperature_at = temperature.timestamp

        if self.state == self.READY or self.state == self.INIT:
            self.run_once(
                wait_for_ready=False,
                allowed_states=(self.READY, self.INIT),
            )

        return


class TemperatureAutomationJobContrib(TemperatureAutomationJob):
    automation_name: str


def start_temperature_automation(
    automation_name: str,
    unit: str | None = None,
    experiment: str | None = None,
    **kwargs: Any,
) -> TemperatureAutomationJob:
    from pioreactor.automations import temperature  # noqa: F401

    unit = unit or whoami.get_unit_name()
    experiment = experiment or whoami.get_assigned_experiment_name(unit)
    try:
        klass = available_temperature_automations[automation_name]
    except KeyError:
        raise KeyError(
            f"Unable to find {automation_name}. Available automations are {list(available_temperature_automations.keys())}"
        )

    try:
        return klass(
            unit=unit,
            experiment=experiment,
            automation_name=automation_name,
            **kwargs,
        )

    except exc.JobPresentError:
        raise
    except Exception as e:
        logger = create_logger("temperature_automation", experiment=experiment)
        logger.error(e)
        logger.debug(e, exc_info=True)
        raise e


available_temperature_automations: dict[str, type[TemperatureAutomationJob]] = {}


@click.command(
    name="temperature_automation",
    context_settings=dict(ignore_unknown_options=True, allow_extra_args=True),
)
@click.option(
    "--automation-name",
    help="set the automation of the system: silent, etc.",
    show_default=True,
    required=True,
)
@click.pass_context
def click_temperature_automation(ctx: click.Context, automation_name: str) -> None:
    """
    Start an Temperature automation
    """
    with start_temperature_automation(
        automation_name=automation_name,
        **{ctx.args[i][2:].replace("-", "_"): ctx.args[i + 1] for i in range(0, len(ctx.args), 2)},
    ) as ta:
        ta.block_until_disconnected()
