# -*- coding: utf-8 -*-
# test_monitor
import time
from queue import Queue
from threading import Event
from types import SimpleNamespace
from typing import Any
from typing import Callable
from typing import cast
from unittest.mock import Mock

import pytest
import zeroconf
from msgspec.json import encode
from pioreactor import bioreactor
from pioreactor import structs
from pioreactor.background_jobs.monitor import button_controls_enabled_from_config
from pioreactor.background_jobs.monitor import Monitor
from pioreactor.mureq import HTTPException
from pioreactor.pubsub import collect_all_logs_of_level
from pioreactor.types import MQTTMessage
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_unit_name


@pytest.mark.parametrize("recovers", [True, False])
def test_webserver_check_during_restart(monkeypatch: pytest.MonkeyPatch, recovers: bool) -> None:
    monitor = Mock(spec=Monitor)
    monitor.LOST = Monitor.LOST
    monitor.logger = Mock()
    probe = Mock(
        side_effect=[HTTPException(), Mock(ok=False), Mock(ok=True)] if recovers else HTTPException()
    )
    monkeypatch.setattr("pioreactor.background_jobs.monitor.whoami.is_testing_env", lambda: False)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.get_from", probe)
    monkeypatch.setattr("pioreactor.utils.time.sleep", Mock())

    Monitor.check_for_webserver(monitor)

    if recovers:
        assert probe.call_count == 3
        monitor.set_state.assert_not_called()
        monitor.flicker_led_with_error_code.assert_not_called()
    else:
        assert probe.call_count == 6
        monitor.set_state.assert_called_once_with(Monitor.LOST)
        monitor.flicker_led_with_error_code.assert_called_once()


@pytest.mark.parametrize(("leader", "status"), [(True, False), (False, True), (False, None)])
def test_clock_sync_check_is_quiet(
    monkeypatch: pytest.MonkeyPatch, leader: bool, status: bool | None
) -> None:
    monitor = object.__new__(Monitor)
    monitor.logger = Mock()
    probe = Mock(return_value=status)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.whoami.am_I_leader", lambda: leader)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.is_clock_synchronized", probe)

    monitor.check_clock_sync()

    monitor.logger.warning.assert_not_called()
    if leader:
        probe.assert_not_called()


