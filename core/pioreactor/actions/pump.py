# -*- coding: utf-8 -*-
from configparser import NoOptionError
from contextlib import ExitStack
from functools import partial
from math import isfinite
from threading import Event
from threading import RLock
from typing import Any
from typing import cast

import click
from msgspec.json import encode
from msgspec.structs import replace
from pioreactor import bioreactor
from pioreactor import exc
from pioreactor import pump_registry
from pioreactor import structs
from pioreactor import types as pt
from pioreactor import utils
from pioreactor.actions.pump_execution import PumpRun
from pioreactor.calibrations import load_active_calibration
from pioreactor.config import config
from pioreactor.hardware import get_pwm_controller
from pioreactor.hardware import get_pwm_to_pin_map
from pioreactor.logging import create_logger
from pioreactor.logging import CustomLogger
from pioreactor.pubsub import Client
from pioreactor.pubsub import QOS
from pioreactor.types import PumpCalibrationDevices
from pioreactor.utils import clamp
from pioreactor.utils.pwm import PWM
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import default_datetime_for_pioreactor
from pioreactor.version import hardware_version_info
from pioreactor.whoami import get_assigned_experiment_name
from pioreactor.whoami import get_pioreactor_model
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_testing_env


def get_default_calibration() -> structs.SimplePeristalticPumpCalibration:
    return structs.SimplePeristalticPumpCalibration(
        calibration_name="__default_pump_calibration",
        calibrated_on_pioreactor_unit=get_unit_name(),
        created_at=default_datetime_for_pioreactor(),
        hz=250.0,
        dc=100.00,
        voltage=-1,
        curve_data_=structs.PolyFitCoefficients(
            coefficients=[0.0911, 0.0] if not is_testing_env() else [5.0, 0]
        ),  # go fast if in testing
        recorded_data={"x": [], "y": []},
    )


def is_default_calibration(cal: structs.SimplePeristalticPumpCalibration) -> bool:
    return cal.calibration_name == "__default_pump_calibration"


class PWMPump:
    """Direct Raspberry Pi GPIO driver for HAT v1.2 and earlier v1.x boards.

    PumpRun times these pulses on the Pi. The next HAT must dispatch motor
    commands and their stop deadlines to firmware, even for a v1.0 pump.
    """

    def __init__(
        self,
        unit: pt.Unit,
        experiment: pt.Experiment,
        pin: pt.GpioPin,
        calibration: structs.SimplePeristalticPumpCalibration,
        mqtt_client: Client | None = None,
        logger: CustomLogger | None = None,
        cancel_events: tuple[Event, ...] = (),
    ) -> None:
        if calibration is None:
            raise ValueError("Calibration must be provided to PWMPump.")
        self.pin = pin
        self.calibration = calibration
        self.interrupt = Event()
        self.cancel_events = cancel_events
        self.run: PumpRun | None = None
        self._operation_lock = RLock()
        self._closed = False

        self.pwm = PWM(
            self.pin,
            self.calibration.hz,
            experiment=experiment,
            unit=unit,
            pub_client=mqtt_client,
            logger=logger,
            exclusive=True,
        )

    def clean_up(self) -> None:
        with self._operation_lock:
            self._closed = True
        try:
            self.stop()
        finally:
            self.pwm.clean_up(serialize=False)

    @property
    def elapsed(self) -> float:
        return self.run.elapsed if self.run is not None else 0.0

    @property
    def completed(self) -> bool:
        return self.run is not None and self.run.completed

    def wait(self, timeout: float) -> bool:
        """Wait for output to stop. Call stop() to join and surface worker failures."""
        return self.run is None or self.run.done.wait(timeout)

    def publish_duty_cycles(self) -> None:
        # PWM telemetry must not prevent dosing-volume accounting or its return value.
        try:
            self.pwm._serialize()
        except Exception:
            self.pwm.logger.warning("Unable to publish pump duty cycle telemetry.", exc_info=True)

    def start(self, duty_cycle: float) -> None:
        self._begin(None, duty_cycle)
        try:
            self.publish_duty_cycles()
        except BaseException:
            self.stop()
            raise

    def _begin(self, seconds: float | None, duty_cycle: float) -> PumpRun:
        with self._operation_lock:
            if self._closed:
                raise exc.PWMError("Pump is closed.")
            if self.run is not None and not self.run.done.is_set():
                raise exc.PWMError("Pump already has an active operation.")
            run = PumpRun(self.pwm, duty_cycle, seconds, self.cancel_events)
            self.run = run
            self.interrupt = run.done
            try:
                run.start()
            except BaseException:
                self.stop()
                raise
            return run

    def continuously(self, block: bool = True) -> None:
        self.start(self.calibration.dc)
        if block:
            assert self.run is not None
            try:
                self.run.done.wait()
            finally:
                self.stop()

    def stop(self) -> None:
        with self._operation_lock:
            try:
                if self.run is not None:
                    self.run.cancel()
                    self.run.join()
            finally:
                self.interrupt.set()
                self.pwm.stop(serialize=False)
                self.publish_duty_cycles()

    def by_volume(self, ml: pt.mL, block: bool = True) -> None:
        if not isfinite(ml) or ml < 0:
            raise ValueError("ml must be finite and greater than or equal to 0")
        self.by_duration(self.ml_to_duration(ml) if ml else 0.0, block=block)

    def by_duration(self, seconds: pt.Seconds, block: bool = True) -> None:
        """Start a timed dose. Nonblocking callers own telemetry until stop/cleanup."""
        if not isfinite(seconds) or seconds < 0:
            raise ValueError("seconds must be finite and >= 0")
        run = self._begin(seconds, self.calibration.dc)
        if block:
            try:
                self.publish_duty_cycles()
                run.done.wait()
            finally:
                self.stop()

    def duration_to_ml(self, seconds: pt.Seconds) -> pt.mL:
        return self.calibration.duration_to_ml(seconds)

    def ml_to_duration(self, ml: pt.mL) -> pt.Seconds:
        return self.calibration.ml_to_duration(ml)

    def __enter__(self) -> "PWMPump":
        return self

    def __exit__(self, *args: object) -> None:
        self.clean_up()


