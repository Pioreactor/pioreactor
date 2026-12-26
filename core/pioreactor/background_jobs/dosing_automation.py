# -*- coding: utf-8 -*-
import time
from functools import partial
from math import ceil
from threading import Event
from typing import Any

import click
from pioreactor import bioreactor
from pioreactor import exc
from pioreactor import pump_registry
from pioreactor import structs
from pioreactor import types as pt
from pioreactor import whoami
from pioreactor.actions.pump import add_alt_media
from pioreactor.actions.pump import add_media
from pioreactor.actions.pump import is_default_calibration
from pioreactor.actions.pump import remove_waste
from pioreactor.actions.pump import run_pump as run_named_pump
from pioreactor.automations import events
from pioreactor.automations.base import AutomationJob
from pioreactor.calibrations import load_active_calibration
from pioreactor.config import config
from pioreactor.logging import create_logger
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import SummableDict


def check_pump_calibrations_and_pwm_channels_are_configured(
    pump_devices: tuple[pt.PumpCalibrationDevices, ...],
) -> None:
    pumps = pump_registry.dosing_pumps()
    pwm = pump_registry.read_pwm()
    for pump_device in pump_devices:
        pump = pump_registry.for_device(pumps, pump_device)
        if pump is None:
            raise exc.CalibrationError(
                f"No installed pump assigned to `{pump_device}`. Add one in Inventory."
            )
        _validate_pump(pump, pwm)


def _validate_pump(pump: pump_registry.Pump, pwm: dict[str, str]) -> None:
    pump_registry.validate_ports(pwm, [pump])
    calibration = load_active_calibration(pump.id)
    if not isinstance(calibration, structs.SimplePeristalticPumpCalibration) or is_default_calibration(
        calibration
    ):
        raise exc.CalibrationError(f"Pump `{pump.name}` must be calibrated first.")


class classproperty(property):
    def __get__(self, obj: object, objtype: type | None = None) -> Any:
        assert self.fget is not None
        return self.fget(objtype)


def briefer_pause() -> float:
    d = 0.05
    time.sleep(d)
    return d


def pause_between_subdoses() -> float:
    d = float(config.get("dosing_automation.config", "pause_between_subdoses_seconds", fallback=5.0))
    time.sleep(d)
    return d


