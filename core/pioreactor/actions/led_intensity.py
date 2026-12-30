# -*- coding: utf-8 -*-
import os
from contextlib import contextmanager
from contextlib import nullcontext
from time import time_ns
from typing import Any
from typing import Iterator

import click
from msgspec.json import encode
from pioreactor import structs
from pioreactor.exc import HardwareNotFoundError
from pioreactor.logging import create_logger
from pioreactor.pubsub import Client
from pioreactor.pubsub import create_client
from pioreactor.pubsub import QOS
from pioreactor.types import Experiment
from pioreactor.types import LedChannel
from pioreactor.types import LedIntensityValue
from pioreactor.types import Unit
from pioreactor.utils import is_lock_owner_alive
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.sqlite_cache import cache
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_assigned_experiment_name
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_active
from pioreactor.whoami import is_testing_env

ALL_LED_CHANNELS: list[LedChannel] = ["A", "B", "C", "D"]
LEDsToIntensityMapping = dict[LedChannel, LedIntensityValue]


@contextmanager
def change_leds_intensities_temporarily(
    desired_state: LEDsToIntensityMapping,
    **kwargs: Any,
) -> Iterator[None]:
    """
    Change the LED referenced in `channels` to some intensity `new_intensities`
    inside the context block. Once the context block has left, change
    back to the old intensities (even if the intensities were changed inside the block.)

    """
    old_state = {}
    try:
        with local_intermittent_storage("leds") as cache:
            old_state = {c: cache.getfloat(c, fallback=0.0) for c in desired_state.keys()}
        if not led_intensity(desired_state, **kwargs):
            raise ValueError("Unable to update LED.")

        yield
    finally:
        if not led_intensity(old_state, **kwargs):
            raise ValueError("Unable to reset LED.")


@contextmanager
def lock_leds_temporarily(channels: list[LedChannel]) -> Iterator[str]:
    lock_id = f"{os.getpid()}:{time_ns()}"
    acquired_channels: list[LedChannel] = []
    try:
        with local_intermittent_storage("led_locks") as cache, cache.transaction():
            for c in channels:
                # reclaim a lock whose owner died mid-reading, else the channel stays locked until reboot.
                if _live_lock_owner(cache, c) is None:
                    cache[c] = lock_id
                    acquired_channels.append(c)
        yield lock_id
    finally:
        with local_intermittent_storage("led_locks") as cache, cache.transaction():
            for c in acquired_channels:
                if cache.get(c) == lock_id:
                    cache.pop(c)


def _live_lock_owner(lock_cache: Any, channel: LedChannel) -> object | None:
    """The lock's owner, or None if the channel is unlocked or its owning process has died."""
    owner = lock_cache.get(channel)
    if owner is not None and is_lock_owner_alive(owner):
        return owner
    return None


def is_led_channel_locked(channel: LedChannel) -> bool:
    with local_intermittent_storage("led_locks") as cache:
        return _live_lock_owner(cache, channel) is not None


def read_led_intensities(led_cache: cache) -> LEDsToIntensityMapping:
    return {channel: led_cache.getfloat(channel, fallback=0.0) for channel in ALL_LED_CHANNELS}


def _update_current_state(
    state: LEDsToIntensityMapping,
) -> tuple[LEDsToIntensityMapping, LEDsToIntensityMapping]:
    """
    Merge a partial LED update into the complete retained state.

    The complete state is published for consumers and is also used to restore LEDs after
    temporary changes.
    """

    with local_intermittent_storage("leds") as led_cache:
        old_state = read_led_intensities(led_cache)

        # update cache
        for channel, intensity in state.items():
            led_cache[channel] = intensity

        new_state: LEDsToIntensityMapping = old_state | {
            channel: float(intensity) for channel, intensity in state.items()
        }

        return new_state, old_state