def _get_pin(pump_device: PumpCalibrationDevices) -> pt.GpioPin:
    return get_pwm_to_pin_map()[
        cast(pt.PwmChannel, config.get("PWM_reverse", pump_device.removesuffix("_pump")))
    ]


def _get_calibration(pump_device: str) -> structs.SimplePeristalticPumpCalibration:
    cal = load_active_calibration(pump_device)
    if cal is None:
        return get_default_calibration()
    if not isinstance(cal, structs.SimplePeristalticPumpCalibration):
        raise exc.CalibrationError(
            f"Invalid calibration for pump `{pump_registry.device_label(pump_device)}`."
        )
    return cal


def _to_human_readable_action(
    ml: float | None, duration: float | None, pump_device: PumpCalibrationDevices
) -> str:
    if pump_device == "waste_pump":
        if duration is not None:
            return f"Removing waste for {round(duration, 2)}s."
        elif ml is not None:
            return f"Removing {round(ml, 3)} mL waste."
        else:
            raise ValueError()
    elif pump_device == "media_pump":
        if duration is not None:
            return f"Adding media for {round(duration, 2)}s."
        elif ml is not None:
            return f"Adding {round(ml, 3)} mL media."
        else:
            raise ValueError()
    elif pump_device == "alt_media_pump":
        if duration is not None:
            return f"Adding alt-media for {round(duration, 2)}s."
        elif ml is not None:
            return f"Adding {round(ml, 3)} mL alt-media."
        else:
            raise ValueError()
    else:
        raise ValueError()


def estimated_volume(
    calibration: structs.SimplePeristalticPumpCalibration,
    elapsed: float,
    *,
    completed: bool,
    requested_ml: float | None,
) -> float:
    """Cumulative estimate; apply a calibration intercept once per operation.

    A completed finite dose that actually started reports its request, including sub-tick microdoses.
    Cancelled or continuous runs use elapsed output time, never time spent queued.
    """
    if elapsed <= 0:
        return 0.0
    if completed and requested_ml is not None:
        return max(0.0, requested_ml)
    volume = max(0.0, calibration.duration_to_ml(elapsed))
    return volume if requested_ml is None else clamp(0.0, requested_ml, volume)