def test_clock_sync_warns_when_unsynchronised(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = object.__new__(Monitor)
    monitor.logger = Mock()
    monkeypatch.setattr("pioreactor.background_jobs.monitor.whoami.am_I_leader", lambda: False)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.is_clock_synchronized", lambda: False)

    monitor.check_clock_sync()

    monitor.logger.warning.assert_called_once()


@pytest.mark.parametrize(
    ("config_value", "cpu_count", "expected"),
    [
        ("auto", 1, False),
        ("auto", 2, True),
        ("auto", None, True),
        ("true", 1, True),
        ("1", 1, True),
        ("false", 2, False),
        ("0", 2, False),
    ],
)
def test_button_controls_enabled_from_config(
    config_value: str, cpu_count: int | None, expected: bool
) -> None:
    assert button_controls_enabled_from_config(config_value, cpu_count) is expected


def test_button_controls_enabled_from_config_rejects_unknown_value() -> None:
    with pytest.raises(ValueError):
        button_controls_enabled_from_config("maybe", 1)


def test_monitor_button_controls_enabled_defaults_to_enabled_for_invalid_config(monkeypatch) -> None:
    monitor = object.__new__(Monitor)
    warning_messages: list[str] = []

    monkeypatch.setattr(
        "pioreactor.background_jobs.monitor.config.get",
        lambda *_args, **_kwargs: "maybe",
    )
    monkeypatch.setattr("pioreactor.background_jobs.monitor.os.cpu_count", lambda: 1)
    monitor.logger = cast(Any, SimpleNamespace(warning=warning_messages.append))

    assert monitor.button_controls_enabled() is True
    assert warning_messages == [
        "[monitor.config] enable_button must be one of: auto, true, false. Defaulting to enabled."
    ]


def test_monitor_self_check_interval_zero_runs_once_without_starting_timer(monkeypatch) -> None:
    monitor = object.__new__(Monitor)
    calls: list[str] = []

    monkeypatch.setattr(
        "pioreactor.background_jobs.monitor.config.getfloat",
        lambda *_args, **_kwargs: 0.0,
    )
    monkeypatch.setattr(monitor, "self_checks", lambda: calls.append("self_checks"))

    assert monitor.start_self_check_thread() is None
    assert calls == ["self_checks"]


def test_monitor_set_versions_ignores_unknown_keys_without_mutating_input(monkeypatch) -> None:
    monkeypatch.setattr(Monitor, "_publish_setting", lambda self, setting: None)

    monitor = object.__new__(Monitor)
    monitor.versions = {
        "app": "1.0.0",
        "hat": "1.0",
        "firmware": "2.0",
        "hat_serial": "abc",
        "rpi_machine": "pi",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    update = {"app": "1.0.1", "timestamp": "2026-01-02T00:00:00Z", "extra": "ignored"}

    monitor.set_versions(update)

    assert monitor.versions["app"] == "1.0.1"
    assert monitor.versions["timestamp"] == "2026-01-02T00:00:00Z"
    assert monitor.versions["hat"] == "1.0"
    assert "extra" not in monitor.versions
    assert update == {"app": "1.0.1", "timestamp": "2026-01-02T00:00:00Z", "extra": "ignored"}


@pytest.mark.skip(
    reason="pio-e3fo: Monitor no longer runs a Zeroconf ServiceBrowser; migrate discovery notification coverage to the current discovery owner."
)
def test_monitor_alerts_on_found_worker() -> None:
    experiment = "test_monitor_alerts_on_found_worker"

    r = zeroconf.Zeroconf()
    info = zeroconf.ServiceInfo(
        "_pio-worker._tcp.local.",
        "pioreactor-worker-on-workerX._pio-worker._tcp.local.",
        addresses=[b"\xc0\xa8\x01\x00"],  # "192.168.1.0"
        server="workerX.local.",
        port=1234,
    )

    r.register_service(info)

    with collect_all_logs_of_level("NOTICE", get_unit_name(), experiment) as logs:
        with Monitor(unit=get_unit_name(), experiment=experiment):
            time.sleep(20)

        assert len(logs) > 0

    r.unregister_service(info)


@pytest.mark.skip(
    reason="pio-e3fo: Monitor no longer runs a Zeroconf ServiceBrowser; migrate known-worker filtering coverage to the current discovery owner."
)
def test_monitor_doesnt_alert_if_already_in_cluster() -> None:
    experiment = "test_monitor_doesnt_alert_if_already_in_cluster"

    r = zeroconf.Zeroconf()

    info = zeroconf.ServiceInfo(
        "_pio-worker._tcp.local.",
        "pioreactor-worker-on-unit2._pio-worker._tcp.local.",
        addresses=[b"\xc0\xa8\x01\x00"],
        server="unit2.local.",
        port=1234,
    )

    r.register_service(info)

    with collect_all_logs_of_level("NOTICE", get_unit_name(), experiment) as logs:
        with Monitor(unit=get_unit_name(), experiment=experiment):
            time.sleep(20)

        assert len(logs) == 1

    r.unregister_service(info)


def test_monitor_projects_dosing_events_into_bioreactor() -> None:
    unit = get_unit_name()
    experiment = "test_monitor_projects_dosing_events_into_bioreactor"

    monitor = object.__new__(Monitor)
    monitor.unit = unit
    monitor.pub_client = cast(Any, None)
    monitor.update_bioreactor_state_from_dosing_event(
        SimpleNamespace(
            topic=f"pioreactor/{unit}/{experiment}/events/dosing",
            payload=encode(
                structs.DosingEvent(
                    volume_change=1.5,
                    event="add_alt_media",
                    source_of_event="test",
                    timestamp=current_utc_datetime(),
                )
            ),
        )
    )

    assert bioreactor.get_bioreactor_value(experiment, "current_volume_ml") == pytest.approx(15.5)
    assert bioreactor.get_bioreactor_value(experiment, "alt_media_fraction") == pytest.approx(
        1.5 / 15.5, abs=0.0001
    )


def test_monitor_projects_custom_add_dosing_events_into_bioreactor() -> None:
    unit = get_unit_name()
    experiment = "test_monitor_projects_custom_add_dosing_events_into_bioreactor"

    monitor = object.__new__(Monitor)
    monitor.unit = unit
    monitor.pub_client = cast(Any, None)
    monitor.update_bioreactor_state_from_dosing_event(
        SimpleNamespace(
            topic=f"pioreactor/{unit}/{experiment}/events/dosing",
            payload=encode(
                structs.DosingEvent(
                    volume_change=1.0,
                    event="add_salty_media",
                    source_of_event="test",
                    timestamp=current_utc_datetime(),
                )
            ),
        )
    )

    assert bioreactor.get_bioreactor_value(experiment, "current_volume_ml") == pytest.approx(15.0)
    assert bioreactor.get_bioreactor_value(experiment, "alt_media_fraction") == pytest.approx(0.0)


def test_monitor_ignores_pump_calibration_dosing_events_for_bioreactor_projection(monkeypatch) -> None:
    unit = get_unit_name()
    experiment = "test_monitor_ignores_pump_calibration_dosing_events_for_bioreactor_projection"
    monitor = object.__new__(Monitor)
    monitor.unit = unit
    monitor.pub_client = cast(Any, None)
    apply_calls: list[structs.DosingEvent] = []

    def fake_apply_dosing_event_to_bioreactor(
        unit: str,
        experiment: str,
        dosing_event: structs.DosingEvent,
        mqtt_client=None,
    ) -> None:
        apply_calls.append(dosing_event)

    monkeypatch.setattr(bioreactor, "apply_dosing_event_to_bioreactor", fake_apply_dosing_event_to_bioreactor)

    monitor.update_bioreactor_state_from_dosing_event(
        cast(
            MQTTMessage,
            SimpleNamespace(
                topic=f"pioreactor/{unit}/{experiment}/events/dosing",
                payload=encode(
                    structs.DosingEvent(
                        volume_change=0.4,
                        event="add_media",
                        source_of_event="pump_calibration",
                        timestamp=current_utc_datetime(),
                    )
                ),
            ),
        ),
    )

    assert apply_calls == []


def test_monitor_projects_non_calibration_dosing_events_into_bioreactor(monkeypatch) -> None:
    unit = get_unit_name()
    experiment = "test_monitor_projects_non_calibration_dosing_events_into_bioreactor"
    monitor = object.__new__(Monitor)
    monitor.unit = unit
    monitor.pub_client = cast(Any, None)
    apply_calls: list[structs.DosingEvent] = []

    def fake_apply_dosing_event_to_bioreactor(
        unit: str,
        experiment: str,
        dosing_event: structs.DosingEvent,
        mqtt_client=None,
    ) -> None:
        apply_calls.append(dosing_event)

    monkeypatch.setattr(bioreactor, "apply_dosing_event_to_bioreactor", fake_apply_dosing_event_to_bioreactor)

    monitor.update_bioreactor_state_from_dosing_event(
        cast(
            MQTTMessage,
            SimpleNamespace(
                topic=f"pioreactor/{unit}/{experiment}/events/dosing",
                payload=encode(
                    structs.DosingEvent(
                        volume_change=0.4,
                        event="add_media",
                        source_of_event="test",
                        timestamp=current_utc_datetime(),
                    )
                ),
            ),
        ),
    )

    assert len(apply_calls) == 1
    assert apply_calls[0].source_of_event == "test"


def test_monitor_logs_bioreactor_projection_failures_under_message_experiment(monkeypatch) -> None:
    unit = get_unit_name()
    experiment = "test_monitor_logs_bioreactor_projection_failures_under_message_experiment"
    monitor = object.__new__(Monitor)
    monitor.unit = unit
    monitor.pub_client = cast(Any, None)
    captured_logger_request: dict[str, str | None] = {}
    warning_messages: list[str] = []

    def fake_apply_dosing_event_to_bioreactor(
        unit: str,
        experiment: str,
        dosing_event: structs.DosingEvent,
        mqtt_client=None,
    ) -> None:
        raise ValueError("projection failed")

    class StubLogger:
        def warning(self, message: str) -> None:
            warning_messages.append(message)

    def fake_create_logger(
        name: str,
        unit: str | None = None,
        experiment: str | None = None,
        source: str = "app",
        task: str | None = None,
        to_mqtt: bool = True,
        pub_client=None,
        log_file_location: str = "",
    ) -> StubLogger:
        captured_logger_request["name"] = name
        captured_logger_request["unit"] = unit
        captured_logger_request["experiment"] = experiment
        captured_logger_request["task"] = task
        return StubLogger()

    monkeypatch.setattr(bioreactor, "apply_dosing_event_to_bioreactor", fake_apply_dosing_event_to_bioreactor)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.create_logger", fake_create_logger)

    monitor.update_bioreactor_state_from_dosing_event(
        cast(
            MQTTMessage,
            SimpleNamespace(
                topic=f"pioreactor/{unit}/{experiment}/events/dosing",
                payload=encode(
                    structs.DosingEvent(
                        volume_change=0.4,
                        event="add_media",
                        source_of_event="test",
                        timestamp=current_utc_datetime(),
                    )
                ),
            ),
        ),
    )

    assert warning_messages == ["projection failed"]
    assert captured_logger_request == {
        "name": f"bioreactor.{experiment}",
        "unit": unit,
        "experiment": experiment,
        "task": "bioreactor",
    }


@pytest.mark.parametrize("state", [b"init", b"ready", b"sleeping"])
def test_bridge_only_disconnects_retained_states_without_a_matching_job(
    monkeypatch: pytest.MonkeyPatch, state: bytes
) -> None:
    monitor = object.__new__(Monitor)
    monitor.unit = get_unit_name()
    monitor._dosing_event_messages = Queue()
    subscribe = Mock()
    publish = Mock()
    monkeypatch.setattr(monitor, "subscribe_and_callback", subscribe)
    monkeypatch.setattr(monitor, "publish", publish)
    monkeypatch.setattr("pioreactor.background_jobs.monitor.uses_local_mqtt_bridge", lambda: True)
    monitor.start_passive_listeners()
    subscribe.assert_any_call(monitor.reconcile_retained_job_state, f"pioreactor/{monitor.unit}/+/+/$state")

    message = MQTTMessage()
    message.topic = f"pioreactor/{monitor.unit}/current/test_job/$state"
    message.payload = state
    message.retain = True
    with JobManager() as jobs:
        job_id = jobs.register_and_set_running(
            monitor.unit, "current", "test_job", "user", 12345, "leader", False
        )
        try:
            monitor.reconcile_retained_job_state(message)
            message.topic = f"pioreactor/{monitor.unit}/previous/test_job/$state"
            message.retain = False
            monitor.reconcile_retained_job_state(message)
            publish.assert_not_called()

            message.retain = True
            monitor.reconcile_retained_job_state(message)
            publish.assert_called_once_with(message.topic, "disconnected", retain=True)
        finally:
            jobs.set_not_running(job_id)


def test_monitor_queues_dosing_events_instead_of_processing_them_in_the_mqtt_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = object.__new__(Monitor)
    monitor.unit = get_unit_name()
    monitor._dosing_event_messages = Queue()
    subscriptions: list[tuple[Callable[[MQTTMessage], None], str | list[str]]] = []

    def capture_subscription(
        callback: Callable[[MQTTMessage], None],
        topics: str | list[str],
        **kwargs: Any,
    ) -> None:
        subscriptions.append((callback, topics))

    monkeypatch.setattr(monitor, "subscribe_and_callback", capture_subscription)

    monitor.start_passive_listeners()

    dosing_callback, dosing_topic = next(
        (callback, topics)
        for callback, topics in subscriptions
        if isinstance(topics, str) and topics.endswith("/events/dosing")
    )
    message = cast(
        MQTTMessage,
        SimpleNamespace(
            topic=f"pioreactor/{monitor.unit}/experiment/events/dosing",
            payload=b"payload",
        ),
    )
    dosing_callback(message)

    assert dosing_topic == f"pioreactor/{monitor.unit}/+/events/dosing"
    assert monitor._dosing_event_messages.get_nowait() is message


def test_monitor_processes_queued_dosing_events_in_arrival_order_until_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = object.__new__(Monitor)
    monitor._blocking_event = Event()
    monitor._dosing_event_messages = Queue()
    messages = [
        cast(MQTTMessage, SimpleNamespace(topic="first", payload=b"first")),
        cast(MQTTMessage, SimpleNamespace(topic="second", payload=b"second")),
    ]
    processed_messages: list[MQTTMessage] = []

    def process_message(message: MQTTMessage) -> None:
        processed_messages.append(message)
        if len(processed_messages) == len(messages):
            monitor._blocking_event.set()

    monkeypatch.setattr(monitor, "update_bioreactor_state_from_dosing_event", process_message)
    for message in messages:
        monitor._dosing_event_messages.put(message)

    monitor.block_until_disconnected()

    assert processed_messages == messages


def test_monitor_drains_queued_dosing_events_during_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = object.__new__(Monitor)
    monitor._blocking_event = Event()
    monitor._dosing_event_messages = Queue()
    message = cast(MQTTMessage, SimpleNamespace(topic="queued", payload=b"queued"))
    processed_messages: list[MQTTMessage] = []

    monkeypatch.setattr(
        monitor,
        "update_bioreactor_state_from_dosing_event",
        processed_messages.append,
    )
    monitor._dosing_event_messages.put(message)
    monitor._blocking_event.set()

    monitor.block_until_disconnected()

    assert processed_messages == [message]
