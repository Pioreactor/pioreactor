# -*- coding: utf-8 -*-
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timezone
from typing import Any
from typing import Callable
from typing import cast

import pytest
from pioreactor import bioreactor
from pioreactor import pump_registry
from pioreactor import structs
from pioreactor.actions.pump import add_alt_media
from pioreactor.actions.pump import add_media
from pioreactor.actions.pump import PWMPump
from pioreactor.actions.pump import remove_waste
from pioreactor.actions.pump import run_pump
from pioreactor.exc import CalibrationError
from pioreactor.pubsub import create_client
from pioreactor.pubsub import publish
from pioreactor.pubsub import QOS
from pioreactor.pubsub import subscribe
from pioreactor.pubsub import subscribe_and_callback
from pioreactor.types import MQTTMessage
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils import timing
from pioreactor.whoami import get_pioreactor_model
from pioreactor.whoami import get_unit_name
from tests.utils import dosing_events_to_bioreactor_projector
from tests.utils import FakeMQTTClient
from tests.utils import installed_pump_pin
from tests.utils import wait_for
from tests.utils import wait_for_broker

pytestmark = pytest.mark.usefixtures("installed_pumps")

unit = get_unit_name()


def _poly_curve(coefficients: list[float]) -> structs.PolyFitCoefficients:
    return structs.PolyFitCoefficients(coefficients=coefficients)


def pause(n=1):
    time.sleep(n)