def _pump_action(
    pump_device: PumpCalibrationDevices,
    unit: str | None = None,
    experiment: str | None = None,
    ml: pt.mL | None = None,
    duration: pt.Seconds | None = None,
    source_of_event: str | None = None,
    calibration: structs.SimplePeristalticPumpCalibration | None = None,
    continuously: bool = False,
    mqtt_client: Client | None = None,
    logger: CustomLogger | None = None,
    job_source: str | None = None,
    cancel_event: Event | None = None,
    installation: pump_registry.Pump | None = None,
) -> pt.mL:
    """
    Run a pump action and return the estimated mL moved.

    Continuous inflow runs while the vial has safe headroom.
    Continuous waste runs until stopped and returns its estimated volume.
    """

    # Current invariant: every pump action selects exactly one execution mode.
    if sum((ml is not None, duration is not None, continuously)) != 1:
        raise ValueError("Select exactly one of ml, duration, or continuously.")

    unit = unit or get_unit_name()
    experiment = experiment or get_assigned_experiment_name(unit)

    action_name = _get_action_name_for_pump_device(pump_device)

    if installation and not installation.role:
        action_name = "run_pump"
    if logger is None:
        logger = create_logger(action_name, experiment=experiment, unit=unit)

    if installation is None and (pumps := pump_registry.read_registry()) is not None:
        installation = pump_registry.for_device(pumps, pump_device)
        if installation is None:
            logger.warning(f"Skipping {action_name}: no pump assigned to `{pump_device}`.")
            return 0.0
    if installation:
        try:
            pump_registry.validate_ports(pump_registry.read_pwm(), [installation])
        except ValueError as error:
            raise exc.PWMError(str(error)) from error
        if calibration is None:
            calibration = _get_calibration(installation.id)
    pump_label = f"pump `{installation.name}`" if installation else pump_device
    continuous_inflow = continuously and pump_device in ("media_pump", "alt_media_pump")
    max_fill_volume_ml = None
    if continuous_inflow:
        max_fill_volume_ml = get_pioreactor_model().reactor_max_fill_volume_ml
        if bioreactor.get_bioreactor_value(experiment, "current_volume_ml") >= max_fill_volume_ml:
            logger.warning(
                f"Skipping continuous {pump_label} because the vial is already at the maximum safe volume."
            )
            return 0.0

    if ml is not None:
        ml = float(ml)
        if not isfinite(ml) or ml < 0:
            logger.error("ml should be greater than or equal to 0")
            raise ValueError("ml should be greater than or equal to 0")

    if duration is not None:
        duration = float(duration)
        if not isfinite(duration) or duration < 0:
            logger.error("seconds must be >= 0")
            raise ValueError("seconds must be >= 0")

    # Select execution by HAT, not pump model. Legacy PWM YAML omits controller.
    # Firmware-controlled ports must never be interpreted as Raspberry Pi GPIOs.
    if hardware_version_info is None:
        raise exc.HardwareNotFoundError("HAT not found")
    if hardware_version_info[:2] > (1, 2) or get_pwm_controller() not in (None, "rpi_gpio"):
        raise exc.HardwareError("Firmware-controlled pump execution is not implemented for this HAT.")

    try:
        pin = (
            get_pwm_to_pin_map()[cast(pt.PwmChannel, installation.port)]
            if installation
            else _get_pin(pump_device)
        )
    except NoOptionError:
        logger.warning(f"Skipping {action_name}. No pump assigned to `{pump_device}`.")
        return 0.0

    if calibration is None:
        calibration = _get_calibration(pump_device)

    if is_default_calibration(calibration):
        logger.debug(f"Using default calibration for {pump_label}.")
    else:
        logger.debug(f"Using {pump_label} calibration `{calibration.calibration_name}`.")

    with ExitStack() as stack:
        if cancel_event is None:
            # Standalone UI/CLI actions own a job and its stop control.
            state = stack.enter_context(
                utils.managed_lifecycle(
                    unit,
                    experiment,
                    action_name,
                    mqtt_client=mqtt_client,
                    exit_on_mqtt_disconnect=True,
                    mqtt_client_kwargs={"keepalive": 10},
                    job_source=job_source,
                )
            )
            mqtt_client = state.mqtt_client
            cancel_event = state.exit_event
        elif mqtt_client is None:
            raise ValueError("An owner-provided cancel_event requires its mqtt_client.")
        # An automation-owned dose has no independent job or MQTT stop listener.
        assert mqtt_client is not None

        if (continuous_inflow or ml is not None) and is_default_calibration(calibration):
            message = (
                f"Active calibration not found for {pump_label}. Calibrate it in Inventory."
                if installation
                else f"Active calibration not found. Run `pio calibrations run --device {pump_device}` or use `pio calibrations set-active`."
            )
            logger.error(message)
            raise exc.CalibrationError(message)
        if ml is not None:
            duration = calibration.ml_to_duration(ml)
            logger.info(
                f"Running pump `{installation.name}` for {ml:.3f} mL."
                if installation
                else _to_human_readable_action(ml, None, pump_device)
            )
        elif duration is not None:
            ml = calibration.duration_to_ml(duration)  # can be wrong if calibration is not defined

            logger.info(
                f"Running pump `{installation.name}` for {duration:.3f}s."
                if installation
                else _to_human_readable_action(None, duration, pump_device)
            )
        elif continuously:
            logger.info(f"Running {pump_label} continuously.")

        try:
            pump_instance = PWMPump(
                unit,
                experiment,
                pin,
                calibration=calibration,
                mqtt_client=mqtt_client,
                logger=logger,
                cancel_events=(cancel_event,),
            )
        except exc.PWMLockedError as error:
            raise exc.PWMLockedError(f"Cannot run {pump_label}: {error}") from error

        with pump_instance as pump:
            empty_dosing_event = structs.DosingEvent(
                volume_change=0.0,
                event=(
                    action_name
                    if action_name != "run_pump"
                    else ("add_pump" if installation and installation.tracking == "inflow" else "remove_pump")
                ),
                pump_name=installation.name if installation else None,
                pump_model=installation.model if installation else None,
                source_of_event=source_of_event,
                timestamp=current_utc_datetime(),
            )

            # One cumulative estimate serves progress events and the returned volume.
            # Events report elapsed execution, not a predicted dose before it happens.
            reported_ml = 0.0

            def report_volume(volume: float) -> None:
                nonlocal reported_ml
                delta = volume - reported_ml
                if delta == 0 or (installation and installation.tracking == "untracked"):
                    return
                mqtt_client.publish(
                    f"pioreactor/{unit}/{experiment}/events/dosing",
                    encode(
                        replace(empty_dosing_event, timestamp=current_utc_datetime(), volume_change=delta)
                    ),
                    qos=QOS.EXACTLY_ONCE,
                )
                reported_ml = volume

            if continuously:
                # Bound inflow by the available headroom even if reporting stalls.
                if max_fill_volume_ml is not None:
                    headroom = max(
                        0.0,
                        max_fill_volume_ml - bioreactor.get_bioreactor_value(experiment, "current_volume_ml"),
                    )
                    pump.by_duration(
                        max(0.0, calibration.ml_to_duration(headroom)) if headroom else 0.0, block=False
                    )
                else:
                    pump.start(calibration.dc)
            else:
                assert duration is not None
                pump.by_duration(duration, block=False)

            next_report_at = 0.0
            while not pump.wait(0.05):
                if (
                    max_fill_volume_ml is not None
                    and bioreactor.get_bioreactor_value(experiment, "current_volume_ml") >= max_fill_volume_ml
                ):
                    pump.stop()
                    break
                if pump.elapsed > 0 and pump.elapsed >= next_report_at:
                    pump.publish_duty_cycles()
                    report_volume(
                        estimated_volume(calibration, pump.elapsed, completed=False, requested_ml=ml)
                    )
                    next_report_at = pump.elapsed + 0.5

            pump.stop()  # Surfaces worker failures, and completes hardware stop before final accounting.
            moved_ml = estimated_volume(calibration, pump.elapsed, completed=pump.completed, requested_ml=ml)
            report_volume(moved_ml)
            if continuously or not pump.completed:
                logger.info(f"Stopped {pump_label}{' early' if not continuously else ''}.")
            return moved_ml


