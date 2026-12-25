# -*- coding: utf-8 -*-
import runpy
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from flask.testing import FlaskClient
from msgspec.json import decode
from pioreactor import calibrations
from pioreactor import pump_registry as registry
from pioreactor.actions import pump
from pioreactor.background_jobs.dosing_automation import (
    check_pump_calibrations_and_pwm_channels_are_configured,
)
from pioreactor.calibrations.registry import get_calibration_protocols
from pioreactor.cli.pumps import pumps
from pioreactor.exc import CalibrationError
from pioreactor.web import tasks
from tests.utils import FakeMQTTClient


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks.huey, "immediate", True)
    global_path = tmp_path / "config.ini"
    global_path.write_text(
        "[PWM]\n1=stirring\n2=\n3=\n4=\n5=heating\n[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    )
    monkeypatch.setitem(
        registry.cfg.config["storage"], "persistent_cache", str(tmp_path / "persistent.sqlite")
    )
    monkeypatch.setenv("GLOBAL_CONFIG", str(global_path))
    monkeypatch.setenv("LOCAL_CONFIG", str(tmp_path / "unit_config.ini"))
    monkeypatch.setattr(calibrations, "CALIBRATION_PATH", tmp_path / "calibrations")


def run_update_migration() -> None:
    (script,) = (Path(__file__).resolve().parents[2] / "update_scripts").glob("*/migrate_pumps.py")
    runpy.run_path(str(script))


def test_registration_and_calibration_identity(client: FlaskClient) -> None:
    runner = CliRunner()
    result = runner.invoke(
        pumps, ["add", "--name", "feed", "--port", "2", "--tracking", "inflow", "--role", "media"]
    )
    assert result.exit_code == 0, result.output
    device = registry.installed()[0].id
    assert device not in result.output
    assert decode(result.output)["pumps"][0]["name"] == "feed"
    assert registry.read_pwm()["2"] == ""
    assert device in get_calibration_protocols()
    assert "media_pump" not in get_calibration_protocols()
    session = client.post(
        "/unit_api/calibrations/sessions",
        json={"protocol_name": "duration_based", "target_device": device},
    )
    assert session.status_code == 201, session.data
    assert session.get_json()["session"]["target_device"] == device
    calibration = pump.get_default_calibration()
    calibration.calibration_name = "active"
    calibration.set_as_active_calibration_for_device(device)
    response = client.post(
        "/unit_api/pumps",
        json={
            "action": "edit",
            "pump_id": device,
            "values": {"name": "renamed", "role": "alt_media", "port": "3"},
        },
    )
    assert response.status_code == 200, response.data
    assert registry.read_pwm()["2"] == ""
    assert registry.read_pwm()["3"] == ""
    assert registry.installed()[0].name == "renamed"
    check_pump_calibrations_and_pwm_channels_are_configured(("alt_media_pump",))
    assert calibrations.load_active_calibration(device) == calibration
    assert registry.missing_roles(("media", "alt_media")) == ["media"]
    events = []
    mqtt = FakeMQTTClient(
        on_publish=lambda topic, payload, **kw: (
            events.append(decode(payload)) if topic.endswith("/events/dosing") else None
        )
    )
    assert pump.run_pump(
        "renamed", ml=0.1, mqtt_client=mqtt, cancel_event=Event(), experiment="test_registry"
    ) == pytest.approx(0.1)
    assert events[-1]["event"] == "add_alt_media"
    assert events[-1]["pump_name"] == "renamed"
    registry.update_registry("remove", device)
    assert calibrations.load_active_calibration(device) is None
    assert calibration.exists_on_disk_for_device(device)
    assert registry.read_pwm()["3"] == ""
    assert pump.add_alt_media(ml=1, experiment="test_registry") == 0


def test_upgrade(tmp_path: Path) -> None:
    (tmp_path / "config.ini").write_text(
        "[PWM]\n1=stirring\n2=media\n3=alt_media\n4=waste\n5=heating\n[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    )
    (tmp_path / "unit_config.ini").write_text("[PWM]\n3=\n[other]\nkey=value\n")
    cal = pump.get_default_calibration()
    cal.calibration_name = "legacy"
    cal.set_as_active_calibration_for_device("media_pump")
    cal.save_to_disk_for_device("waste_pump")
    with patch("pioreactor.logging.create_logger") as logger:
        run_update_migration()
        run_update_migration()
        logger.return_value.warning.assert_called_once()
        assert "pump `waste` on PWM port 4" in logger.return_value.warning.call_args.args[0]
    assert [p.role for p in registry.installed()] == ["media", "waste"]
    assert registry.read_pwm()["4"] == "waste"
    assert len(registry.installed()) == 2
    assert "key=value" in (tmp_path / "unit_config.ini").read_text()
    assert calibrations.load_active_calibration(registry.installed()[0].id) == cal


def test_upgrade_keeps_the_port_in_use_when_a_role_is_assigned_twice(tmp_path: Path) -> None:
    (tmp_path / "config.ini").write_text(
        "[PWM]\n1=stirring\n2=media\n3=alt_media\n4=waste\n5=heating\n[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    )
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=waste\n")
    with patch("pioreactor.logging.create_logger") as logger:
        run_update_migration()
    assert {p.role: p.port for p in registry.installed()} == {"alt_media": "3", "waste": "4"}
    messages = [call.args[0] for call in logger.return_value.warning.call_args_list]
    assert any("`waste`" in message and "ignored port 2" in message for message in messages)


@pytest.mark.parametrize("contents", [b"calibration_type: nope\n", b"{unclosed: [", b"\xff\xfe\x00"])
def test_upgrade_warns_about_an_unreadable_calibration(tmp_path: Path, contents: bytes) -> None:
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n")
    cal = pump.get_default_calibration()
    cal.calibration_name = "broken"
    cal.set_as_active_calibration_for_device("media_pump")
    (calibrations.CALIBRATION_PATH / "media_pump" / "broken.yaml").write_bytes(contents)
    with patch("pioreactor.logging.create_logger") as logger:
        run_update_migration()
    assert [p.id for p in registry.installed()] == ["media_pump"]
    assert "without a usable active calibration" in logger.return_value.warning.call_args.args[0]


def test_new_worker_in_an_older_cluster_starts_without_pumps(client: FlaskClient, tmp_path: Path) -> None:
    # The cluster's shared config still assigns pumps, but this worker never ran the migration.
    (tmp_path / "config.ini").write_text(
        "[PWM]\n1=stirring\n2=media\n3=alt_media\n4=waste\n5=heating\n[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    )
    inventory = client.get("/unit_api/pumps").get_json()
    assert inventory["pumps"] == []
    assert inventory["ports"] == ["2", "3", "4"]
    assert not {"media_pump", "alt_media_pump", "waste_pump"} & get_calibration_protocols().keys()
    assert "media" not in registry.cfg.get_config.__wrapped__()["PWM_reverse"]
    assert pump.add_media(ml=1, experiment="new_worker") == 0

    values = {"name": "feed", "port": "2", "tracking": "inflow", "role": "media"}
    response = client.post("/unit_api/pumps", json={"action": "add", "values": values})
    assert response.status_code == 200, response.data
    assert [(p["name"], p["port"]) for p in response.get_json()["pumps"]] == [("feed", "2")]
    assert response.get_json()["ports"] == ["3", "4"]


def test_reject_conflicts_and_placeholders() -> None:
    values = {"name": "feed", "role": "media", "port": "2", "tracking": "inflow"}
    registry.update_registry("add", values=values)
    for invalid in (
        {"name": "FEED"},
        {"role": "media"},
        {"role": "waste"},
        {"port": "2"},
        {"port": "1"},
        {"port": "6"},
        {"model": "syringe"},
    ):
        with pytest.raises(ValueError):
            registry.update_registry(
                "add", values=values | {"name": "other", "port": "3", "role": None} | invalid
            )
    assert len(registry.installed()) == 1


def test_untracked_and_missing_roles() -> None:
    registry.update_registry("add", values=dict(name="loop", port="3", tracking="untracked"))
    logger = Mock()
    events = []
    mqtt = FakeMQTTClient(
        on_publish=lambda topic, payload, **kw: (
            events.append(topic) if topic.endswith("/events/dosing") else None
        )
    )
    assert (
        pump.run_pump(
            "loop",
            logger=logger,
            duration=0.02,
            mqtt_client=mqtt,
            cancel_event=Event(),
            experiment="test_loop",
        )
        > 0
    )
    logger.debug.assert_any_call("Using default calibration for pump `loop`.")
    # A manual dose skips a missing pump. A dose owned by an automation raises.
    assert pump.add_media(ml=1, experiment="test_loop") == 0
    assert pump.run_pump("gone", ml=1, experiment="test_loop") == 0
    owned = dict(ml=1, experiment="test_loop", mqtt_client=mqtt, cancel_event=Event())
    with pytest.raises(CalibrationError, match="assigned to `media_pump`"):
        pump.add_media(**owned)
    with pytest.raises(CalibrationError, match="`gone` is not installed"):
        pump.run_pump("gone", **owned)
    assert not events


def test_incompatible_manual_edit_and_unsupported_request(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow", role="media"))
    assert (
        client.post(
            "/unit_api/pumps",
            json={
                "action": "add",
                "values": {"name": "new", "port": "3", "tracking": "inflow", "model": "peristaltic-v2.0"},
            },
        ).status_code
        == 400
    )
    response = client.post("/unit_api/config/specific", json={"code": "[PWM]\n2=fan\n"})
    assert response.status_code == 400
    assert "belongs to pump" in response.get_json()["error"]
    assert registry.read_pwm()["2"] == ""


def test_missing_hardware_skips_whole_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.background_jobs import dosing_automation
    from pioreactor.actions import pumps as sequence

    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow", role="media"))
    monkeypatch.setattr(
        dosing_automation, "start_dosing_automation", lambda **kw: pytest.fail("unexpected start")
    )
    monkeypatch.setitem(sequence.registered_pumps, "media", lambda **kw: pytest.fail("partial run"))
    runner = CliRunner()
    result = runner.invoke(dosing_automation.click_dosing_automation, ["--automation-name", "chemostat"])
    assert result.exit_code == 0, result.exception
    result = runner.invoke(sequence.click_pumps, ["--media", "1", "--waste", "1"])
    assert result.exit_code == 0, result.exception


def test_empty_registry_supersedes_old_defaults_without_writing_config(tmp_path: Path) -> None:
    local = tmp_path / "unit_config.ini"
    original = "[PWM]\n3=waste\n4=air_bubbler\n"
    local.write_text(original)
    assert registry.installed() == []
    run_update_migration()
    registry.update_registry("remove", "waste_pump")
    run_update_migration()
    assert registry.installed() == []
    assert registry.inventory()["ports"] == ["2", "3"]
    registry.update_registry("add", values=dict(name="Water", port="3", tracking="inflow"))
    assert local.read_text() == original
    assert registry.inventory()["ports"] == ["2"]
    assert not (tmp_path / "storage" / "pumps.json").exists()


def test_automation_choices_follow_installed_roles(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    folder = tmp_path / "ui" / "automations" / "dosing"
    folder.mkdir(parents=True)
    for name in ("chemostat", "fed_batch", "custom"):
        (folder / f"{name}.yaml").write_text(
            f"automation_name: {name}\ndisplay_name: {name}\ndescription: {name}\n"
        )

    def choices() -> set[str]:
        response = client.get("/unit_api/automations/descriptors/dosing")
        assert response.status_code == 200
        return {item["automation_name"] for item in response.get_json()}

    assert choices() == {"custom"}
    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow", role="media"))
    assert choices() == {"custom", "fed_batch"}
    registry.update_registry("add", values=dict(name="drain", port="3", tracking="outflow", role="waste"))
    assert choices() == {"custom", "fed_batch", "chemostat"}


def test_pump_labels_follow_renames_without_rekeying_calibrations(client: FlaskClient) -> None:
    from pioreactor.cli.calibrations import calibration
    from pioreactor.web import unit_api

    registry.update_registry("add", values=dict(name="Water", port="2", tracking="inflow"))
    device = registry.installed()[0].id
    cal = pump.get_default_calibration()
    cal.calibration_name = "water-test"
    cal.set_as_active_calibration_for_device(device)
    runner = CliRunner()
    result = runner.invoke(pumps, ["edit", "Water", "--name", "Wash_water"])
    assert result.exit_code == 0, result.output
    assert device not in result.output
    with patch("pioreactor.cli.calibrations.CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        result = runner.invoke(calibration, ["list", "--device", "pump:Wash_water"])
    assert result.exit_code == 0, result.output
    assert registry.read_pwm()["2"] == ""
    assert "Wash_water" in result.output and "water-test" in result.output
    assert device not in result.output
    protocols = client.get("/unit_api/calibration_protocols").get_json()
    protocol = next(p for p in protocols if p["target_device"] == device)
    assert protocol["device_label"] == "Wash_water"
    assert "Wash_water" in protocol["description"]
    assert "Wash_water" in str(protocol["requirements"])
    with patch.object(unit_api, "CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        details = client.get(f"/unit_api/calibrations/{device}/water-test").get_json()
        assert details["device_label"] == "Wash_water"
        assert details["is_active"]
    assert runner.invoke(pumps, ["remove", "Wash_water"]).exit_code == 0
    assert registry.device_label(device) == "Removed pump"


def test_runtime_and_merged_pwm_follow_registry(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n4=fan\n")
    run_update_migration()
    registry.update_registry("edit", "media_pump", {"port": "3", "role": "alt_media"})
    runtime = registry.cfg.get_config.__wrapped__()
    assert runtime.has_option("PWM_reverse", "alt_media")
    assert runtime.get("PWM_reverse", "alt_media") == "3"
    assert runtime["PWM"]["2"] == ""
    assert runtime["PWM"]["4"] == "fan"
    assert "media" not in runtime["PWM_reverse"]
    merged = client.get("/unit_api/config/merged").get_json()
    assert merged["PWM"] == dict(runtime["PWM"])
    assert merged["PWM_reverse"] == dict(runtime["PWM_reverse"])
    registry.update_registry("remove", "media_pump")
    assert "media" not in registry.cfg.get_config.__wrapped__()["PWM_reverse"]
    assert registry.read_pwm()["2"] == "media"


def test_calibration_stays_with_its_pump_after_role_reassignment(tmp_path: Path) -> None:
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n")
    cal = pump.get_default_calibration()
    cal.calibration_name = "original"
    cal.set_as_active_calibration_for_device("media_pump")
    run_update_migration()
    registry.update_registry("edit", "media_pump", {"role": "alt_media"})
    registry.update_registry("add", values=dict(name="fresh", port="3", tracking="inflow", role="media"))
    with pytest.raises(CalibrationError, match="`fresh` must be calibrated"):
        check_pump_calibrations_and_pwm_channels_are_configured(("media_pump",))
    check_pump_calibrations_and_pwm_channels_are_configured(("alt_media_pump",))
    assert calibrations.load_active_calibration("media_pump") == cal