class _FakeManagedLifecycle:
    def __init__(self, mqtt_client: FakeMQTTClient) -> None:
        self.mqtt_client = mqtt_client
        self.exit_event = threading.Event()

    def __enter__(self) -> "_FakeManagedLifecycle":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _linear_pump_calibration(slope: float = 1.0) -> structs.SimplePeristalticPumpCalibration:
    return structs.SimplePeristalticPumpCalibration(
        calibration_name="linear",
        curve_data_=_poly_curve([slope, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=60,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )


def _fake_client_collecting_dosing_events(experiment: str) -> tuple[FakeMQTTClient, list[float]]:
    dosing_events: list[float] = []

    def collect_dosing_events(topic: str, payload: bytes, **kwargs: Any) -> None:
        if topic == f"pioreactor/{unit}/{experiment}/events/dosing":
            dosing_events.append(json.loads(payload.decode())["volume_change"])

    return FakeMQTTClient(on_publish=collect_dosing_events), dosing_events


def _set_up_deterministic_pump_action(
    monkeypatch: pytest.MonkeyPatch,
    mqtt_client: FakeMQTTClient,
) -> None:
    monkeypatch.setattr(
        "pioreactor.actions.pump.utils.managed_lifecycle",
        lambda *args, **kwargs: _FakeManagedLifecycle(mqtt_client),
    )


def setup_function():
    cal = structs.SimplePeristalticPumpCalibration(
        calibration_name="setup_function",
        curve_data_=_poly_curve([1.0, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=60,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )
    cal.set_as_active_calibration_for_device("media_pump")
    cal.set_as_active_calibration_for_device("alt_media_pump")
    cal.set_as_active_calibration_for_device("waste_pump")

    cal.save_to_disk_for_device("media_pump")
    cal.save_to_disk_for_device("alt_media_pump")
    cal.save_to_disk_for_device("waste_pump")


@pytest.mark.parametrize(
    "action, device",
    [(add_media, "media_pump"), (add_alt_media, "alt_media_pump"), (remove_waste, "waste_pump")],
)
def test_pump_runs_on_its_installed_port(
    monkeypatch: pytest.MonkeyPatch, action: Callable[..., float], device: str
) -> None:
    pins: list[int] = []

    def record_pin(unit: str, experiment: str, pin: int, **kwargs: Any) -> PWMPump:
        pins.append(pin)
        return PWMPump(unit, experiment, pin, **kwargs)

    monkeypatch.setattr("pioreactor.actions.pump.PWMPump", record_pin)
    client = FakeMQTTClient()
    action(
        ml=0.01, unit=unit, experiment="installed_port", mqtt_client=client, cancel_event=threading.Event()
    )
    assert pins == [installed_pump_pin(device)]


def test_pump_io() -> None:
    exp = "test_pump_io"
    ml = 0.01
    assert ml == add_media(ml=ml, unit=unit, experiment=exp)
    assert ml == add_alt_media(ml=ml, unit=unit, experiment=exp)
    assert ml == remove_waste(ml=ml, unit=unit, experiment=exp)

    duration = 0.01
    assert duration == add_media(duration=duration, unit=unit, experiment=exp)
    assert duration == add_alt_media(duration=duration, unit=unit, experiment=exp)
    assert duration == remove_waste(duration=duration, unit=unit, experiment=exp)


def test_public_add_media_updates_bioreactor_state() -> None:
    exp = "test_public_add_media_updates_bioreactor_state"

    with dosing_events_to_bioreactor_projector(unit, exp):
        assert bioreactor.get_bioreactor_value(exp, "current_volume_ml") == pytest.approx(14.0)

        # Fast, but still long enough to report progress before the final event.
        calibration = _linear_pump_calibration(slope=10.0)
        moved_ml = add_media(ml=1.25, unit=unit, experiment=exp, calibration=calibration)
        assert wait_for(
            lambda: bioreactor.get_bioreactor_value(exp, "current_volume_ml")
            == pytest.approx(15.25, abs=0.0002)
        )

    assert moved_ml == pytest.approx(1.25)
    assert bioreactor.get_bioreactor_value(exp, "current_volume_ml") == pytest.approx(15.25, abs=0.0002)


def test_public_add_alt_media_updates_bioreactor_state() -> None:
    exp = "test_public_add_alt_media_updates_bioreactor_state"

    with dosing_events_to_bioreactor_projector(unit, exp):
        calibration = _linear_pump_calibration(slope=10.0)
        moved_ml = add_alt_media(ml=1.0, unit=unit, experiment=exp, calibration=calibration)
        assert wait_for(
            lambda: bioreactor.get_bioreactor_value(exp, "current_volume_ml")
            == pytest.approx(15.0, abs=0.0002)
        )

    assert moved_ml == pytest.approx(1.0)
    assert bioreactor.get_bioreactor_value(exp, "current_volume_ml") == pytest.approx(15.0, abs=0.0002)
    assert bioreactor.get_bioreactor_value(exp, "alt_media_fraction") == pytest.approx(1 / 15, abs=0.0002)


def test_pump_fails_if_calibration_not_present() -> None:
    exp = "test_pump_fails_if_calibration_not_present"

    with local_persistent_storage("active_calibrations") as c:
        c.pop("media_pump")
        c.pop("alt_media_pump")
        c.pop("waste_pump")

    with pytest.raises(CalibrationError):
        add_media(ml=1.0, unit=unit, experiment=exp)

    with pytest.raises(CalibrationError):
        add_alt_media(ml=1.0, unit=unit, experiment=exp)

    with pytest.raises(CalibrationError):
        remove_waste(ml=1.0, unit=unit, experiment=exp)


def test_pump_io_doesnt_allow_negative() -> None:
    exp = "test_pump_io_doesnt_allow_negative"
    with pytest.raises(ValueError):
        add_media(ml=-1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        add_alt_media(ml=-1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        remove_waste(ml=-1, unit=unit, experiment=exp)

    with pytest.raises(ValueError):
        add_media(duration=-1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        add_alt_media(duration=-1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        remove_waste(duration=-1, unit=unit, experiment=exp)


def test_negative_duration_is_rejected_before_constructing_pump(monkeypatch) -> None:
    exp = "test_negative_duration_is_rejected_before_constructing_pump"

    class FailIfConstructed:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("PWMPump should not be constructed for negative durations")

    monkeypatch.setattr("pioreactor.actions.pump.PWMPump", FailIfConstructed)

    with pytest.raises(ValueError):
        add_media(duration=-1, unit=unit, experiment=exp)


def test_pump_io_cant_set_both_duration_and_ml() -> None:
    exp = "test_pump_io_cant_set_both_duration_and_ml"
    with pytest.raises(ValueError):
        add_media(ml=1, duration=1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        add_alt_media(ml=1, duration=1, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        remove_waste(ml=1, duration=1, unit=unit, experiment=exp)


def test_pump_io_cant_combine_continuous_mode_with_duration_or_ml() -> None:
    exp = "test_pump_io_cant_combine_continuous_mode_with_duration_or_ml"
    with pytest.raises(ValueError):
        add_media(ml=1, continuously=True, unit=unit, experiment=exp)
    with pytest.raises(ValueError):
        remove_waste(duration=1, continuously=True, unit=unit, experiment=exp)


def test_stopping_one_independent_pump_leaves_the_other_running() -> None:
    experiment = "test_independent_pump_stop"
    feed_pin = installed_pump_pin("media_pump")
    harvest_pin = installed_pump_pin("waste_pump")
    for role, name in (("media", "feed"), ("waste", "harvest")):
        pump_registry.update_registry("edit", f"{role}_pump", {"name": name, "role": None})

    with ThreadPoolExecutor(max_workers=2) as pool, create_client() as feed, create_client() as harvest:
        first = pool.submit(run_pump, "feed", duration=5, experiment=experiment, mqtt_client=feed)
        second = pool.submit(run_pump, "harvest", duration=5, experiment=experiment, mqtt_client=harvest)
        with local_intermittent_storage("pwm_dc") as cache:
            assert wait_for(lambda: cache.get(feed_pin, 0) > 0 and cache.get(harvest_pin, 0) > 0, timeout=2.0)
        assert all(is_pio_job_running(["pump:feed", "pump:harvest"]))
        wait_for_broker(feed)
        wait_for_broker(harvest)
        publish(f"pioreactor/{unit}/{experiment}/pump:feed/$state/set", b"disconnected")
        first.result(timeout=2)
        assert not is_pio_job_running("pump:feed")
        assert is_pio_job_running("pump:harvest")
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(feed_pin, 0) == 0
            assert cache[harvest_pin] > 0
        with pytest.raises(ValueError, match="Stop dosing"):
            pump_registry.update_registry("remove", "waste_pump")
        publish(f"pioreactor/{unit}/{experiment}/pump:harvest/$state/set", b"disconnected")
        second.result(timeout=2)


def test_pump_will_disconnect_via_mqtt() -> None:
    exp = "test_pump_will_disconnect_via_mqtt"

    class ThreadWithReturnValue(threading.Thread):
        def __init__(self, *init_args, **init_kwargs) -> None:
            threading.Thread.__init__(self, *init_args, **init_kwargs)
            self._return = None

        def run(self):
            self._return = self._target(*self._args, **self._kwargs)

        def join(self):
            threading.Thread.join(self)
            return self._return

    volume_updates = []

    def collect_updates(msg):
        volume_updates.append(json.loads(msg.payload.decode()))

    subscribe_and_callback(collect_updates, f"pioreactor/{unit}/{exp}/events/dosing", allow_retained=False)

    expected_ml = 10
    t = ThreadWithReturnValue(target=add_media, args=(unit, exp, expected_ml), daemon=True)
    t.start()

    assert wait_for(lambda: is_pio_job_running("add_media"), timeout=1.0)
    assert wait_for(lambda: len(volume_updates) > 0, timeout=1.0)
    publish(
        f"pioreactor/{unit}/{exp}/add_media/$state/set",
        b"disconnected",
        qos=QOS.AT_LEAST_ONCE,
    )
    resulting_ml = t.join()

    assert resulting_ml < expected_ml

    assert wait_for(lambda: len(volume_updates) >= 2, timeout=1.0)
    assert volume_updates[0]["volume_change"] > 0
    assert all(update["volume_change"] >= 0 for update in volume_updates)


def test_continuously_running_waste_pump_will_disconnect_via_mqtt() -> None:
    exp = "test_continuously_running_waste_pump_will_disconnect_via_mqtt"
    volume_updates = []

    class ThreadWithReturnValue(threading.Thread):
        def __init__(self, *init_args, **init_kwargs) -> None:
            threading.Thread.__init__(self, *init_args, **init_kwargs)
            self._return = None

        def run(self):
            self._return = self._target(*self._args, **self._kwargs)

        def join(self):
            threading.Thread.join(self)
            return self._return

    def collect_updates(msg):
        volume_updates.append(json.loads(msg.payload.decode()))

    subscribe_and_callback(collect_updates, f"pioreactor/{unit}/{exp}/events/dosing", allow_retained=False)

    t = ThreadWithReturnValue(
        target=remove_waste,
        args=(unit, exp),
        kwargs={"continuously": True},
        daemon=True,
    )
    t.start()

    assert wait_for(lambda: is_pio_job_running("remove_waste"), timeout=1.0)
    assert wait_for(lambda: len(volume_updates) > 0, timeout=1.0)
    pin = installed_pump_pin("waste_pump")
    with local_intermittent_storage("pwm_dc") as cache:
        assert cache[pin] > 0

    with timing.catchtime() as elapsed_time:
        publish(
            f"pioreactor/{unit}/{exp}/remove_waste/$state/set",
            b"disconnected",
            qos=QOS.AT_LEAST_ONCE,
        )
        assert elapsed_time() < 1.5

    resulting_ml = t.join()
    assert resulting_ml > 0.0
    assert volume_updates
    assert sum(update["volume_change"] for update in volume_updates) > 0.0

    with local_intermittent_storage("pwm_dc") as cache:
        assert cache.get(pin, 0) == 0


def test_continuous_media_does_not_start_when_vial_is_at_max_safe_fill(monkeypatch) -> None:
    exp = "test_continuous_media_does_not_start_when_vial_is_at_max_safe_fill"
    bioreactor.set_bioreactor_value(
        exp, "current_volume_ml", get_pioreactor_model().reactor_max_fill_volume_ml
    )

    class FailIfConstructed:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("PWMPump should not be constructed when the vial is full")

    monkeypatch.setattr("pioreactor.actions.pump.PWMPump", FailIfConstructed)

    moved_ml = add_media(unit=unit, experiment=exp, continuously=True)

    assert moved_ml == pytest.approx(0.0)


def test_continuous_media_rechecks_safe_headroom_while_running(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_continuous_media_rechecks_safe_headroom_while_running"
    maximum = get_pioreactor_model().reactor_max_fill_volume_ml
    reads = 0

    def volume(*args: object) -> float:
        nonlocal reads
        reads += 1
        return maximum - 5 if reads <= 3 else maximum

    monkeypatch.setattr("pioreactor.actions.pump.bioreactor.get_bioreactor_value", volume)
    client, dosing_events = _fake_client_collecting_dosing_events(exp)
    _set_up_deterministic_pump_action(monkeypatch, client)
    moved = add_media(
        unit=unit,
        experiment=exp,
        continuously=True,
        calibration=_linear_pump_calibration(),
        mqtt_client=client,
    )
    assert 0 < moved < 1
    assert sum(dosing_events) == pytest.approx(moved)
    with local_intermittent_storage("pwm_locks") as cache:
        assert installed_pump_pin("media_pump") not in cache


def test_pump_publishes_to_state() -> None:
    exp = "test_pump_publishes_to_state"

    add_media(ml=0.01, unit=unit, experiment=exp)
    r = subscribe(f"pioreactor/{unit}/{exp}/add_media/$state", timeout=1.0)
    if r is not None:
        assert r.payload.decode() == "disconnected"
    else:
        assert False


def test_pump_can_be_interrupted() -> None:
    experiment = "test_pump_can_be_interrupted"
    calibration = structs.SimplePeristalticPumpCalibration(
        calibration_name="setup_function",
        curve_data_=_poly_curve([1.0, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=100,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )

    with PWMPump(unit=unit, experiment=experiment, pin=13, calibration=calibration) as p:
        p.continuously(block=False)
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache[13] == 100

        p.stop()
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0

        p.by_duration(seconds=100, block=False)
        assert p.run.started.wait(1)
        p.publish_duty_cycles()  # Nonblocking callers own telemetry.
        with local_intermittent_storage("pwm_dc") as cache:
            assert wait_for(lambda: cache.get(13, 0) == 100, timeout=1.0)
            assert cache[13] == 100

        p.stop()
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0

        p.by_volume(ml=100, block=False)
        assert p.run.started.wait(1)
        p.publish_duty_cycles()
        with local_intermittent_storage("pwm_dc") as cache:
            assert wait_for(lambda: cache.get(13, 0) == 100, timeout=1.0)
            assert cache[13] == 100

        p.stop()
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0


def test_pump_stop_is_safe_after_pwm_cleanup() -> None:
    experiment = "test_pump_stop_is_safe_after_pwm_cleanup"
    calibration = structs.SimplePeristalticPumpCalibration(
        calibration_name="setup_function",
        curve_data_=_poly_curve([1.0, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=100,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )

    pump = PWMPump(unit=unit, experiment=experiment, pin=13, calibration=calibration)
    pump.continuously(block=False)

    pump.clean_up()
    pump.stop()

    with local_intermittent_storage("pwm_dc") as cache:
        assert cache.get(13, 0) == 0


@pytest.mark.parametrize("block", [True, False])
def test_timed_pump_stops_after_hardware_start_failure(monkeypatch: pytest.MonkeyPatch, block: bool) -> None:
    pump = PWMPump(unit=unit, experiment="start_failure", pin=13, calibration=_linear_pump_calibration())

    def failing_start(dc: float) -> None:
        pump.pwm._pwm.dc = dc
        raise OSError("start failed after enabling output")

    monkeypatch.setattr(pump.pwm._pwm, "start", failing_start)
    with pytest.raises(OSError, match="start failed"):
        with pump:
            pump.by_duration(10, block=block)
    assert pump.pwm._pwm.dc == 0
    assert pump.interrupt.is_set()
    assert not pump.pwm.is_locked()


def test_pump_context_cleans_up_after_stop_serialization_failure(mocker) -> None:
    pump = PWMPump(
        unit=unit,
        experiment="test_pump_context_cleans_up_after_stop_serialization_failure",
        pin=13,
        calibration=_linear_pump_calibration(),
    )
    with pump:
        pump.continuously(block=False)
        mocker.patch.object(pump.pwm, "_serialize", side_effect=OSError("PWM bookkeeping failed"))

    assert pump.interrupt.is_set()
    assert pump.pwm._is_cleaned_up
    assert not pump.pwm.is_locked()


@pytest.mark.timeout(5)
@pytest.mark.parametrize("cancel_during_telemetry", [False, True])
def test_pump_accounts_for_volume_despite_pwm_telemetry_failure(
    monkeypatch: pytest.MonkeyPatch, cancel_during_telemetry: bool
) -> None:
    experiment = "pump_telemetry_failure_accounting"
    mqtt_client, events = _fake_client_collecting_dosing_events(experiment)
    cancel = threading.Event()
    calibration = _linear_pump_calibration(slope=2.0)
    calibration.curve_data_ = _poly_curve([2.0, 0.1])
    pump = PWMPump(
        unit=unit,
        experiment=experiment,
        pin=13,
        calibration=calibration,
        mqtt_client=cast(Any, mqtt_client),
        cancel_events=(cancel,),
    )
    monkeypatch.setattr("pioreactor.actions.pump.PWMPump", lambda *args, **kwargs: pump)
    telemetry_attempts: list[float] = []

    def fail_telemetry() -> None:
        telemetry_attempts.append(pump.pwm.duty_cycle)
        if cancel_during_telemetry:
            cancel.set()
        raise OSError("PWM bookkeeping failed")

    monkeypatch.setattr(pump.pwm, "_serialize", fail_telemetry)
    duration = 10.0 if cancel_during_telemetry else 0.01
    moved = add_media(
        duration=duration,
        unit=unit,
        experiment=experiment,
        calibration=calibration,
        mqtt_client=mqtt_client,
        cancel_event=cancel,
    )

    assert telemetry_attempts
    if cancel_during_telemetry:
        assert telemetry_attempts[0] > 0
        assert not pump.completed
        assert 0 < moved < calibration.duration_to_ml(duration)
        assert moved == pytest.approx(calibration.duration_to_ml(pump.elapsed))
    else:
        assert pump.completed
        assert moved == pytest.approx(calibration.duration_to_ml(duration))
    assert sum(events) == pytest.approx(moved)
    assert pump.interrupt.is_set()
    assert pump.pwm.duty_cycle == 0.0
    assert pump.pwm._is_cleaned_up
    assert not pump.pwm.is_locked()
    with local_intermittent_storage("pwm_dc") as cache:
        assert pump.pin not in cache


def test_dosing_event_publish_failure_still_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_dosing_event(topic: str, payload: bytes, **kwargs: Any) -> None:
        if topic.endswith("/events/dosing"):
            raise OSError("Dosing event publish failed")

    client = FakeMQTTClient(on_publish=fail_dosing_event)
    _set_up_deterministic_pump_action(monkeypatch, client)
    with pytest.raises(OSError, match="Dosing event publish failed"):
        add_media(
            duration=0.01,
            unit=unit,
            experiment="dosing_event_publish_failure",
            calibration=_linear_pump_calibration(),
        )
    with local_intermittent_storage("pwm_locks") as cache:
        assert installed_pump_pin("media_pump") not in cache


def test_pump_context_exit_after_pwm_cleanup_stops_worker_without_republishing() -> None:
    experiment = "test_pump_context_exit_after_pwm_cleanup_stops_worker_without_republishing"
    calibration = structs.SimplePeristalticPumpCalibration(
        calibration_name="setup_function",
        curve_data_=_poly_curve([1.0, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=100,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )
    mqtt_items: list[dict[str, float]] = []

    def collect(msg) -> None:
        payload = msg.payload.decode()
        if payload:
            mqtt_items.append(json.loads(payload)["channels"])

    subscribe_and_callback(collect, f"pioreactor/{unit}/{experiment}/pwms/channel_dc", allow_retained=False)

    with PWMPump(unit=unit, experiment=experiment, pin=13, calibration=calibration) as pump:
        pump.by_duration(seconds=100, block=False)
        assert pump.run.started.wait(1)
        pump.publish_duty_cycles()
        with local_intermittent_storage("pwm_dc") as cache:
            assert wait_for(lambda: cache.get(13, 0) == 100, timeout=1.0)
        pump.clean_up()  # Simulate the PWM signal handler running before context teardown.
        assert pump.pwm.is_cleaned_up

    assert pump.interrupt.is_set()
    assert wait_for(lambda: bool(mqtt_items) and mqtt_items[-1] == {}, timeout=1.0)
    assert sum(payload == {} for payload in mqtt_items) == 1


def test_add_media_publishes_single_empty_pwm_payload_on_shutdown() -> None:
    experiment = "test_add_media_publishes_single_empty_pwm_payload_on_shutdown"

    mqtt_items: list[dict[str, float]] = []

    def collect(msg) -> None:
        payload = msg.payload.decode()
        if not payload:
            return
        mqtt_items.append(json.loads(payload)["channels"])

    subscribe_and_callback(collect, f"pioreactor/{unit}/{experiment}/pwms/channel_dc", allow_retained=False)

    moved_ml = add_media(ml=0.01, unit=unit, experiment=experiment)

    assert moved_ml == pytest.approx(0.01)
    assert wait_for(lambda: bool(mqtt_items) and mqtt_items[-1] == {}, timeout=1.0)
    assert mqtt_items[-1] == {}
    assert sum(payload == {} for payload in mqtt_items) == 1


@pytest.mark.parametrize("requested_ml", [0.001, 0.01, 0.5, 0.8, 1.0])
def test_finite_pump_event_total_matches_returned_volume(
    monkeypatch: pytest.MonkeyPatch, requested_ml: float
) -> None:
    experiment = "finite_pump_event_total"
    client, events = _fake_client_collecting_dosing_events(experiment)
    _set_up_deterministic_pump_action(monkeypatch, client)
    moved = add_media(
        ml=requested_ml,
        unit=unit,
        experiment=experiment,
        calibration=_linear_pump_calibration(slope=20),
        mqtt_client=client,
    )
    assert moved == pytest.approx(requested_ml)
    assert sum(events) == pytest.approx(moved)
    assert all(volume > 0 for volume in events)


def test_interrupted_finite_pump_published_total_matches_returned_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = "interrupted_pump_event_total"
    cancel = threading.Event()
    events: list[float] = []

    def record(topic: str, payload: bytes, **kwargs: Any) -> None:
        if topic.endswith("/events/dosing"):
            events.append(json.loads(payload)["volume_change"])
            cancel.set()

    client = FakeMQTTClient(on_publish=record)
    _set_up_deterministic_pump_action(monkeypatch, client)
    moved = add_media(
        ml=5,
        unit=unit,
        experiment=experiment,
        cancel_event=cancel,
        calibration=_linear_pump_calibration(),
        mqtt_client=client,
    )
    assert 0 < moved < 1
    assert sum(events) == pytest.approx(moved)
    assert all(volume >= 0 for volume in events)


def test_zero_volume_request_keeps_pwm_off_and_emits_no_dosing_event(monkeypatch) -> None:
    experiment = "test_zero_volume_request_keeps_pwm_off_and_emits_no_dosing_event"
    pin = installed_pump_pin("media_pump")
    calibration = _linear_pump_calibration()
    client, dosing_events = _fake_client_collecting_dosing_events(experiment)

    _set_up_deterministic_pump_action(monkeypatch, client)

    moved_ml = add_media(
        ml=0.0,
        unit=unit,
        experiment=experiment,
        calibration=calibration,
        mqtt_client=cast(Any, client),
    )

    with local_intermittent_storage("pwm_dc") as pwm_dc:
        assert pwm_dc.get(pin, 0) == 0
    with local_intermittent_storage("pwm_locks") as pwm_locks:
        assert pin not in pwm_locks

    assert moved_ml == pytest.approx(0.0)
    assert dosing_events == []


def test_immediate_completion_cleans_up_pwm_state_and_lock(monkeypatch) -> None:
    experiment = "test_immediate_completion_cleans_up_pwm_state_and_lock"
    requested_ml = 0.01
    pin = installed_pump_pin("media_pump")
    calibration = _linear_pump_calibration(slope=20.0)
    client, dosing_events = _fake_client_collecting_dosing_events(experiment)

    _set_up_deterministic_pump_action(monkeypatch, client)

    moved_ml = add_media(
        ml=requested_ml,
        unit=unit,
        experiment=experiment,
        calibration=calibration,
        mqtt_client=cast(Any, client),
    )

    with local_intermittent_storage("pwm_dc") as pwm_dc:
        assert pwm_dc.get(pin, 0) == 0
    with local_intermittent_storage("pwm_locks") as pwm_locks:
        assert pin not in pwm_locks

    assert moved_ml == pytest.approx(requested_ml)
    assert dosing_events == [pytest.approx(requested_ml)]


def test_pumps_can_run_in_background() -> None:
    experiment = "test_pumps_can_run_in_background"

    calibration = structs.SimplePeristalticPumpCalibration(
        calibration_name="setup_function",
        curve_data_=_poly_curve([1.0, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=60,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )
    with PWMPump(unit=unit, experiment=experiment, pin=13, calibration=calibration) as p:
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0

        p.by_volume(ml=100, block=False)
        assert p.run.started.wait(1)
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0  # No automatic reporting from the hardware worker.
        assert p.pwm.duty_cycle == 60
        p.publish_duty_cycles()
        with local_intermittent_storage("pwm_dc") as cache:
            assert wait_for(lambda: cache.get(13, 0) == 60, timeout=1.0)
            assert cache.get(13, 0) == 60

        p.stop()
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache.get(13, 0) == 0


def test_published_mqtt_data_is_the_same_as_requested() -> None:
    exp = "test_published_mqtt_data_is_the_same_as_requested"

    dosing_events: list[float] = []

    def collect_dosing_events(msg: MQTTMessage) -> None:
        dosing_events.append(json.loads(msg.payload)["volume_change"])

    # Keep the fractional volume and allow progress reports before the final event.
    calibration = _linear_pump_calibration(slope=25.0)
    vol = 5.12314
    with subscribe_and_callback(
        collect_dosing_events, f"pioreactor/{unit}/{exp}/events/dosing", allow_retained=False
    ):
        for pump in (add_media, remove_waste):
            dosing_events.clear()
            assert pump(unit=unit, experiment=exp, ml=vol, calibration=calibration) == vol
            assert wait_for(lambda: sum(dosing_events) == vol)


def test_can_provide_mqtt_client() -> None:
    experiment = "test_can_provide_mqtt_client"
    client = create_client(hostname="localhost")
    try:
        assert wait_for(client.is_connected, timeout=1.0)
        add_media(ml=0.01, unit=unit, experiment=experiment, mqtt_client=client)
        info = client.publish(topic="test_can_provide_mqtt_client", payload="hello!")
        info.wait_for_publish()
    finally:
        client.shutdown()


@pytest.mark.parametrize("hat, controller", [((2, 0), None), ((1, 2), "hat_mcu")])
def test_firmware_pumps_never_use_pi_gpio(
    monkeypatch: pytest.MonkeyPatch, hat: tuple[int, int], controller: str | None
) -> None:
    from pioreactor.actions import pump
    from pioreactor.exc import HardwareError

    monkeypatch.setattr(pump, "hardware_version_info", hat)
    monkeypatch.setattr(pump, "get_pwm_controller", lambda: controller)
    monkeypatch.setattr(pump, "get_pwm_to_pin_map", lambda: pytest.fail("Unexpected GPIO lookup"))
    with pytest.raises(HardwareError, match="Firmware-controlled"):
        add_media(unit=unit, experiment="firmware_dispatch", duration=1.0)