def _get_action_name_for_pump_device(pump_device: PumpCalibrationDevices) -> str:
    if pump_device == "media_pump":
        return "add_media"
    if pump_device == "alt_media_pump":
        return "add_alt_media"
    if pump_device == "waste_pump":
        return "remove_waste"
    raise ValueError(f"{pump_device} not valid.")


### high level functions below:

add_media = partial(_pump_action, "media_pump")
remove_waste = partial(_pump_action, "waste_pump")
add_alt_media = partial(_pump_action, "alt_media_pump")


@click.command(name="add_alt_media")
@click.option("--ml", type=float)
@click.option("--duration", type=float)
@click.option("--continuously", is_flag=True, help="add until the maximum safe volume is reached.")
@click.option(
    "--source-of-event",
    default="CLI",
    type=str,
    help="who is calling this function - data goes into database and MQTT",
)
def click_add_alt_media(
    ml: pt.mL | None,
    duration: pt.Seconds | None,
    continuously: bool,
    source_of_event: str | None,
) -> pt.mL:
    """
    Add alt-media from unit
    """
    unit = get_unit_name()
    experiment = get_assigned_experiment_name(unit)

    return add_alt_media(
        ml=ml,
        duration=duration,
        continuously=continuously,
        source_of_event=source_of_event,
        unit=unit,
        experiment=experiment,
    )


