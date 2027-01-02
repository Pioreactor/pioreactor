# -*- coding: utf-8 -*-
from __future__ import annotations

from contextlib import suppress
from math import isfinite
from statistics import median
from threading import RLock
from time import sleep
from time import time
from typing import cast
from typing import override
from typing import Sequence

import click
import pioreactor.types as pt
from pioreactor import error_codes
from pioreactor import exc
from pioreactor import hardware
from pioreactor import structs
from pioreactor.background_jobs.base import BackgroundJobWithDodging
from pioreactor.calibrations import load_active_calibration
from pioreactor.config import config
from pioreactor.states import JobState as st
from pioreactor.utils import clamp
from pioreactor.utils import is_pio_job_running
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.pwm import PWM
from pioreactor.utils.streaming_calculations import PID
from pioreactor.utils.timing import catchtime
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import paused_timer
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.whoami import get_assigned_experiment_name
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_testing_env

# the RPM sensor can't reliably measure faster than this. See RpmFromFrequency.
MAX_TARGET_RPM = 2_000.0
# seconds of kick (see kick_duty_cycle) to get a stopped stir bar moving.
START_KICK_SECONDS = 0.5
# longer, and at 100%, to recover a stalled (decoupled) stir bar.
STALL_KICK_SECONDS = 0.75
# A 5 V fan can stall on a partial kick. Full power at 12 V can throw the stir bar.
FULL_KICK_MAX_VOLTS = 6.0
HIGH_SUPPLY_KICK_VOLTS = 3.5
# while dodging, wait this long after restarting for the stir bar to get back to speed before polling the RPM.
# Polling sooner reads low, and the PID then raises the duty cycle until the RPM settles well above target.
SECONDS_TO_REACH_TARGET_RPM = 3.0
# room left between OD readings for a stall kick and timer jitter.
DODGING_SPARE_SECONDS = 2.0

if is_testing_env():
    from pioreactor.utils.mock import MockRpmCalculator
    from pioreactor.utils.mock import MockCallback
    from pioreactor.utils.mock import MockHandle


def interval_count_adjustment(intervals: Sequence[float]) -> int:
    """Correct at most one extra/missing edge in an otherwise steady window.

    Require at least five unaffected intervals within 10% of the window median.
    A split must contain two intervals each below 85% of that median, whose sum
    is within 10%; a doubled interval must be within 10% of two periods. Reject
    ambiguous/multiple defects, nonpositive intervals and gaps longer than two
    periods. Return -1 for an extra edge, +1 for a missing edge, or 0 if inconclusive.
    Callers must supply the complete window, never a truncated prefix.
    """
    if len(intervals) < 6 or any(not isfinite(dt) or dt <= 0 for dt in intervals):
        return 0
    period = median(intervals)
    normal = [abs(dt / period - 1.0) <= 0.10 for dt in intervals]
    abnormal_count = normal.count(False)
    candidates = []
    for i, dt in enumerate(intervals):
        if abnormal_count == 1 and not normal[i] and abs(dt / (2 * period) - 1.0) <= 0.10:
            candidates.append(1)
        if (
            len(intervals) >= 7
            and abnormal_count == 2
            and i + 1 < len(intervals)
            and dt < 0.85 * period
            and intervals[i + 1] < 0.85 * period
            and abs((dt + intervals[i + 1]) / period - 1.0) <= 0.10
        ):
            candidates.append(-1)
    return candidates[0] if len(candidates) == 1 else 0


