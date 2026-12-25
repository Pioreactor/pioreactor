# -*- coding: utf-8 -*-
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextlib import ExitStack
from pathlib import Path
from threading import current_thread
from threading import Event
from threading import main_thread
from threading import Thread
from unittest.mock import MagicMock

import pytest
from pioreactor.actions import pump as pumps
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.exc import PWMError
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.pwm import PWM
from tests.utils import FakeMQTTClient
from tests.utils import installed_pump_pin

pytestmark = pytest.mark.usefixtures("installed_pumps")


def test_thread_creation_failure_never_enables_output(monkeypatch: pytest.MonkeyPatch) -> None:
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    ) as pump:
        start = MagicMock()
        monkeypatch.setattr(pump.pwm._pwm, "start", start)
        monkeypatch.setattr(Thread, "start", MagicMock(side_effect=RuntimeError("cannot create thread")))
        with pytest.raises(RuntimeError, match="cannot create thread"):
            pump.by_duration(1, block=False)
        assert not start.called
        assert pump.wait(0)
    assert not pump.pwm.is_locked()


def test_cleanup_during_thread_start_prevents_late_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    pump = pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    )
    hardware_start = MagicMock()
    original_start = Thread.start

    def interrupted_start(thread: Thread) -> None:
        # Simulate a main-thread signal handler closing the pump during startup.
        pump.clean_up()
        original_start(thread)

    monkeypatch.setattr(pump.pwm._pwm, "start", hardware_start)
    monkeypatch.setattr(Thread, "start", interrupted_start)
    with pump:
        pump.by_duration(1, block=False)
        assert pump.wait(1)
    assert not hardware_start.called
    assert not pump.pwm.is_locked()


def test_closed_pwm_rejects_start() -> None:
    pwm = PWM(12, 100, unit="probe", experiment="probe", pub_client=FakeMQTTClient(), logger=MagicMock())
    pwm.clean_up()
    with pytest.raises(PWMError, match="closed|cleaned"):
        pwm.start(100)


def test_worker_stop_failure_is_reported_and_cleanup_closes_output(monkeypatch: pytest.MonkeyPatch) -> None:
    pump = pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    )
    original_stop = pump.pwm.stop

    def failing_worker_stop(*, serialize: bool = True) -> None:
        if current_thread() is not main_thread():
            raise OSError("worker could not stop output")
        original_stop(serialize=serialize)

    monkeypatch.setattr(pump.pwm, "stop", failing_worker_stop)
    with pytest.raises(OSError, match="worker could not stop output"):
        with pump:
            pump.by_duration(0.01, block=False)
            assert pump.wait(1)
            pump.stop()
    assert not pump.completed
    assert pump.pwm.duty_cycle == 0
    assert not pump.pwm.is_locked()


def test_dead_pump_owner_is_recovered() -> None:
    process = subprocess.Popen(["/usr/bin/true"])
    process.wait(timeout=2)
    with local_intermittent_storage("pwm_locks") as cache:
        cache[12] = f"{process.pid}:12345"
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    ) as pump:
        assert pump.pwm.is_locked()
        with local_intermittent_storage("pwm_locks") as cache:
            assert cache[12] == pump.pwm._lock_id


def test_busy_pump_is_an_error_not_zero_volume() -> None:
    from msgspec.structs import replace

    calibration = replace(pumps.get_default_calibration(), calibration_name="probe")
    pin = installed_pump_pin("waste_pump")
    with pumps.PWMPump("probe", "probe", pin, calibration, mqtt_client=FakeMQTTClient(), logger=MagicMock()):
        with pytest.raises(PWMError, match="locked|in use"):
            pumps.remove_waste(
                unit="probe",
                experiment="probe",
                ml=1,
                calibration=calibration,
                mqtt_client=FakeMQTTClient(),
                logger=MagicMock(),
            )


def run_shutdown_probe(mode: str, stop: str, root: Path) -> subprocess.CompletedProcess[str]:
    helper = Path(__file__).with_name("pump_shutdown_probe.py")
    return subprocess.run(
        [sys.executable, str(helper), mode, str(root), stop],
        env=os.environ | {"TESTING": "1", "SKIP_PLUGINS": "1", "PYTHONPATH": str(helper.parent.parent)},
        capture_output=True,
        text=True,
        timeout=15,
    )


ShutdownProbes = dict[tuple[str, str], tuple[Path, Future[subprocess.CompletedProcess[str]]]]


