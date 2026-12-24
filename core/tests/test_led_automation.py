# -*- coding: utf-8 -*-
from datetime import timedelta
from threading import Timer
from types import SimpleNamespace
from typing import Any
from typing import Callable

import pytest
from msgspec.json import encode
from pioreactor import pubsub
from pioreactor import structs
from pioreactor.actions.led_intensity import lock_leds_temporarily
from pioreactor.automations import events
from pioreactor.automations.led import LEDSilent as Silent
from pioreactor.automations.led import light_dark_cycle as cycle_module
from pioreactor.automations.led.light_dark_cycle import LightDarkCycle
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_unit_name

unit = get_unit_name()

from .utils import wait_for


def make_general_reading_payload(reading_kind: str) -> bytes:
    if reading_kind == "growth_rate":
        return encode(structs.GrowthRate(growth_rate=0.03, timestamp=current_utc_datetime()))
    elif reading_kind == "normalized_od":
        return encode(structs.ODFiltered(od_filtered=1.2, timestamp=current_utc_datetime()))
    elif reading_kind == "raw_od":
        return encode(
            structs.ODReadings(
                timestamp=current_utc_datetime(),
                ods={
                    "2": structs.RawODReading(
                        ir_led_intensity=80.0,
                        timestamp=current_utc_datetime(),
                        angle="45",
                        od=0.42,
                        channel="2",
                    )
                },
            )
        )
    elif reading_kind == "od_fused":
        return encode(structs.ODFused(od_fused=0.47, timestamp=current_utc_datetime()))

    raise ValueError(f"Unknown reading kind: {reading_kind}")


def test_silent() -> None:
    experiment = "test_silent"
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        retain=True,
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=1.0, timestamp=current_utc_datetime())),
        retain=True,
    )

    with Silent(duration=60, unit=unit, experiment=experiment) as ld:
        assert wait_for(lambda: ld.latest_normalized_od == 1.0, timeout=1.0)
        assert wait_for(lambda: ld.latest_growth_rate == 0.01, timeout=1.0)
        r = pubsub.subscribe(
            f"pioreactor/{unit}/{experiment}/led_automation/automation_name",
            timeout=0.5,
        )
        assert r is not None
        assert r.payload.decode() == "silent"
        assert ld.latest_normalized_od == 1.0
        assert ld.latest_growth_rate == 0.01


def test_we_respect_any_locks_on_leds_we_want_to_modify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = "test_we_respect_any_locks_on_leds_we_want_to_modify"
    monkeypatch.setattr(
        "pioreactor.background_jobs.led_automation.time", SimpleNamespace(sleep=lambda _: None)
    )

    with local_intermittent_storage("led_locks") as cache:
        for c in cache.iterkeys():
            cache.pop(c)

    with Silent(duration=1, unit=unit, experiment=experiment) as ld:
        assert ld.set_led_intensity("B", 1)

        # someone else locks channel B
        with lock_leds_temporarily(["B"]):
            assert not ld.set_led_intensity("B", 2)

        assert ld.set_led_intensity("B", 3)


def test_light_dark_cycle_starts_on() -> None:
    experiment = "test_light_dark_cycle_starts_on"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        with local_intermittent_storage("leds") as c:
            assert c["D"] == 50
            assert c["C"] == 50