class RpmCalculator:
    """
    Super class for determining how to calculate the RPM from the hall sensor.

    Examples
    -----------

    > rpm_calc = RpmCalculator()
    > rpm_calc.setup()
    > rpm_estimate = rpm_calc.estimate(seconds_to_observe=1.5)

    """

    def __init__(self) -> None:
        pass

    def setup(self) -> None:
        import lgpio

        # we delay the setup so that when all other checks are done (like in stirring's uniqueness), we can start to
        # use the GPIO for this.

        hall_sensor_pin = hardware.get_hall_sensor_pin()
        self._hall_sensor_pin = hall_sensor_pin

        if not is_testing_env():
            self._handle = lgpio.gpiochip_open(hardware.determine_gpiochip())
            lgpio.gpio_claim_input(self._handle, hall_sensor_pin, lgpio.SET_PULL_UP)

            lgpio.gpio_claim_alert(self._handle, hall_sensor_pin, lgpio.FALLING_EDGE, lgpio.SET_PULL_UP)
            self._edge_callback = lgpio.callback(self._handle, hall_sensor_pin, lgpio.FALLING_EDGE)
        else:
            self._edge_callback = MockCallback()
            self._handle = MockHandle()

        self.turn_off_collection()

    def turn_off_collection(self) -> None:
        self.collecting = False
        self._edge_callback.cancel()

    def turn_on_collection(self) -> None:
        import lgpio

        self.collecting = True

        if not is_testing_env():
            self._edge_callback = lgpio.callback(
                self._handle, self._hall_sensor_pin, lgpio.FALLING_EDGE, self.callback
            )

    def clean_up(self) -> None:
        import lgpio

        with suppress(AttributeError):
            self._edge_callback.cancel()
        with suppress(AttributeError):
            lgpio.gpiochip_close(self._handle)

    def estimate(self, seconds_to_observe: float) -> float:
        return 0.0

    def callback(self, _chip: int, _gpio: int, _level: int, _timestamp_ns: int) -> None:
        pass

    def sleep_for(self, seconds: float) -> None:
        sleep(seconds)

    def __enter__(self) -> "RpmCalculator":
        return self

    def __exit__(self, *args: object) -> None:
        self.clean_up()


class RpmFromFrequency(RpmCalculator):
    """
    Averages the duration between pings (edges) in an N second window.
    Corrects one isolated extra or missing edge in an otherwise steady window.

    Can't reliably compute faster than 2000 rpm on an RPi.
    """

    _running_sum = 0.0
    _running_count = 0
    _start_time: float | None = None
    intervals_s: list[float]

    def __init__(self) -> None:
        super().__init__()
        self.clear_aggregates()

    def callback(self, _chip: int, _gpio: int, _level: int, timestamp_ns: int) -> None:
        _start_time = self._start_time
        obs_time = timestamp_ns / 1_000_000_000
        if not self.collecting:
            return

        if _start_time is not None:
            delta = obs_time - _start_time
            # Bound storage even if electrical noise produces many edges.
            if len(self.intervals_s) < 128:
                self.intervals_s.append(delta)
            self._running_sum += delta
            self._running_count += 1

        self._start_time = obs_time

    def clear_aggregates(self) -> None:
        self.intervals_s = []
        self._running_sum = 0.0
        self._running_count = 0
        self._start_time = None

    def estimate(self, seconds_to_observe: float) -> float:
        self.clear_aggregates()
        self.turn_on_collection()
        self.sleep_for(seconds_to_observe)
        self.turn_off_collection()

        if self._running_sum == 0.0:
            return 0.0
        else:
            count = self._running_count
            # A retained prefix cannot establish that the full window has only one defect.
            if count == len(self.intervals_s):
                count += interval_count_adjustment(self.intervals_s)
            return round(count * 60 / self._running_sum, 1)