@pytest.fixture(scope="module")
def shutdown_probes(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[ShutdownProbes]:
    """Start the probe of every selected case up front, since they mostly sleep.

    Each probe is its own process with its own databases and an in-memory MQTT client, so they share nothing.
    """
    cases = [
        (item.callspec.params["mode"], item.callspec.params["stop"])
        for item in request.session.items
        if isinstance(item, pytest.Function)
        and item.path == request.path
        and item.originalname == "test_shutdown_drains_pump_context"
    ]
    with ThreadPoolExecutor(max_workers=5) as pool:
        probes: ShutdownProbes = {}
        for mode, stop in cases:
            root = tmp_path_factory.mktemp(f"{mode}-{stop}")
            probes[mode, stop] = (root, pool.submit(run_shutdown_probe, mode, stop, root))
        yield probes


@pytest.mark.parametrize(
    ("mode", "stop"),
    [(mode, stop) for mode in ("event", "periodic", "standalone") for stop in ("SIGINT", "SIGTERM", "mqtt")]
    + [("atexit", "none")],
)
def test_shutdown_drains_pump_context(mode: str, stop: str, shutdown_probes: ShutdownProbes) -> None:
    root, probe = shutdown_probes[mode, stop]
    result = probe.result()
    assert result.returncode == 0, result.stderr
    assert "CLEANUP_DONE" in result.stdout, result.stdout
    with temporary_config_change(config, "storage", "temporary_cache", str(root / "temporary.sqlite")):
        with local_intermittent_storage("pwm_locks") as cache:
            assert list(cache) == [], result.stdout


def test_cancelled_owner_cannot_start_a_pump(monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = Event()
    cancel.set()
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
        cancel_events=(cancel,),
    ) as pump:
        start = MagicMock()
        monkeypatch.setattr(pump.pwm._pwm, "start", start)
        pump.by_duration(10, block=True)
        assert not start.called
        assert pump.run.elapsed == 0


def test_blocked_telemetry_cannot_extend_a_dose(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = Event()
    release = Event()
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    ) as pump:

        def block_telemetry() -> None:
            entered.set()
            assert release.wait(3)

        monkeypatch.setattr(pump.pwm, "_serialize", block_telemetry)
        reporter = Thread(target=pump.publish_duty_cycles)
        try:
            pump.by_duration(0.1, block=False)
            assert pump.run.started.wait(1)
            reporter.start()
            assert entered.wait(1)
            assert pump.wait(1)
            assert pump.pwm.duty_cycle == 0
            assert pump.run.completed
        finally:
            release.set()
            if reporter.ident is not None:
                reporter.join(timeout=1)


def test_busy_constructor_does_not_change_owner_state() -> None:
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    ) as owner:
        owner.continuously(block=False)
        with pytest.raises(PWMError):
            pumps.PWMPump(
                "probe",
                "probe",
                12,
                pumps.get_default_calibration(),
                mqtt_client=FakeMQTTClient(),
                logger=MagicMock(),
            )
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache[12] == 100
        with local_intermittent_storage("pwm_locks") as cache:
            assert cache[12] == owner.pwm._lock_id


def test_pause_cancel_interrupts_without_mqtt_delivery() -> None:
    cancel = Event()
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
        cancel_events=(cancel,),
    ) as pump:
        pump.by_duration(30, block=False)
        assert pump.run.started.wait(1)
        cancel.set()
        assert pump.wait(1)
        assert not pump.run.completed
        assert pump.pwm.duty_cycle == 0


def test_busy_telemetry_database_does_not_delay_hardware_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.utils import pwm as pwm_module

    entered, release = Event(), Event()
    original_storage = pwm_module.local_intermittent_storage
    with pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    ) as pump:

        @contextmanager
        def slow_storage(name: str):
            if name == "pwm_dc" and current_thread() is not main_thread():
                entered.set()
                assert release.wait(3)
            with original_storage(name) as cache:
                yield cache

        monkeypatch.setattr(pwm_module, "local_intermittent_storage", slow_storage)
        reporter = Thread(target=pump.publish_duty_cycles)
        try:
            pump.by_duration(0.1, block=False)
            assert pump.run.started.wait(1)
            reporter.start()
            assert entered.wait(1)
            assert pump.wait(1)
            assert pump.pwm.duty_cycle == 0
        finally:
            release.set()
            if reporter.ident is not None:
                reporter.join(timeout=1)


def test_close_failure_keeps_pin_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    pump = pumps.PWMPump(
        "probe",
        "probe",
        12,
        pumps.get_default_calibration(),
        mqtt_client=FakeMQTTClient(),
        logger=MagicMock(),
    )
    monkeypatch.setattr(pump.pwm._pwm, "close", MagicMock(side_effect=OSError("cannot close hardware")))
    with pytest.raises(OSError, match="cannot close hardware"):
        pump.clean_up()
    with local_intermittent_storage("pwm_locks") as cache:
        assert cache[12] == pump.pwm._lock_id


@pytest.mark.parametrize("owner", [1, "unknown", "0:123", "1:123"])
def test_unprovably_dead_lock_is_not_reclaimed(owner: object) -> None:
    with local_intermittent_storage("pwm_locks") as cache:
        cache[12] = owner
    with pytest.raises(PWMError):
        pumps.PWMPump(
            "probe",
            "probe",
            12,
            pumps.get_default_calibration(),
            mqtt_client=FakeMQTTClient(),
            logger=MagicMock(),
        )
    with local_intermittent_storage("pwm_locks") as cache:
        assert cache[12] == owner