def led_intensity(
    desired_state: LEDsToIntensityMapping,
    unit: Unit | None = None,
    experiment: Experiment | None = None,
    verbose: bool = True,
    source_of_event: str | None = None,
    pubsub_client: Client | None = None,
    lock_owner: str | None = None,
) -> bool:
    """
    Change the intensity of the LED channels A,B,C, or D to an value between 0 and 100.

    Parameters
    ------------
    desired_state: dict
        what you want the desired LED state to be. Leave keys out if you do wish to update that channel.
    unit: Unit
    experiment: Experiment
    verbose: bool
        if True, log the change, and send event to led_event table & mqtt. This is FALSE
        in od_reading job, so as to not create spam.
    source_of_event: str
        A human readable string of who is calling this function
    pubsub_client:
        provide a MQTT paho client to use for publishing.
    lock_owner:
        token yielded by ``lock_leds_temporarily`` when updating channels owned by that lock.


    Returns
    --------
    bool representing if the all LED channels intensity were successfully changed


    Notes
    -------
    State is updated in MQTT and the temporary cache `leds`:

        pioreactor/<unit>/<experiment>/leds/intensity    {'A': intensityA, 'B': intensityB, ...}

    """
    unit = unit or get_unit_name()
    experiment = experiment or get_assigned_experiment_name(unit)

    logger = create_logger("led_intensity", experiment=experiment, unit=unit, pub_client=pubsub_client)
    updated_successfully = True
    dac = None

    if not is_testing_env():
        from pioreactor.utils.dacs import DAC
    else:
        from pioreactor.utils.mock import Mock_DAC as DAC

    if pubsub_client is None:
        mqtt_publishing = create_client(client_id=f"led_intensity-{unit}-{experiment}")
        mqtt_publish = mqtt_publishing.publish
    else:
        mqtt_publishing = nullcontext()  # type: ignore
        mqtt_publish = pubsub_client.publish

    with mqtt_publishing:
        # A lock grants write authority to its token; it is not a blanket freeze on the channel.
        with local_intermittent_storage("led_locks") as lock_cache:
            for channel in list(desired_state.keys()):
                current_lock_owner = _live_lock_owner(lock_cache, channel)
                if current_lock_owner is not None and current_lock_owner != lock_owner:
                    requested = desired_state[channel]
                    desired_state = {k: v for k, v in desired_state.items() if k != channel}
                    # Stop requests target every channel, including locked channels already off.
                    if requested == 0:
                        with local_intermittent_storage("leds") as led_cache:
                            if led_cache.getfloat(channel, fallback=0.0) == 0:
                                continue
                    logger.debug(
                        f"Unable to update channel {channel} due to a software lock on it. Please try again."
                    )
                    updated_successfully = False

        # Validate every channel before touching the DAC, so a bad entry can't leave earlier
        # channels changed in hardware but not in the cache or MQTT.
        for channel, intensity in desired_state.items():
            if channel not in ALL_LED_CHANNELS:
                logger.error(f"Saw incorrect channel {channel}, not in {ALL_LED_CHANNELS}")
                return False
            if not (0.0 <= intensity <= 100.0):
                logger.error(f"Channel {channel} intensity should be between 0 and 100, inclusive")
                return False

        applied: LEDsToIntensityMapping = {}
        for channel, intensity in desired_state.items():
            try:
                if dac is None:
                    dac = DAC()
                dac.set_intensity_to(getattr(dac, channel), intensity)
                applied[channel] = intensity
            except (ValueError, HardwareNotFoundError) as e:
                logger.debug(e, exc_info=True)
                logger.error(
                    "Unable to find i2c for LED driver. Is the Pioreactor HAT attached to the Raspberry Pi? Is the firmware loaded?"
                )
                updated_successfully = False
                break

        new_state, old_state = _update_current_state(applied)

        mqtt_publish(
            f"pioreactor/{unit}/{experiment}/leds/intensity",
            encode(new_state),
            qos=QOS.AT_MOST_ONCE,
            retain=True,
        )

        if verbose:
            timestamp_of_change = current_utc_datetime()

            for channel, intensity in applied.items():
                event = structs.LEDChangeEvent(
                    channel=channel,
                    intensity=intensity,
                    source_of_event=source_of_event,
                    timestamp=timestamp_of_change,
                )

                mqtt_publish(
                    f"pioreactor/{unit}/{experiment}/events/led_change",
                    encode(event),
                    qos=QOS.AT_LEAST_ONCE,
                    retain=False,
                )

                logger.info(
                    f"Updated LED {channel} from {old_state[channel]:0.3g}% to {new_state[channel]:0.3g}%."
                )
        return updated_successfully


@click.command(name="led_intensity")
@click.option(
    "--A",
    help="value between 0 and 100",
    type=click.FloatRange(0, 100),
)
@click.option(
    "--B",
    help="value between 0 and 100",
    type=click.FloatRange(0, 100),
)
@click.option(
    "--C",
    help="value between 0 and 100",
    type=click.FloatRange(0, 100),
)
@click.option(
    "--D",
    help="value between 0 and 100",
    type=click.FloatRange(0, 100),
)
@click.option(
    "--source-of-event",
    default="CLI",
    type=str,
    help="whom is calling this function (for logging purposes)",
)
@click.option("--no-log", is_flag=True, help="skip logging")
@local_file_lock("led-command.lock")
def click_led_intensity(
    a: LedIntensityValue | None = None,
    b: LedIntensityValue | None = None,
    c: LedIntensityValue | None = None,
    d: LedIntensityValue | None = None,
    source_of_event: str | None = None,
    no_log: bool = False,
) -> bool:
    """
    Modify the intensity of LED channel(s)
    """
    unit = get_unit_name()
    experiment = get_assigned_experiment_name(unit)

    # Turning LEDs off is always allowed: stopping an inactive unit's activities does it.
    if not is_active(unit) and any(v for v in (a, b, c, d)):
        raise click.ClickException("Cannot turn on LEDs while the unit is inactive.")

    state: LEDsToIntensityMapping = {}
    if a is not None:
        state["A"] = a
    if b is not None:
        state["B"] = b
    if c is not None:
        state["C"] = c
    if d is not None:
        state["D"] = d

    success = led_intensity(
        state,
        source_of_event=source_of_event,
        unit=unit,
        experiment=experiment,
        verbose=not no_log,
    )

    # Only the standalone CLI command represents persistent LED state as a running job.
    # Internal callers such as camera and OD reading share their host process and must not
    # create a synthetic job-manager entry for it.
    with local_intermittent_storage("leds") as cache:
        all_leds_are_off = not any(read_led_intensities(cache).values())

    with JobManager() as job_manager:
        # Keep a single record across CLI processes, retiring duplicates from older versions.
        registered = False
        for job_id, name, exp, *_ in job_manager.list_job_history(running_only=True):
            if name != "led_intensity":
                continue
            if all_leds_are_off or registered or exp != experiment:
                job_manager.set_not_running(job_id)
            else:
                registered = True
        if not all_leds_are_off and not registered:
            job_manager.register_and_set_running(
                unit,
                experiment,
                "led_intensity",
                source_of_event or os.environ.get("JOB_SOURCE", "user"),
                os.getpid(),
                "",
                False,
            )

    if not success:
        raise click.ClickException("Unable to update all requested LED channels.")
    return True
