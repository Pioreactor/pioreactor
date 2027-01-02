# -*- coding: utf-8 -*-
import sqlite3
from pathlib import Path

import pytest
from paho.mqtt.client import topic_matches_sub
from pioreactor import whoami
from pioreactor.config import config
from pioreactor.config import get_leader_hostname
from pioreactor.config import get_mqtt_connection
from pioreactor.config import temporary_config_changes
from pioreactor.local_bridge import bridge_topic_rules
from pioreactor.local_bridge import configure_listener
from pioreactor.local_bridge import main
from pioreactor.local_bridge import prepare_broker
from pioreactor.utils.sqlite_worker import Sqlite3Worker


@pytest.mark.parametrize(
    ("topic", "directions"),
    [
        ("worker/run/od_reading/od1", ["out"]),
        ("worker/$experiment/events/self_test", ["out"]),
        ("worker/run/events/job_run", ["out"]),
        ("worker/run/events/job_setting_changed", ["out"]),
        ("worker/run/events/dosing", ["out"]),
        ("worker/run/events/led_change", ["out"]),
        ("worker/run/dosing_events", []),
        ("worker/run/led_change_events", []),
        ("worker/run/logs/app/info", ["out"]),
        ("worker/run/od_blank/means", ["out"]),
        ("worker/run/od_blank/mean/2", []),
        ("worker/run/experiment_profile/42/experiment_profile_name", []),
        ("worker/$experiment/monitor/commands/identify", ["in"]),
        ("$broadcast/$experiment/monitor/commands/identify", ["in"]),
        ("worker/run/monitor/commands/blink_error", []),
        ("worker/$experiment/assignment", ["in"]),
        ("worker/run/od_reading/ir_led_intensity/set", ["in"]),
        ("$broadcast/run/stirring/target_rpm/set", ["in"]),
        ("other/run/od_reading/od1", []),
    ],
)
def test_bridge_routes_each_topic_once(topic: str, directions: list[str]) -> None:
    rules = (line.split() for line in bridge_topic_rules("worker").splitlines())
    assert [
        direction for _, pattern, direction, _ in rules if topic_matches_sub(pattern, f"pioreactor/{topic}")
    ] == directions


@pytest.mark.parametrize(
    ("leader", "enabled", "expected"),
    [
        (True, True, ("upstream", 8883, True)),
        (False, False, ("upstream", 8883, True)),
        (False, True, ("127.0.0.1", 1883, False)),
    ],
)
def test_mqtt_connection_by_role(
    monkeypatch: pytest.MonkeyPatch, leader: bool, enabled: bool, expected: tuple[str, int, bool]
) -> None:
    monkeypatch.setattr(whoami, "get_unit_name", lambda: get_leader_hostname() if leader else "worker")
    with temporary_config_changes(
        config,
        [
            ("mqtt", "local_bridge", str(enabled)),
            ("mqtt", "broker_address", "upstream;other"),
            ("mqtt", "broker_port", "8883"),
            ("mqtt", "use_tls", "true"),
        ],
    ):
        assert get_mqtt_connection() == expected


def test_bridge_requires_existing_database(tmp_path: Path) -> None:
    database = tmp_path / "missing.sqlite"
    fragment = tmp_path / "bridge.conf"
    with temporary_config_changes(
        config,
        [("mqtt", "local_bridge", "true"), ("storage", "database", str(database))],
    ):
        with pytest.raises(FileNotFoundError, match="worker database"):
            prepare_broker(config, "worker", fragment)
        with pytest.raises(sqlite3.OperationalError, match="unable to open database"):
            Sqlite3Worker(str(database), require_existing=True)
    assert not database.exists()
    assert not fragment.exists()


def test_stock_broker_on_role_change(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite"
    sqlite3.connect(database).close()
    fragment = tmp_path / "bridge.conf"
    with temporary_config_changes(
        config,
        [("mqtt", "local_bridge", "true"), ("storage", "database", str(database))],
    ):
        assert prepare_broker(config, "worker", fragment)
        assert "persistence true" in fragment.read_text()
        assert "persistence_location" not in fragment.read_text()
        assert prepare_broker(config, get_leader_hostname(), fragment)
        assert not fragment.exists()
        with temporary_config_changes(config, [("mqtt", "local_bridge", "false")]):
            assert not prepare_broker(config, "worker", fragment)


def _write_config(dot_pioreactor: Path, text: str) -> None:
    dot_pioreactor.mkdir(exist_ok=True)
    (dot_pioreactor / "config.ini").write_text(text)


@pytest.mark.parametrize(
    "config_text",
    [
        None,
        "this line has no section header\n",
        "[cluster.topology]\nleader_hostname=\n",
        "[cluster.topology]\nleader_hostname=leader\n",
    ],
    ids=["missing", "unparseable", "blank-leader", "leader"],
)
def test_leader_broker_starts_unless_another_leader_is_named(tmp_path: Path, config_text: str | None) -> None:
    broker = tmp_path / "mosquitto.conf"
    broker.write_text("per_listener_settings true\nlistener 1883\nprotocol mqtt\n")
    dot_pioreactor = tmp_path / "dot"
    fragment = tmp_path / "bridge.conf"
    fragment.write_text("stale bridge from a previous boot\n")
    if config_text is not None:
        _write_config(dot_pioreactor, config_text)

    assert main(dot_pioreactor, "leader", fragment, broker) == 0
    assert not fragment.exists()


def test_joined_unit_skips_broker_unless_opted_in(tmp_path: Path) -> None:
    broker = tmp_path / "mosquitto.conf"
    broker.write_text("per_listener_settings true\nlistener 1883\nprotocol mqtt\n")
    dot_pioreactor = tmp_path / "dot"
    database = tmp_path / "history.sqlite"
    fragment = tmp_path / "bridge.conf"
    joined = f"[cluster.topology]\nleader_hostname=leader\n[storage]\ndatabase={database}\n"

    _write_config(dot_pioreactor, joined)
    assert main(dot_pioreactor, "worker", fragment, broker) == 1

    _write_config(dot_pioreactor, joined + "[mqtt]\nlocal_bridge=true\n")
    assert main(dot_pioreactor, "worker", fragment, broker) == 255
    assert not database.exists()
    assert not fragment.exists()

    sqlite3.connect(database).close()
    assert main(dot_pioreactor, "worker", fragment, broker) == 0
    assert "connection worker-bridge" in fragment.read_text()

    assert "listener 1883 127.0.0.1" in broker.read_text()
    assert main(dot_pioreactor, "worker", fragment, broker) == 0
    _write_config(dot_pioreactor, "[cluster.topology]\nleader_hostname=worker\n")
    assert main(dot_pioreactor, "worker", fragment, broker) == 0
    assert broker.read_text() == "per_listener_settings true\nlistener 1883\nprotocol mqtt\n"


def test_promotion_preserves_custom_local_listener(tmp_path: Path) -> None:
    broker = tmp_path / "mosquitto.conf"
    broker.write_text("listener 1883 127.0.0.1\n")
    configure_listener(broker, worker=False)
    assert broker.read_text() == "listener 1883 127.0.0.1\n"