class Stirrer(BackgroundJobWithDodging):
    """
    Parameters
    ------------

    target_rpm: float
        Send message to "pioreactor/{unit}/{experiment}/stirring/target_rpm/set" to change the stirring speed.
    rpm_calculator:
        Pass a class for setup after job registration, or an already configured instance.
    hertz: float
        The PWM's frequency, measured in hz

    Notes
    -------

    To create a feedback loop between the duty-cycle level and the RPM, we set up a polling algorithm. We set up
    an edge detector on the hall sensor pin, and count the number of pulses in N seconds. We convert this count to RPM, and
    then use a PID system to update the amount of duty cycle to apply.

    We perform the above every N seconds. That is, there is PID controller that checks every N seconds and nudges the duty cycle
    to match the requested RPM.


    Examples
    ---------

    > st = Stirrer(500, unit, experiment)
    > st.start_stirring()
    """

    job_name = "stirring"
    published_settings = {
        "target_rpm": {"datatype": "float", "settable": True, "unit": "RPM"},
        "measured_rpm": {"datatype": "MeasuredRPM", "settable": False, "unit": "RPM"},
        "duty_cycle": {"datatype": "float", "settable": True, "record_history": False, "unit": "%"},
    }
    # None while dodging: the RPM is only polled after each OD reading.
    rpm_check_repeated_timer: RepeatedTimer | None = None
    # the _estimate_duty_cycle parameter is like the unrealized DC, and the duty_cycle is the realized DC.
    # It is the duty cycle learned for target_rpm. Pausing for OD readings never changes it.
    _estimate_duty_cycle: float
    duty_cycle: float = 0
    _poll_generation: int = 0
    _measured_rpm: float | None = None
    calibration: structs.SimpleStirringCalibration | None = None
    target_rpm_during_od_reading: float | None = None
    # True from action_to_do_before_od_reading until the fan is restored after the reading.
    # Guarded by duty_cycle_lock.
    _paused_for_od_reading: bool = False
    # how long the fan runs between OD readings while dodging. Set in initialize_dodging_operation.
    _seconds_stirring_between_od_readings: float = 0.0
    # read once, on first use. See supply_voltage.
    _supply_voltage: float | None = None

    def __init__(
        self,
        target_rpm: float | None,
        unit: pt.Unit,
        experiment: pt.Experiment,
        rpm_calculator: (
            RpmCalculator | MockRpmCalculator | type[RpmCalculator | MockRpmCalculator] | None
        ) = None,
        calibration: bool | structs.SimpleStirringCalibration | None = True,
        enable_dodging_od: bool = False,
        duty_cycle: float | None = None,
        target_rpm_during_od_reading: float | None = None,
    ) -> None:
        super(Stirrer, self).__init__(unit=unit, experiment=experiment, enable_dodging_od=enable_dodging_od)
        self.rpm_calculator = rpm_calculator() if isinstance(rpm_calculator, type) else rpm_calculator

        if not hardware.is_HAT_present():
            self.logger.error("Pioreactor HAT must be present.")
            self.clean_up()
            raise exc.HardwareNotFoundError("Pioreactor HAT must be present.")

        if (self.rpm_calculator is not None) and not hardware.is_heating_pcb_present():
            self.logger.error("Heating PCB must be present to measure RPM.")
            self.clean_up()
            raise exc.HardwareNotFoundError("Heating PCB must be present to measure RPM.")

        if self.rpm_calculator is not None:
            # Store the calculator before setup so constructor cleanup can release a partial GPIO claim.
            if isinstance(rpm_calculator, type):
                self.rpm_calculator.setup()
            self.logger.debug("Operating with RPM feedback loop.")
        else:
            self.logger.debug("Operating without RPM feedback loop.")

        channel: pt.PwmChannel | None = cast(pt.PwmChannel, config.get("PWM_reverse", "stirring"))

        if channel is None:
            self.logger.error("Add stirring to [PWM] section to configuration file.")
            self.clean_up()
            return

        pin: pt.GpioPin = hardware.get_pwm_to_pin_map()[channel]
        self.pwm = PWM(
            pin,
            config.getfloat("stirring.config", "pwm_hz"),
            unit=self.unit,
            experiment=self.experiment,
            pub_client=self.pub_client,
            logger=self.logger,
        )
        self.pwm.start(0)
        self.pwm.lock()
        self.duty_cycle_lock = RLock()

        if target_rpm is not None and self.rpm_calculator is not None:
            self.target_rpm: float | None = float(target_rpm)
        else:
            self.target_rpm = None

        # initialize DC with initial_duty_cycle, however we can update it with a lookup (if it exists)
        if duty_cycle is None:
            self._estimate_duty_cycle = config.getfloat("stirring.config", "initial_duty_cycle", fallback=30)
        else:
            self._estimate_duty_cycle = duty_cycle

        if self.target_rpm is not None:
            self.calibration = self.load_calibration(calibration)
            predicted_duty_cycle = self.predict_duty_cycle(self.target_rpm)
            if predicted_duty_cycle is not None:
                # the initial_duty_cycle could be far off, giving a bad "first step", so start from the prediction.
                self._estimate_duty_cycle = predicted_duty_cycle
            self._estimate_duty_cycle = self.duty_cycle_estimate_for(self.target_rpm)

            if self.calibration is None and self.enable_dodging_od:
                self.logger.warning(
                    "OD dodging is enabled without a stirring calibration. "
                    "This can increase OD reading noise. Run a stirring calibration for better stability."
                )

        if target_rpm_during_od_reading is not None:
            self.target_rpm_during_od_reading = target_rpm_during_od_reading
        else:
            self.target_rpm_during_od_reading = config.getfloat(
                "stirring.config", "target_rpm_during_od_reading", fallback=400.0
            )

        # set up PID
        self.pid = PID(
            Kp=config.getfloat("stirring.pid", "Kp"),
            Ki=config.getfloat("stirring.pid", "Ki"),
            Kd=config.getfloat("stirring.pid", "Kd"),
            setpoint=float(self.target_rpm or 0),
            unit=self.unit,
            experiment=self.experiment,
            job_name=self.job_name,
            target_name="rpm",
            output_limits=(-7.5, 7.5),  # avoid whiplashing
            pub_client=self.pub_client,
        )

    @override
    def action_to_do_before_od_reading(self) -> None:
        # pausing for an OD reading never changes target_rpm, _estimate_duty_cycle, or the PID.
        with self.duty_cycle_lock:
            # dodging may have been turned off between the timer's check and now.
            if not self.currently_dodging_od:
                return
            self._paused_for_od_reading = True
            self._write_duty_cycle(self.duty_cycle_during_od_reading())

    @override
    def action_to_do_after_od_reading(self) -> None:
        with self.duty_cycle_lock:
            self._paused_for_od_reading = False
            if self._estimate_duty_cycle > 0:
                # kick even from target_rpm_during_od_reading's duty cycle: the stir bar may have stalled during the reading.
                self.spin_up(self._estimate_duty_cycle, kick_seconds=START_KICK_SECONDS)
            else:
                self._write_duty_cycle(0)

        poll_for_seconds = self.seconds_to_poll()
        # this all has to fit before the next OD reading, or the dodging timer stops the job.
        spare_seconds = (
            self._seconds_stirring_between_od_readings
            - START_KICK_SECONDS
            - poll_for_seconds
            - DODGING_SPARE_SECONDS
        )
        if spare_seconds < SECONDS_TO_REACH_TARGET_RPM:
            # the stir bar isn't back to speed in time, so keep the duty cycle; still poll to report the RPM and catch stalls.
            with self.duty_cycle_lock:
                self.poll(poll_for_seconds)
            return

        # wait without the lock, so target_rpm changes still apply. The event is set if dodging stops or the job sleeps.
        if self._event_is_dodging_od.wait(SECONDS_TO_REACH_TARGET_RPM):
            return
        with self.duty_cycle_lock:
            if self._paused_for_od_reading:
                return
            self.poll_and_update_dc(poll_for_seconds)

    def duty_cycle_during_od_reading(self) -> float:
        assert self.target_rpm_during_od_reading is not None
        during_rpm = self.target_rpm_during_od_reading
        if during_rpm == 0 or self.target_rpm is None:
            return 0.0

        if self.calibration is not None:
            # don't extrapolate past the measured duty cycles: below them the stir bar can stall.
            measured_dcs = self.calibration.included_recorded_data()["x"]
            try:
                return self.calibration.y_to_x(during_rpm, enforce_bounds=True)
            except exc.SolutionBelowDomainError:
                return min(measured_dcs)
            except exc.SolutionAboveDomainError:
                return max(measured_dcs)
            except exc.NoSolutionsFoundError:
                pass  # fall back to scaling, below.

        # without a (usable) calibration, assume duty cycle scales linearly with RPM from what we've learned for target_rpm.
        if self.target_rpm:
            return clamp(0.0, self._estimate_duty_cycle * during_rpm / self.target_rpm, 100.0)
        return self._estimate_duty_cycle

    @override
    def initialize_dodging_operation(self) -> None:
        self.logger.debug("Starting initialize_dodging_operation")
        with JobManager() as jm:
            interval = float(jm.get_setting_from_running_job("od_reading", "interval", timeout=5))

        if (interval or 0.0) < 1 / 0.12:
            self.logger.warning(
                "Recommended to increase `seconds_between_readings` to ensure there is time to start/stop stirring. Try 8 or more."
            )

        pre_delay = config.getfloat("stirring.config", "pre_delay_duration", fallback=1.5)
        post_delay = config.getfloat("stirring.config", "post_delay_duration", fallback=0.5)
        self._seconds_stirring_between_od_readings = (
            interval - self.OD_READING_DURATION - pre_delay - post_delay
        )

        # while dodging, the RPM is polled in action_to_do_after_od_reading instead.
        if self.rpm_check_repeated_timer is not None:
            self.rpm_check_repeated_timer.cancel()
            self.rpm_check_repeated_timer = None

        with self.duty_cycle_lock:
            self.stop_stirring()  # we'll start it again in action_to_do_after_od_reading

        # publish the target_rpm_during_od_reading:
        self.add_to_published_settings(
            "target_rpm_during_od_reading", {"datatype": "float", "settable": True, "unit": "RPM"}
        )
        self.logger.debug("Finished initialize_dodging_operation")

    @override
    def initialize_continuous_operation(self) -> None:
        self.logger.debug("Starting initialize_continuous_operation")
        if self.rpm_calculator is not None and self.target_rpm is None:
            repeated_action = self.poll
            repeated_action_args: tuple[object, ...] = (4.0,)
        else:
            repeated_action = self.poll_and_update_dc
            repeated_action_args = ()

        if self.rpm_check_repeated_timer is not None:
            self.rpm_check_repeated_timer.cancel()

        # set up thread to periodically check the rpm
        self.rpm_check_repeated_timer = RepeatedTimer(
            config.getfloat("stirring.config", "duration_between_updates_seconds", fallback=23.0),
            repeated_action,
            job_name=self.job_name,
            run_immediately=True,
            run_after=6,
            logger=self.logger,
            args=repeated_action_args,
        ).start()

        with self.duty_cycle_lock:
            # we may have been paused for an OD reading. target_rpm was never changed, so just start again.
            was_paused_for_od_reading = self._paused_for_od_reading
            self._paused_for_od_reading = False
            if self.duty_cycle == 0:
                self.start_stirring()
            elif was_paused_for_od_reading:
                # still at the (non-zero) duty cycle for target_rpm_during_od_reading.
                self._write_duty_cycle(self._estimate_duty_cycle)

        self.remove_from_published_settings("target_rpm_during_od_reading")
        self.logger.debug("Finished initialize_continuous_operation")

    def load_calibration(
        self, calibration: bool | structs.SimpleStirringCalibration | None
    ) -> structs.SimpleStirringCalibration | None:
        if calibration is True:
            possible_calibration = load_active_calibration("stirring")
        elif isinstance(calibration, structs.CalibrationBase):
            possible_calibration = calibration
        else:
            possible_calibration = None

        if possible_calibration is None:
            return None

        if possible_calibration.y != "RPM":
            self.logger.error(
                f"stirring calibration `{possible_calibration.calibration_name}` has wrong type."
            )
            raise exc.CalibrationError(
                f"stirring calibration `{possible_calibration.calibration_name}` has wrong type."
            )

        self.logger.debug(f"Found active stirring calibration `{possible_calibration.calibration_name}`.")

        # allow for noise in the voltage measurement. A 5 V vs 12 V supply is the case to catch.
        voltage = self.supply_voltage()
        if possible_calibration.voltage > 0 and abs(voltage - possible_calibration.voltage) > 1.0:
            self.logger.warning(
                f"Stirring calibration `{possible_calibration.calibration_name}` was made at {possible_calibration.voltage:.1f} V, "
                f"but the stirring supply is now {voltage:.1f} V, so its duty cycles will be off. Recalibrate stirring."
            )
        return possible_calibration

    def predict_duty_cycle(self, rpm: float) -> float | None:
        """The calibration's duty cycle for `rpm`, or None without a calibration."""
        if self.calibration is None or rpm == 0:
            return None
        try:
            return self.calibration.y_to_x(rpm)
        except exc.NoSolutionsFoundError:
            self.logger.warning(
                f"Stirring calibration `{self.calibration.calibration_name}` has no duty cycle for {rpm:g} RPM. "
                "Using the learned duty cycle instead."
            )
            return None

    def duty_cycle_estimate_for(self, rpm: float) -> float:
        """
        Starting duty cycle for a new target `rpm`. Without a calibration, keep the learned estimate.
        With one, take a conservative step 90% of the way from the learned estimate towards the prediction
        (better not to overshoot), and aim 5% high so we're less likely to stall the fan. We'll converge later via updates.
        """
        predicted_duty_cycle = self.predict_duty_cycle(rpm)
        if predicted_duty_cycle is None:
            return self._estimate_duty_cycle
        return 1.05 * (self._estimate_duty_cycle - 0.90 * (self._estimate_duty_cycle - predicted_duty_cycle))

    def on_disconnected(self) -> None:
        super().on_disconnected()
        if self.rpm_check_repeated_timer is not None:
            self.rpm_check_repeated_timer.cancel()
        with suppress(AttributeError):
            self.pwm.clean_up()
        with suppress(AttributeError):
            self.pid.clean_up()
        with suppress(AttributeError):
            if self.rpm_calculator:
                self.rpm_calculator.clean_up()

    def supply_voltage(self) -> float:
        """The stirring (aux) supply voltage, measured once on first use."""
        if self._supply_voltage is None:
            self._supply_voltage = hardware.voltage_in_aux()
        return self._supply_voltage

    def kick_duty_cycle(self, duty_cycle: float) -> float:
        """Ramp from full duty at 6 V to 29% at 12 V, never below the running duty."""
        voltage = self.supply_voltage()
        if voltage <= FULL_KICK_MAX_VOLTS:
            return 100.0
        if voltage >= 12.0:
            return max(duty_cycle, 100.0 * HIGH_SUPPLY_KICK_VOLTS / voltage)
        fraction = (voltage - FULL_KICK_MAX_VOLTS) / (12.0 - FULL_KICK_MAX_VOLTS)
        kick_at_12v = 100.0 * HIGH_SUPPLY_KICK_VOLTS / 12.0
        return max(duty_cycle, 100.0 - fraction * (100.0 - kick_at_12v))

    def spin_up(self, duty_cycle: float, kick_seconds: float, kick_duty_cycle: float | None = None) -> None:
        """Briefly kick to get the stir bar moving, then settle at `duty_cycle`."""
        if self.target_rpm == 0:
            self._write_duty_cycle(0)
            return
        if kick_duty_cycle is None:
            kick_duty_cycle = self.kick_duty_cycle(duty_cycle)
        try:
            self._write_duty_cycle(kick_duty_cycle)
            if not is_testing_env():
                sleep(kick_seconds)
        finally:
            # A failed MQTT update must not leave the motor at kick power.
            self._write_duty_cycle(duty_cycle)

    def apply_duty_cycle(self, duty_cycle: float) -> None:
        """Change to `duty_cycle`, kicking first if the fan is currently stopped."""
        if self.duty_cycle == 0 and duty_cycle > 0:
            self.spin_up(duty_cycle, kick_seconds=START_KICK_SECONDS)
        else:
            self._write_duty_cycle(duty_cycle)

    def start_stirring(self) -> None:
        self.apply_duty_cycle(self._estimate_duty_cycle)
        if self.rpm_check_repeated_timer is not None:
            self.rpm_check_repeated_timer.unpause()

    def stop_stirring(self) -> None:
        self._poll_generation += 1
        self._write_duty_cycle(0)
        if self.rpm_check_repeated_timer is not None:
            self.rpm_check_repeated_timer.pause()
        if self.rpm_calculator is not None:
            self.measured_rpm = structs.MeasuredRPM(timestamp=current_utc_datetime(), measured_rpm=0)

    def kick_stirring(self) -> None:
        self.logger.debug("Kicking stirring")
        self._write_duty_cycle(0)
        sleep(STALL_KICK_SECONDS)
        # DC should never need to be above 60 - simply not realistic. We want to avoid the death spiral to 100%.
        self.spin_up(
            min(1.01 * self._estimate_duty_cycle, 60), kick_seconds=STALL_KICK_SECONDS, kick_duty_cycle=100.0
        )

    def kick_stirring_but_avoid_od_reading(self) -> None:
        """
        This will determine when the next od reading occurs (if possible), and
        wait until it completes before kicking stirring or sneak in early.
        """
        with JobManager() as jm:
            interval = float(jm.get_setting_from_running_job("od_reading", "interval", timeout=5))
            first_od_obs_time = float(
                jm.get_setting_from_running_job("od_reading", "first_od_obs_time", timeout=5)
            )

        seconds_to_next_reading = interval - (time() - first_od_obs_time) % interval

        # if seconds_to_next_reading is like 50s (high duration between ODs), let's kick now and not wait.
        if seconds_to_next_reading <= 2:
            sleep(
                seconds_to_next_reading + 2
            )  # add an additional 2 seconds to make sure we wait long enough for OD reading to complete.

        self.kick_stirring()
        return

    def poll(self, poll_for_seconds: float) -> float | None:
        """
        Returns an MeasuredRPM, or None if not measuring RPM.
        """
        if self.rpm_calculator is None:
            return None

        generation = self._poll_generation
        recent_rpm = self.rpm_calculator.estimate(poll_for_seconds)
        with self.duty_cycle_lock:
            # A stop invalidates this measurement even if the fan has already resumed.
            if generation != self._poll_generation or self.state is not st.READY:
                return None
            self._measured_rpm = recent_rpm
            self.measured_rpm = structs.MeasuredRPM(timestamp=current_utc_datetime(), measured_rpm=recent_rpm)

        target_rpm = self.target_rpm or 0
        if recent_rpm == 0 and self.state is st.READY and target_rpm > 0:  # and not is_testing_env():
            self.logger.warning(
                "Stirring RPM is 0 - attempting to restart it automatically. It may be a temporary stall, target RPM may be too low, insufficient power applied to fan, or not reading sensor correctly."
            )
            self.blink_error_code(error_codes.STIRRING_FAILED)

            is_od_running = is_pio_job_running("od_reading")
            is_dodging = self.currently_dodging_od

            if not is_od_running or is_dodging:
                # if dodging, poll only runs when needed (outside od readings), so it's always safe to kick.
                self.kick_stirring()
            else:
                self.kick_stirring_but_avoid_od_reading()

        return self._measured_rpm

    def update_dc_with_measured_rpm(self, measured_rpm: float | None) -> None:
        if measured_rpm is None or self.state is not st.READY or self.target_rpm == 0:
            return
        self._estimate_duty_cycle = clamp(
            0.0, self._estimate_duty_cycle + self.pid.update(measured_rpm), 100.0
        )
        self._write_duty_cycle(self._estimate_duty_cycle)

    def poll_and_update_dc(self, poll_for_seconds: float | None = None) -> None:
        if self.rpm_calculator is None or self.target_rpm is None or self.state is not st.READY:
            return

        if poll_for_seconds is None:
            poll_for_seconds = self.seconds_to_poll()

        measured_rpm = self.poll(poll_for_seconds)
        self.update_dc_with_measured_rpm(measured_rpm)
        return

    def seconds_to_poll(self) -> float:
        if self.target_rpm:
            target_n_data_points = 10
            rps = self.target_rpm / 60.0
            # things can break if this function takes too long, but always get _some_ data.
            return clamp(1.0, target_n_data_points / rps, 5.0)
        return 1.0

    @override
    def sleeping(self) -> None:
        # Turn off before publishing SLEEPING, with no gap for a pending motor update.
        with self.duty_cycle_lock:
            # if asleep mid OD reading, action_to_do_after_od_reading never runs for it.
            self._paused_for_od_reading = False
            try:
                self.stop_stirring()
            finally:
                super().sleeping()

    def on_ready(self) -> None:
        # Resume after the state change. While dodging, the next OD cycle starts the fan.
        if not self.currently_dodging_od and self.duty_cycle == 0:
            self.start_stirring()

    def set_duty_cycle(self, value: float) -> None:
        with self.duty_cycle_lock:
            # Only a manual command changes the duty to restore after a temporary stop.
            if self.target_rpm is None and self.state is st.READY and not self._shutdown_started:
                self._estimate_duty_cycle = clamp(0.0, round(value, 5), 100.0)
                if self._paused_for_od_reading:
                    return
            self._write_duty_cycle(value)

    def _write_duty_cycle(self, value: float) -> None:
        with self.duty_cycle_lock:
            if self.pwm.is_cleaned_up:
                self.logger.debug("Ignoring duty cycle update after PWM cleanup.")
                return

            # Direct settings, OD callbacks and stall kicks must all respect a stop.
            if self.state is st.SLEEPING or self._shutdown_started or self.target_rpm == 0:
                value = 0.0
            duty_cycle = clamp(0.0, round(value, 5), 100.0)

            try:
                self.pwm.change_duty_cycle(duty_cycle)
            except (ValueError, exc.PWMError):
                if self.pwm.is_cleaned_up:
                    self.logger.debug("Ignoring duty cycle update after PWM cleanup.")
                    return
                raise
            self.duty_cycle = duty_cycle

    def set_target_rpm(self, value: float) -> None:
        if self.rpm_calculator is None:
            # probably use_rpm=0 is in config.ini
            raise ValueError("Can't set target RPM when no RPM measurement is being made")

        with self.duty_cycle_lock:
            self.update_target_rpm(value)

            if self.target_rpm == 0:
                self._write_duty_cycle(0)
                return

            # if paused, don't apply a kick or change live duty cycle.
            # if paused for an OD reading, action_to_do_after_od_reading will apply it.
            if self.state is st.SLEEPING or self._paused_for_od_reading:
                return

            self.apply_duty_cycle(self._estimate_duty_cycle)

    def update_target_rpm(self, value: float) -> None:
        """Change target_rpm, the PID setpoint, and the duty cycle estimate, without touching the fan."""
        self.target_rpm = clamp(0.0, float(value), MAX_TARGET_RPM)
        self.pid.set_setpoint(self.target_rpm)

        # Keep the last running estimate for a restart without calibration.
        if self.target_rpm != 0:
            self._estimate_duty_cycle = clamp(0.0, self.duty_cycle_estimate_for(self.target_rpm), 100.0)

    def block_until_rpm_is_close_to_target(
        self, abs_tolerance: float = 20, timeout: float | None = 60
    ) -> bool:
        """
        This function blocks until the stirring is "close enough" to the target RPM.

        Parameters
        -----------
        abs_tolerance:
            The maximum delta between current RPM and the target RPM.
        timeout:
            When timeout is not None, block at this function for maximum timeout seconds.

        Returns
        --------
        bool: True if successfully waited until RPM is correct.
        """
        if (
            self.rpm_calculator is None
            or self.target_rpm is None
            or self.currently_dodging_od
            or self.rpm_check_repeated_timer is None
        ):  # or is_testing_env():
            # Can't block if we aren't recording the RPM
            return False

        def should_exit() -> bool:
            """Encapsulates exit conditions to simplify the main loop."""
            return self.state is not st.READY or self.currently_dodging_od

        with paused_timer(self.rpm_check_repeated_timer):  # Automatically pause/unpause
            assert isinstance(self.target_rpm, float)
            sleep_time = 0.2
            poll_time = 1.5
            self.logger.debug(f"{self.job_name} is blocking until RPM is near {self.target_rpm}.")

            with catchtime() as time_waiting:
                if should_exit():
                    return False
                if not is_testing_env():
                    sleep(2)  # On init, the stirring is too fast from the initial "kick"

                with self.duty_cycle_lock:
                    if should_exit():
                        return False
                    self.poll_and_update_dc(poll_time)

                assert self._measured_rpm is not None

                while abs(self._measured_rpm - self.target_rpm) > abs_tolerance:
                    if should_exit():
                        return False
                    sleep(sleep_time)

                    with self.duty_cycle_lock:
                        if should_exit():
                            return False
                        self.poll_and_update_dc(poll_time)

                    if timeout and time_waiting() > timeout:
                        self.logger.debug(
                            f"Waited {time_waiting():.1f} seconds for RPM to match, breaking out early."
                        )
                        return False

        return True