class DosingAutomationJob(AutomationJob):
    """
    This is the super class that dosing automations inherit from. Subclasses choose
    how `execute` is scheduled, usually by calling `run_every` for timer-based automations
    or `trigger_run_once_from_event` from a passive listener for event-based automations.

    To change setting over MQTT:

    `pioreactor/<unit>/<experiment>/dosing_automation/<setting>/set` value

    """

    automation_name = "dosing_automation_base"  # is overwritten in subclasses
    job_name = "dosing_automation"
    published_settings: dict[str, pt.PublishableSetting] = {}

    _last_vial_volume_warning_at: float | None = None

    # overwrite to use your own dosing programs.
    # interface must look like types.DosingProgram

    # Runtime dosing state used by the control loop. These attributes are only an in-memory
    # mirror of the retained bioreactor state so the automation can react immediately after
    # dosing events. Persistence and retained publishing are owned by bioreactor.py.
    alt_media_fraction: float  # fraction of the vial that is alt-media (vs regular media).
    current_volume_ml: float  # amount in the vial
    efflux_tube_volume_ml: float  # steady-state volume set by the waste/efflux tube height

    @classproperty
    def MAX_VIAL_VOLUME_TO_STOP(cls) -> float:
        return whoami.get_pioreactor_model().reactor_max_fill_volume_ml

    @classproperty
    def MAX_VIAL_VOLUME_TO_WARN(cls) -> float:
        return 0.95 * cls.MAX_VIAL_VOLUME_TO_STOP

    @classproperty
    def MAX_SUBDOSE(cls) -> float:
        return config.getfloat(
            "dosing_automation.config", "max_subdose", fallback=1.0
        )  # arbitrary, but should be some value that the pump is well calibrated for.

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        # this registers all subclasses of DosingAutomationJob
        if hasattr(cls, "automation_name") and getattr(cls, "automation_name") != "dosing_automation_base":
            available_dosing_automations[cls.automation_name] = cls

    def __init__(
        self,
        unit: pt.Unit,
        experiment: pt.Experiment,
        alt_media_fraction: float | None = None,
        current_volume_ml: float | None = None,
        efflux_tube_volume_ml: float | None = None,
        **kwargs: Any,
    ) -> None:
        self._stop_pumping_event = Event()
        super(DosingAutomationJob, self).__init__(unit, experiment)

        self._init_alt_media_fraction(alt_media_fraction)
        self._init_liquid_volume(current_volume_ml, efflux_tube_volume_ml)
        self._last_vial_volume_warning_at: float | None = None
        self.logger.debug(
            f"Volume settings initialized: current_volume_ml={self.current_volume_ml:.2f} mL, "
            f"efflux_tube_volume_ml={self.efflux_tube_volume_ml:.2f} mL."
        )

        if not is_pio_job_running("stirring"):
            self.logger.warning(
                "It's recommended to have stirring on to improve mixing during dosing events."
            )

    add_media_to_bioreactor: pt.DosingProgram = staticmethod(add_media)
    remove_waste_from_bioreactor: pt.DosingProgram = staticmethod(remove_waste)
    add_alt_media_to_bioreactor: pt.DosingProgram = staticmethod(add_alt_media)

    def run(self, timeout: float = 60.0) -> structs.AutomationEvent | None:
        return self.run_once(timeout=timeout)

    def execute_io_action(
        self,
        waste_ml: float = 0.0,
        **all_pumps_ml: float,
    ) -> SummableDict:
        self.record_event(events.DosingStarted(data={"waste_ml": waste_ml, **all_pumps_ml}))
        result = self._execute_io_action(waste_ml, **all_pumps_ml)
        self.record_event(events.DosingStopped(data=result))
        return result

    def _may_pump(self) -> bool:
        # Never wait here. A pause or shutdown ends the exchange, and the next run starts from fresh readings.
        return self.state == self.READY and not self._stop_pumping_event.is_set()

    def _project_volume_after_waste(self, volume_ml: float, removed_ml: float) -> float:
        # Same model as bioreactor.calculate_updated_current_volume: waste drains to the efflux tube, no lower.
        if volume_ml <= self.efflux_tube_volume_ml:
            return volume_ml
        return max(volume_ml - removed_ml, self.efflux_tube_volume_ml)

    def _resolve_exchange_pumps(
        self, waste_ml: float, additions: dict[str, float]
    ) -> dict[str, pt.DosingProgram]:
        functions: dict[str, pt.DosingProgram] = {
            "media_ml": self.add_media_to_bioreactor,
            "alt_media_ml": self.add_alt_media_to_bioreactor,
            "waste_ml": self.remove_waste_from_bioreactor,
        }
        named = [key for key, ml in additions.items() if ml > 0 and key not in functions]
        if not named:
            return functions

        # Custom automations may not declare required roles at startup. Check the
        # complete exchange before dosing, leaving overridden role methods in charge
        # of their own hardware.
        pumps = pump_registry.dosing_pumps()
        pwm = pump_registry.read_pwm()
        for key in named:
            name = key.removesuffix("_ml")
            pump = next((p for p in pumps if p.name == name), None)
            if pump is None or pump.tracking != "inflow":
                raise exc.CalibrationError(f"No installed inflow pump named `{name}`.")
            _validate_pump(pump, pwm)
            functions[key] = partial(run_named_pump, name)

        volumes = dict(additions, waste_ml=waste_ml)
        for role, action in (("media", add_media), ("alt_media", add_alt_media), ("waste", remove_waste)):
            key = f"{role}_ml"
            if volumes.get(key, 0) > 0 and functions[key] is action:
                pump = pump_registry.for_device(pumps, role + "_pump")
                if pump is None:
                    raise exc.CalibrationError(f"No installed pump assigned to `{role}_pump`.")
                _validate_pump(pump, pwm)
        return functions

    def _execute_io_action(
        self,
        waste_ml: float = 0.0,
        **all_pumps_ml: float,
    ) -> SummableDict:
        """
        Splits the exchange into equal rounds of at most MAX_SUBDOSE mL, so that we don't end up adding 5ml,
        and then removing 5ml (this could cause vial overflow). Instead we add 0.5ml, remove 0.5ml,
        add 0.5ml, remove 0.5ml, and so on. We also want sufficient time to mix, and this procedure
        will slow dosing down.


        media_ml, alt_media_ml and waste_ml use the built-in role methods.
        Other <name>_ml arguments select calibrated inflow pumps by their installed name.
        For example, self.execute_io_action(media_ml=0.4, glucose_ml=0.1, waste_ml=0.5).

        Note
        ------
        If alt_media_ml and media_ml are non-zero, we keep their ratio equal for each
        round. This keeps the ratio of alt_media to media the same in the vial.

        A problem is if the there is skew in the different mLs, then it's possible that one or more pumps
        must dose a very small amount, where our pumps have poor accuracy.

        The exchange ends early, without waiting, if the job leaves READY (paused or disconnected). If an
        addition would overflow the vial, that round's waste is still removed, then the job is paused.


        Returns
        ---------
        A dict of volumes that were moved, in mL. This may be different than the request mLs, if a error in a pump occurred.

        """
        if not all(other_pump_ml.endswith("_ml") for other_pump_ml in all_pumps_ml.keys()):
            raise ValueError(
                "all kwargs should end in `_ml`. Example: `execute_io_action(salty_media_ml=1.0)`"
            )

        sum_of_volumes = sum(ml for ml in all_pumps_ml.values())
        if not (waste_ml >= sum_of_volumes - 1e-9):
            # why close? account for floating point imprecision, ex: .6299999999999999 != 0.63
            raise ValueError(
                "Not removing enough waste: waste_ml should be greater than or equal to sum of all dosed ml"
            )

        # A quick pause/resume during validation must not revive this exchange.
        cancel_event = self._stop_pumping_event
        try:
            pump_functions = self._resolve_exchange_pumps(waste_ml, all_pumps_ml)
        except Exception:
            self.set_state(self.SLEEPING)
            raise

        volumes_moved = SummableDict(waste_ml=0.0, **{p: 0.0 for p in all_pumps_ml})
        source_of_event = f"{self.job_name}:{self.automation_name}"
        waste_removal_multiplier = config.getfloat(
            "dosing_automation.config", "waste_removal_multiplier", fallback=1.0
        )

        def may_pump() -> bool:
            return not cancel_event.is_set() and self._may_pump()

        def run_pump(pump_function: pt.DosingProgram, ml: float) -> float:
            try:
                return pump_function(
                    unit=self.unit,
                    experiment=self.experiment,
                    ml=ml,
                    source_of_event=source_of_event,
                    mqtt_client=self.pub_client,
                    logger=self.logger,
                    cancel_event=cancel_event,
                )
            except Exception:
                # Any failed pump aborts the exchange before another addition.
                self.set_state(self.SLEEPING)
                raise

        n_rounds = max(1, ceil(sum_of_volumes / self.MAX_SUBDOSE - 1e-9))
        round_waste_ml = waste_ml / n_rounds
        # Track the vial volume ourselves for the whole exchange: the MQTT mirror lags behind our own pumping.
        projected_volume_ml = self.current_volume_ml

        for _ in range(n_rounds):
            # 1. add each pump's share, stopping before an addition that would overflow the vial.
            would_overflow = False
            for pump, volume_ml in all_pumps_ml.items():
                ml = volume_ml / n_rounds
                if ml <= 0:
                    continue
                if not may_pump():
                    return volumes_moved
                if projected_volume_ml + ml >= self.MAX_VIAL_VOLUME_TO_STOP:
                    self.logger.error(
                        f"Pausing all pumping since {projected_volume_ml:g} + {ml:g} mL is beyond safety threshold {self.MAX_VIAL_VOLUME_TO_STOP} mL."
                    )
                    would_overflow = True
                    break

                moved_ml = run_pump(pump_functions[pump], ml)
                volumes_moved[pump] += moved_ml
                projected_volume_ml += moved_ml
                pause_between_subdoses()  # allow time for the addition to mix, and reduce the step response that can cause ringing in the output V.

            # 2. remove this round's waste, even after an overflow: it can only lower the vial.
            if round_waste_ml > 0:
                if not may_pump():
                    return volumes_moved
                removed_ml = run_pump(pump_functions["waste_ml"], round_waste_ml)
                volumes_moved["waste_ml"] += removed_ml
                projected_volume_ml = self._project_volume_after_waste(projected_volume_ml, removed_ml)
                briefer_pause()

                if removed_ml < round_waste_ml - 1e-9 and may_pump():
                    # Abort the entire exchange before another round can add media.
                    self.set_state(self.SLEEPING)
                    raise RuntimeError(
                        f"Waste was under-removed. Expected to remove {round_waste_ml} ml, only removed {removed_ml} ml. Pausing dosing."
                    )

            if would_overflow:
                self.set_state(self.SLEEPING)
                return volumes_moved

            # 3. run remove_waste a bit longer to keep volume constant (determined by the length of the waste tube)
            extra_waste_ml = round_waste_ml * waste_removal_multiplier
            if extra_waste_ml > 0:
                if not may_pump():
                    return volumes_moved
                removed_ml = run_pump(pump_functions["waste_ml"], extra_waste_ml)
                projected_volume_ml = self._project_volume_after_waste(projected_volume_ml, removed_ml)
                briefer_pause()

        return volumes_moved

    ########## Private & internal methods

    def on_sleeping(self) -> None:
        self._stop_pumping_event.set()
        super().on_sleeping()

    def on_sleeping_to_ready(self) -> None:
        # Old operations retain their cancelled token across pause/resume.
        self._stop_pumping_event = Event()
        super().on_sleeping_to_ready()

    def on_disconnected(self) -> None:
        self._stop_pumping_event.set()
        super().on_disconnected()

    def _should_warn_about_high_vial_volume(self) -> bool:
        now = time.time()
        if self._last_vial_volume_warning_at is None or (now - self._last_vial_volume_warning_at) >= 10:
            self._last_vial_volume_warning_at = now
            return True
        return False

    def _init_alt_media_fraction(self, alt_media_fraction: float | None) -> None:
        if alt_media_fraction is None:
            resolved_alt_media_fraction = bioreactor.get_bioreactor_value(
                self.experiment,
                "alt_media_fraction",
            )
        else:
            resolved_alt_media_fraction = alt_media_fraction

        # Seed the shared bioreactor state, and initialize the automation's local mirror from
        # the same value.
        self.alt_media_fraction = bioreactor.set_and_publish_bioreactor_value(
            self.pub_client,
            self.unit,
            self.experiment,
            "alt_media_fraction",
            resolved_alt_media_fraction,
        )

    def _init_liquid_volume(
        self, current_volume_ml: float | None, efflux_tube_volume_ml: float | None
    ) -> None:
        if efflux_tube_volume_ml is None:
            resolved_efflux_tube_volume_ml = bioreactor.get_bioreactor_value(
                self.experiment,
                "efflux_tube_volume_ml",
            )
        else:
            resolved_efflux_tube_volume_ml = efflux_tube_volume_ml

        if current_volume_ml is None:
            resolved_current_volume_ml = bioreactor.get_bioreactor_value(self.experiment, "current_volume_ml")
        else:
            resolved_current_volume_ml = current_volume_ml

        # Seed the shared bioreactor state, and initialize the automation's local mirror from
        # the same values.
        self.efflux_tube_volume_ml = bioreactor.set_and_publish_bioreactor_value(
            self.pub_client,
            self.unit,
            self.experiment,
            "efflux_tube_volume_ml",
            resolved_efflux_tube_volume_ml,
        )
        self.current_volume_ml = bioreactor.set_and_publish_bioreactor_value(
            self.pub_client,
            self.unit,
            self.experiment,
            "current_volume_ml",
            resolved_current_volume_ml,
        )

    def start_passive_listeners(self) -> None:
        # The shared retained bioreactor topics are the source of truth for liquid metadata.
        # This keeps the automation synchronized with monitor-projected dosing events, manual
        # UI/API edits, retained-state replay on startup/reconnect, and other external updates.
        self.subscribe_and_callback(
            self._set_alt_media_fraction_from_mqtt,
            bioreactor.get_bioreactor_topic(self.unit, self.experiment, "alt_media_fraction"),
        )
        self.subscribe_and_callback(
            self._set_current_volume_ml_from_mqtt,
            bioreactor.get_bioreactor_topic(self.unit, self.experiment, "current_volume_ml"),
        )
        self.subscribe_and_callback(
            self._set_efflux_tube_volume_ml_from_mqtt,
            bioreactor.get_bioreactor_topic(self.unit, self.experiment, "efflux_tube_volume_ml"),
        )

    def _set_alt_media_fraction_from_mqtt(self, message: pt.MQTTMessage) -> None:
        # This updates only the automation's local mirror from shared bioreactor topics. It does
        # not persist or publish anything itself.
        if not message.payload:
            return

        self.alt_media_fraction = bioreactor.decode_bioreactor_payload("alt_media_fraction", message.payload)

    def _set_current_volume_ml_from_mqtt(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.current_volume_ml = bioreactor.decode_bioreactor_payload("current_volume_ml", message.payload)

        if self.current_volume_ml >= self.MAX_VIAL_VOLUME_TO_STOP:
            self.logger.error(
                f"Pausing all pumping since the vial is calculated to have a volume of {self.current_volume_ml:.2f} mL, "
                f"which is beyond safety threshold {self.MAX_VIAL_VOLUME_TO_STOP} mL."
            )
            self.set_state(self.SLEEPING)
        elif (
            self.current_volume_ml >= self.MAX_VIAL_VOLUME_TO_WARN
            and self._should_warn_about_high_vial_volume()
        ):
            self.logger.warning(
                f"Vial is calculated to have a volume of {self.current_volume_ml:.2f} mL. Is this expected?"
            )

    def _set_efflux_tube_volume_ml_from_mqtt(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.efflux_tube_volume_ml = bioreactor.decode_bioreactor_payload(
            "efflux_tube_volume_ml", message.payload
        )


class DosingAutomationJobContrib(DosingAutomationJob):
    automation_name: str


def start_dosing_automation(
    automation_name: str,
    unit: str | None = None,
    experiment: str | None = None,
    **kwargs: Any,
) -> DosingAutomationJob:
    from pioreactor.automations import dosing  # noqa: F401

    unit = unit or whoami.get_unit_name()
    experiment = experiment or whoami.get_assigned_experiment_name(unit)
    try:
        klass = available_dosing_automations[automation_name]
    except KeyError:
        raise KeyError(
            f"Unable to find {automation_name}. Available automations are {list(available_dosing_automations.keys())}"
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
        logger = create_logger("dosing_automation")
        logger.error(e)
        logger.debug(e, exc_info=True)
        raise e


available_dosing_automations: dict[str, type[DosingAutomationJob]] = {}


@click.command(
    name="dosing_automation",
    context_settings=dict(ignore_unknown_options=True, allow_extra_args=True),
)
@click.option(
    "--automation-name",
    help="set the automation of the system: silent, etc.",
    show_default=True,
    required=True,
)
@click.pass_context
def click_dosing_automation(ctx: click.Context, automation_name: str) -> None:
    """
    Start a dosing automation
    """

    with start_dosing_automation(
        automation_name=automation_name,
        **{ctx.args[i][2:].replace("-", "_"): ctx.args[i + 1] for i in range(0, len(ctx.args), 2)},
    ) as da:
        da.block_until_disconnected()