@pytest.mark.parametrize(
    ("topic_suffix", "reading_kind"),
    [
        ("growth_rate_calculating/growth_rate", "growth_rate"),
        ("growth_rate_calculating/od_filtered", "normalized_od"),
        ("od_reading/ods", "raw_od"),
        ("od_reading/od_fused", "od_fused"),
    ],
)
def test_light_dark_cycle_accepts_general_reading_messages_during_startup(
    monkeypatch: pytest.MonkeyPatch,
    topic_suffix: str,
    reading_kind: str,
) -> None:
    experiment = f"test_light_dark_cycle_startup_{reading_kind}"
    delivered_topics: list[str] = []
    target_topic = f"pioreactor/{unit}/{experiment}/{topic_suffix}"
    payload = make_general_reading_payload(reading_kind)
    original_subscribe_and_callback = LightDarkCycle.subscribe_and_callback

    class Message:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload
            self.retain = False

    def subscribe_and_immediately_deliver_reading(
        self: LightDarkCycle,
        callback: Callable[[Any], None],
        subscriptions: list[str] | str,
        allow_retained: bool = True,
        qos: int = 2,
    ) -> None:
        original_subscribe_and_callback(self, callback, subscriptions, allow_retained, qos)

        subscribed_topics = [subscriptions] if isinstance(subscriptions, str) else subscriptions
        for topic in subscribed_topics:
            if topic == target_topic:
                delivered_topics.append(topic)
                callback(Message(payload))

    monkeypatch.setattr(
        LightDarkCycle,
        "subscribe_and_callback",
        subscribe_and_immediately_deliver_reading,
    )

    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert delivered_topics == [target_topic]
        if reading_kind == "growth_rate":
            assert lc.latest_growth_rate == pytest.approx(0.03)
        elif reading_kind == "normalized_od":
            assert lc.latest_normalized_od == pytest.approx(1.2)
        elif reading_kind == "raw_od":
            assert lc.latest_od["2"] == pytest.approx(0.42)
        elif reading_kind == "od_fused":
            assert lc.latest_od_fused == pytest.approx(0.47)


def test_light_dark_cycle_turns_off_after_N_cycles() -> None:
    experiment = "test_light_dark_cycle_turns_off_after_N_cycles"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        lc.trigger_leds(16 * 60)

        assert not lc.light_active
        with local_intermittent_storage("leds") as c:
            assert c["D"] == 0.0
            assert c["C"] == 0.0


def test_dark_duration_hour_to_zero() -> None:
    experiment = "test_dark_duration_hour_to_zero"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        lc.trigger_leds(16 * 60)

        assert not lc.light_active
        lc.set_dark_duration_minutes(0 * 60)
        assert lc.light_active

        with local_intermittent_storage("leds") as c:
            assert c["D"] == 50.0
            assert c["C"] == 50.0


def test_light_duration_hour_to_zero() -> None:
    experiment = "test_light_duration_hour_to_zero"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)

        lc.set_light_duration_minutes(60 * 0)

        assert not lc.light_active


def test_add_dark_duration_minutes() -> None:
    experiment = "test_add_dark_duration_minutes * 60"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        lc.trigger_leds(16 * 60)
        assert not lc.light_active

        lc._cycle_started_at = current_utc_datetime() - timedelta(minutes=16 * 60)
        lc.set_dark_duration_minutes(10 * 60)

        assert not lc.light_active

        with local_intermittent_storage("leds") as c:
            assert c["D"] == 0.0
            assert c["C"] == 0.0


def test_remove_dark_duration_minutes() -> None:
    experiment = "test_remove_dark_duration_minutes * 60"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 16,
        dark_duration_minutes=8 * 60,
        unit=unit,
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        lc.trigger_leds(20 * 60)

        assert not lc.light_active

        lc._cycle_started_at = current_utc_datetime() - timedelta(minutes=20 * 60)
        lc.set_dark_duration_minutes(3 * 60)

        assert lc.light_active

        with local_intermittent_storage("leds") as c:
            assert c["D"] == 50.0
            assert c["C"] == 50.0


def test_fractional_hours() -> None:
    experiment = "test_fractional_hours"
    unit = get_unit_name()
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=60 * 0.9,  # type: ignore
        dark_duration_minutes=0.1 * 60,  # type: ignore
        unit=unit,
        experiment=experiment,
    ) as lc:
        lc.trigger_leds(10)
        assert lc.light_active

        lc.trigger_leds(55)
        assert not lc.light_active

        lc.trigger_leds(62)
        assert lc.light_active