def start_stirring(
    target_rpm: float | None = 500,
    unit: pt.Unit | None = None,
    experiment: pt.Experiment | None = None,
    use_rpm: bool = True,
    calibration: bool | structs.SimpleStirringCalibration | None = True,
    enable_dodging_od: bool = False,
    duty_cycle: float | None = None,
    target_rpm_during_od_reading: float | None = None,
) -> Stirrer:
    unit = unit or get_unit_name()
    experiment = experiment or get_assigned_experiment_name(unit)

    rpm_calculator = None
    if use_rpm:
        rpm_calculator = MockRpmCalculator if is_testing_env() else RpmFromFrequency

    return Stirrer(
        target_rpm=target_rpm,
        unit=unit,
        experiment=experiment,
        rpm_calculator=rpm_calculator,
        calibration=calibration,
        enable_dodging_od=enable_dodging_od,
        duty_cycle=duty_cycle,
        target_rpm_during_od_reading=target_rpm_during_od_reading,
    )


@click.command(name="stirring")
@click.option(
    "--target-rpm",
    help="set the target RPM",
    show_default=True,
    type=click.FloatRange(0, MAX_TARGET_RPM, clamp=True),
)
@click.option("--use-rpm", type=click.BOOL, default=None, show_default=True, help="Use RPM feedback loop.")
@click.option(
    "--duty-cycle",
    type=click.FloatRange(0, 100),
    default=None,
    show_default=True,
    help="initial duty cycle (%)",
)
@click.option(
    "--target-rpm-during-od-reading",
    type=click.FLOAT,
    default=None,
    show_default=True,
    help="override RPM during OD readings",
)
@click.option(
    "--enable-dodging-od",
    type=click.BOOL,
    default=None,
    show_default=True,
)
@click.option(
    "--measure-rpm-only",
    is_flag=True,
    help="Measure and publish RPM without PID control. Duty cycle stays fixed.",
)
def click_stirring(
    target_rpm: float | None,
    use_rpm: bool | None,
    duty_cycle: float | None,
    target_rpm_during_od_reading: float | None,
    enable_dodging_od: bool | None,
    measure_rpm_only: bool,
) -> None:
    """
    Start the stirring of the Pioreactor.
    """
    if measure_rpm_only:
        target_rpm = None
        use_rpm = True
    else:
        if target_rpm is None:
            target_rpm = config.getfloat("stirring.config", "initial_target_rpm", fallback=500)
        use_rpm = (
            use_rpm
            if use_rpm is not None
            else config.getboolean("stirring.config", "use_rpm", fallback="true")
        )
    enable_dodging_od = (
        enable_dodging_od
        if enable_dodging_od is not None
        else config.getboolean("stirring.config", "enable_dodging_od", fallback="false")
    )
    try:
        with start_stirring(
            target_rpm=target_rpm,
            use_rpm=use_rpm,
            enable_dodging_od=enable_dodging_od,
            duty_cycle=duty_cycle,
            target_rpm_during_od_reading=target_rpm_during_od_reading,
        ) as st:
            st.block_until_rpm_is_close_to_target()
            st.block_until_disconnected()
    except exc.HardwareNotFoundError:
        pass  # Stirrer already logged it