def test_accounting_applies_intercept_once_and_excludes_unstarted_output() -> None:
    from msgspec.structs import replace
    from pioreactor import structs
    from pioreactor.actions.pump import estimated_volume

    calibration = replace(
        pumps.get_default_calibration(), curve_data_=structs.PolyFitCoefficients(coefficients=[2.0, 0.1])
    )
    assert estimated_volume(calibration, 0, completed=False, requested_ml=5) == 0
    assert estimated_volume(calibration, 0.5, completed=False, requested_ml=5) == pytest.approx(1.1)
    assert estimated_volume(calibration, 1.0, completed=False, requested_ml=5) == pytest.approx(2.1)
    assert estimated_volume(calibration, 0.001, completed=True, requested_ml=0.001) == 0.001
    assert estimated_volume(calibration, 10, completed=False, requested_ml=5) == 5
    assert estimated_volume(calibration, 0, completed=True, requested_ml=5) == 0
    assert estimated_volume(calibration, 1, completed=True, requested_ml=-0.1) == 0
    assert estimated_volume(calibration, 0.5, completed=False, requested_ml=-0.1) == 0


def test_four_independent_pumps_start_without_waiting_for_capacity() -> None:
    with ExitStack() as stack:
        active = [
            stack.enter_context(
                pumps.PWMPump(
                    "probe",
                    "probe",
                    pin,
                    pumps.get_default_calibration(),
                    mqtt_client=FakeMQTTClient(),
                    logger=MagicMock(),
                )
            )
            for pin in (12, 13, 16, 17)
        ]
        for pump in active:
            pump.by_duration(30, block=False)
        assert all(pump.pwm.duty_cycle == 100 for pump in active)
        assert all(not pump.wait(0) for pump in active)
    assert all(pump.pwm.duty_cycle == 0 for pump in active)


def test_owned_dose_does_not_create_an_independent_job(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_job(*args, **kwargs) -> None:
        raise AssertionError("Automation-owned doses must not register another job")

    monkeypatch.setattr(pumps.utils, "managed_lifecycle", unexpected_job)
    client = FakeMQTTClient()
    cancel = Event()
    moved = pumps.remove_waste(
        unit="probe",
        experiment="probe",
        duration=0.01,
        mqtt_client=client,
        logger=MagicMock(),
        cancel_event=cancel,
    )
    assert moved > 0
    assert not client.callbacks
    assert not cancel.is_set()  # Completing one dose must not cancel the rest of the exchange.
    assert not any(call["topic"].endswith("/$state") for call in client.publish_calls)
    cancel.set()
    assert (
        pumps.remove_waste(
            unit="probe",
            experiment="probe",
            duration=1,
            mqtt_client=client,
            logger=MagicMock(),
            cancel_event=cancel,
        )
        == 0
    )


def test_only_one_contender_can_recover_a_dead_owner() -> None:
    from threading import Barrier
    from tests.utils import wait_for

    process = subprocess.Popen(["/usr/bin/true"])
    process.wait(timeout=2)
    with local_intermittent_storage("pwm_locks") as cache:
        cache[12] = f"{process.pid}:12345"
    barrier = Barrier(3)
    release = Event()
    outcomes: list[str] = []

    def contend() -> None:
        barrier.wait(timeout=2)
        try:
            with pumps.PWMPump(
                "probe",
                "probe",
                12,
                pumps.get_default_calibration(),
                mqtt_client=FakeMQTTClient(),
                logger=MagicMock(),
            ):
                outcomes.append("acquired")
                assert release.wait(3)
        except PWMError:
            outcomes.append("locked")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(contend) for _ in range(2)]
        barrier.wait(timeout=2)
        try:
            assert wait_for(lambda: len(outcomes) == 2, timeout=2)
            assert sorted(outcomes) == ["acquired", "locked"]
        finally:
            release.set()
        for future in futures:
            future.result(timeout=2)


def test_continuous_inflow_is_bounded_even_without_volume_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    from msgspec.structs import replace
    from pioreactor import structs
    from pioreactor.whoami import get_pioreactor_model

    calibration = replace(
        pumps.get_default_calibration(),
        calibration_name="probe",
        curve_data_=structs.PolyFitCoefficients(coefficients=[1.0, 0.0]),
    )
    maximum = get_pioreactor_model().reactor_max_fill_volume_ml
    monkeypatch.setattr(pumps.bioreactor, "get_bioreactor_value", lambda *args: maximum - 0.1)
    client = FakeMQTTClient()
    moved = pumps.add_media(
        unit="probe",
        experiment="probe",
        continuously=True,
        calibration=calibration,
        mqtt_client=client,
        logger=MagicMock(),
    )
    assert 0.09 <= moved < 0.2
    with local_intermittent_storage("pwm_locks") as cache:
        assert installed_pump_pin("media_pump") not in cache
    assert all(
        call["kwargs"]["qos"] == 2
        for call in client.publish_calls
        if call["topic"].endswith("/events/dosing")
    )