def test_light_dark_cycle_supports_sub_minute_phase_schedule() -> None:
    experiment = "test_light_dark_cycle_supports_sub_minute_phase_schedule"
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=0.003,
        dark_duration_minutes=0.003,
        unit=get_unit_name(),
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)
        assert wait_for(lambda: not lc.light_active, timeout=2.0)


@pytest.mark.slow
def test_light_dark_cycle_alternates_every_six_seconds_for_tenth_minute_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = current_utc_datetime()
    scheduled: list[Timer] = []

    class ManualTimer(Timer):
        def start(self) -> None:
            scheduled.append(self)

    monkeypatch.setattr(cycle_module, "current_utc_datetime", lambda: now)
    monkeypatch.setattr(cycle_module, "Timer", ManualTimer)

    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=0.1,
        dark_duration_minutes=0.1,
        unit=get_unit_name(),
        experiment="test_light_dark_cycle_alternates_every_six_seconds_for_tenth_minute_phases",
    ) as lc:
        assert lc.light_active
        for phase, light_active in enumerate([False, True, False, True, False], start=1):
            (timer,) = scheduled
            scheduled.clear()
            assert not timer.finished.is_set()
            now += timedelta(seconds=timer.interval)
            assert (now - lc._cycle_started_at).total_seconds() == pytest.approx(6 * phase, abs=0.01)
            # Simulate a callback just past the boundary, including rounding at fractional minutes.
            now += timedelta(milliseconds=1)
            timer.function()
            assert lc.light_active is light_active


@pytest.fixture
def light_dark_cycle():
    # Use context manager so each test tears down the automation cleanly.
    with LightDarkCycle(
        unit=get_unit_name(),
        experiment="test_light_dark_cycle",
        light_intensity=100,
        light_duration_minutes=60,
        dark_duration_minutes=60,
    ) as cycle:
        yield cycle


def test_light_turns_on_in_light_period(light_dark_cycle) -> None:
    light_dark_cycle.light_active = False

    # In this case, light should be turned on
    event = light_dark_cycle.trigger_leds(30)

    # Check that the LEDs were turned on
    assert isinstance(event, events.ChangedLedIntensity)
    assert event.message is not None
    assert "turned on LEDs" in event.message
    assert light_dark_cycle.light_active


def test_light_stays_on_in_light_period(light_dark_cycle) -> None:
    light_dark_cycle.light_active = True

    # In this case, light should stay on
    event = light_dark_cycle.trigger_leds(30)

    # Check that no change in LED status occurred
    assert event is None


def test_light_turns_off_in_dark_period(light_dark_cycle) -> None:
    # Setting the minutes to 60 (inside the dark period of 1 hour, after the light period of 1 hour)
    light_dark_cycle.light_active = True

    # In this case, light should be turned off
    event = light_dark_cycle.trigger_leds(60)

    # Check that the LEDs were turned off
    assert isinstance(event, events.ChangedLedIntensity)
    assert event.message is not None
    assert "turned off LEDs" in event.message
    assert not light_dark_cycle.light_active


def test_light_stays_off_in_dark_period(light_dark_cycle) -> None:
    light_dark_cycle.light_active = False

    # In this case, light should stay off
    event = light_dark_cycle.trigger_leds(90)

    # Check that no change in LED status occurred
    assert event is None


def test_light_dark_cycle_keeps_cycling_after_pause_and_resume() -> None:
    experiment = "test_light_dark_cycle_keeps_cycling_after_pause_and_resume"
    with LightDarkCycle(
        light_intensity=50,
        light_duration_minutes=0.003,
        dark_duration_minutes=0.003,
        unit=get_unit_name(),
        experiment=experiment,
    ) as lc:
        assert wait_for(lambda: lc.light_active)

        lc.set_state(lc.SLEEPING)
        lc.set_state(lc.READY)

        assert wait_for(lambda: not lc.light_active, timeout=3.0)
        assert wait_for(lambda: lc.light_active, timeout=3.0)