@click.command(name="remove_waste")
@click.option("--ml", type=float)
@click.option("--duration", type=float)
@click.option("--continuously", is_flag=True, help="continuously run until stopped.")
@click.option(
    "--source-of-event",
    default="CLI",
    type=str,
    help="who is calling this function - for logging",
)
def click_remove_waste(
    ml: pt.mL | None,
    duration: pt.Seconds | None,
    continuously: bool,
    source_of_event: str | None,
) -> pt.mL:
    """
    Remove waste/media from unit
    """
    unit = get_unit_name()
    experiment = get_assigned_experiment_name(unit)

    return remove_waste(
        ml=ml,
        duration=duration,
        continuously=continuously,
        source_of_event=source_of_event,
        unit=unit,
        experiment=experiment,
    )


@click.command(name="add_media")
@click.option("--ml", type=float)
@click.option("--duration", type=float)
@click.option("--continuously", is_flag=True, help="add until the maximum safe volume is reached.")
@click.option(
    "--source-of-event",
    default="CLI",
    type=str,
    help="who is calling this function - data goes into database and MQTT",
)
def click_add_media(
    ml: pt.mL | None,
    duration: pt.Seconds | None,
    continuously: bool,
    source_of_event: str | None,
) -> pt.mL:
    """
    Add media to unit
    """
    unit = get_unit_name()
    experiment = get_assigned_experiment_name(unit)

    return add_media(
        ml=ml,
        duration=duration,
        continuously=continuously,
        source_of_event=source_of_event,
        unit=unit,
        experiment=experiment,
    )


def run_pump(name: str, **kwargs: Any) -> pt.mL:
    """Run an installed pump by its user-facing name."""
    pump = next((p for p in pump_registry.installed() if p.name == name), None)
    if not pump:
        create_logger("run_pump").warning(f"Skipping missing pump `{name}`.")
        return 0.0
    role = pump.role or ("media" if pump.tracking == "inflow" else "waste")
    return _pump_action(cast(PumpCalibrationDevices, role + "_pump"), installation=pump, **kwargs)


@click.command("run_pump")
@click.option("--name", required=True)
@click.option("--duration", type=float)
@click.option("--ml", type=float)
@click.option("--continuously", is_flag=True)
@click.option("--source-of-event", default="CLI")
def click_run_pump(
    name: str, duration: float | None, ml: float | None, continuously: bool, source_of_event: str
) -> None:
    run_pump(name, duration=duration, ml=ml, continuously=continuously, source_of_event=source_of_event)
