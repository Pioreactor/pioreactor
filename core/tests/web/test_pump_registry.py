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
from pioreactor.utils import managed_lifecycle
from pioreactor.web import tasks
from tests.utils import FakeMQTTClient


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks.huey, "immediate", True)
    # API tests move DOT_PIOREACTOR to a temp directory with no hardware YAML.
    hardware_root = registry.hardware.get_dot_pioreactor_path()
    monkeypatch.setattr(registry.hardware, "get_dot_pioreactor_path", lambda: hardware_root)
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


@pytest.mark.parametrize("model", ["peristaltic-v1.0", "generic-pwm"])
def test_registration_and_calibration_identity(client: FlaskClient, model: str) -> None:
    runner = CliRunner()
    args = ["add", "feed", "--port", "2", "--tracking", "inflow", "--role", "media"]
    if model == "generic-pwm":
        args.extend(["--model", model])
    result = runner.invoke(pumps, args)
    assert result.exit_code == 0, result.output
    device = registry.installed()[0].id
    assert device not in result.output
    assert decode(result.output)["pumps"][0]["name"] == "feed"
    assert client.get("/unit_api/pumps").get_json()["pumps"][0]["has_active_calibration"] is False
    assert registry.read_pwm()["2"] == ""
    assert device in get_calibration_protocols()
    if model == "generic-pwm":
        with pytest.raises(CalibrationError, match="Calibrate it in Inventory"):
            pump.run_pump(
                "feed",
                duration=0.1,
                mqtt_client=FakeMQTTClient(),
                cancel_event=Event(),
                experiment="test_registry",
            )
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
    assert response.get_json()["pumps"][0]["has_active_calibration"] is True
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
    assert events[-1]["pump_model"] == model
    calibration.remove_as_active_calibration_for_device(device)
    assert client.get("/unit_api/pumps").get_json()["pumps"][0]["has_active_calibration"] is False
    calibration.set_as_active_calibration_for_device(device)
    registry.update_registry("remove", device)
    assert calibrations.load_active_calibration(device) is None
    assert calibration.exists_on_disk_for_device(device)
    assert registry.read_pwm()["3"] == ""
    assert pump.add_alt_media(ml=1, experiment="test_registry") == 0


def activate_legacy_pumps(*roles: str) -> None:
    for role in roles:
        cal = pump.get_default_calibration()
        cal.calibration_name = "legacy"
        cal.set_as_active_calibration_for_device(f"{role}_pump")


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
    assert [p.role for p in registry.installed()] == ["media"]
    assert registry.read_pwm() == {"1": "stirring", "2": "", "3": "", "4": "", "5": "heating"}
    assert cal.exists_on_disk_for_device("waste_pump")
    assert "key=value" in (tmp_path / "unit_config.ini").read_text()
    assert calibrations.load_active_calibration(registry.installed()[0].id) == cal


def test_cleanup_retries_after_commit_without_reimporting(tmp_path: Path) -> None:
    shared = tmp_path / "config.ini"
    local = tmp_path / "unit_config.ini"
    topology = "[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    shared.write_text(topology + "[PWM]\n# keep this\n1=stirring\n2=media\n3=fan\n4=waste\n5=heating\n")
    local.write_text("[PWM]\n3=alt_media\n4=\n[other]\n2=media\n")
    activate_legacy_pumps("media", "alt_media")
    write = registry.cfg.write_config_text

    def interrupt(path: Path, text: str) -> None:
        if path == local:
            raise OSError("interrupted")
        write(path, text)

    with patch.object(registry.cfg, "write_config_text", interrupt), pytest.raises(
        OSError, match="interrupted"
    ):
        run_update_migration()
    pumps = registry.installed()
    assert [(p.port, p.role) for p in pumps] == [("2", "media"), ("3", "alt_media")]
    assert shared.read_text() == topology + "[PWM]\n# keep this\n1=stirring\n2=\n3=fan\n4=\n5=heating\n"
    run_update_migration()
    assert registry.installed() == pumps
    assert local.read_text() == "[PWM]\n3=\n4=\n[other]\n2=media\n"
    assert registry.read_pwm()["3"] == ""
    with patch.object(registry.cfg, "write_config_text") as writer:
        run_update_migration()
        writer.assert_not_called()


def test_missing_hardware_leaves_legacy_config_for_retry(tmp_path: Path) -> None:
    local = tmp_path / "unit_config.ini"
    activate_legacy_pumps("media")
    local.write_text("[PWM]\n3=media\n")
    with patch.object(
        registry.hardware, "get_heater_pwm_channel", side_effect=KeyError("heater_pwm_channel")
    ):
        run_update_migration()
    assert local.read_text() == "[PWM]\n3=media\n"
    run_update_migration()
    assert [p.role for p in registry.installed()] == ["media"]
    assert local.read_text() == "[PWM]\n3=\n"


def test_heater_is_reserved_even_when_unassigned_or_misconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry.hardware, "get_heater_pwm_channel", lambda: "3")
    local = tmp_path / "unit_config.ini"
    local.write_text("[PWM]\n3=\n5=\n")
    assert registry.inventory()["ports"] == ["2", "4", "5"]
    with pytest.raises(ValueError, match="unavailable"):
        registry.update_registry("add", values=dict(name="feed", port="3", tracking="inflow"))
    activate_legacy_pumps("media", "waste")
    local.write_text("[PWM]\n3=media\n4=waste\n")
    with patch("pioreactor.logging.create_logger") as logger:
        run_update_migration()
    assert [p.role for p in registry.installed()] == ["waste"]
    assert any(
        "unavailable PWM port 3" in call.args[0] for call in logger.return_value.warning.call_args_list
    )
    with pytest.raises(ValueError, match="unavailable"):
        registry.update_registry("edit", "waste_pump", {"port": "3"})
    monkeypatch.setattr(registry.hardware, "get_heater_pwm_channel", lambda: "4")
    with pytest.raises(pump.exc.PWMError, match="reserved for the heater"):
        pump.remove_waste(duration=1, experiment="blocked_heater")


def test_upgrade_keeps_the_port_in_use_when_a_role_is_assigned_twice(tmp_path: Path) -> None:
    (tmp_path / "config.ini").write_text(
        "[PWM]\n1=stirring\n2=media\n3=alt_media\n4=waste\n5=heating\n[cluster.topology]\nleader_hostname=leader\nleader_address=localhost\n"
    )
    activate_legacy_pumps("alt_media", "waste")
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
    assert registry.installed() == []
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
        {"name": "feed"},
        {"name": "Wash"},
        {"name": "a" * 65},
        {"name": ""},
        {"name": "wash water"},
        {"name": "wash-water"},
        {"name": "wash.water"},
        {"name": "_wash"},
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


def test_missing_pump_skips_the_whole_manual_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.actions import pumps as sequence

    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow", role="media"))
    monkeypatch.setitem(sequence.registered_pumps, "media", lambda **kw: pytest.fail("partial run"))
    result = CliRunner().invoke(sequence.click_pumps, ["--media", "1", "--waste", "1"])
    assert result.exit_code == 0, result.exception


def test_empty_registry_supersedes_old_defaults_after_cleanup(tmp_path: Path) -> None:
    local = tmp_path / "unit_config.ini"
    original = "[PWM]\n3=waste\n4=fan\n"
    activate_legacy_pumps("waste")
    local.write_text(original)
    assert registry.installed() == []
    run_update_migration()
    registry.update_registry("remove", "waste_pump")
    run_update_migration()
    assert registry.installed() == []
    assert registry.inventory()["ports"] == ["2", "3"]
    registry.update_registry("add", values=dict(name="water", port="3", tracking="inflow"))
    assert local.read_text() == original.replace("3=waste", "3=")
    assert registry.inventory()["ports"] == ["2"]
    assert not (tmp_path / "storage" / "pumps.json").exists()


def test_automations_are_offered_without_pumps_but_refuse_to_start(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pioreactor.background_jobs.dosing_automation import click_dosing_automation

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    folder = tmp_path / "ui" / "automations" / "dosing"
    folder.mkdir(parents=True)
    for name in ("chemostat", "fed_batch", "custom"):
        (folder / f"{name}.yaml").write_text(
            f"automation_name: {name}\ndisplay_name: {name}\ndescription: {name}\n"
        )

    response = client.get("/unit_api/automations/descriptors/dosing")
    assert {item["automation_name"] for item in response.get_json()} == {"chemostat", "fed_batch", "custom"}

    result = CliRunner().invoke(
        click_dosing_automation, ["--automation-name", "chemostat", "--exchange-volume-ml", "1"]
    )
    assert isinstance(result.exception, CalibrationError)
    assert str(result.exception) == "No installed pump assigned to `media_pump`. Add one in Inventory."


def test_pump_labels_follow_renames_without_rekeying_calibrations(client: FlaskClient) -> None:
    from pioreactor.cli.calibrations import calibration
    from pioreactor.web import unit_api

    registry.update_registry("add", values=dict(name="water", port="2", tracking="inflow"))
    device = registry.installed()[0].id
    cal = pump.get_default_calibration()
    cal.calibration_name = "water-test"
    cal.set_as_active_calibration_for_device(device)
    runner = CliRunner()
    result = runner.invoke(pumps, ["edit", "water", "--name", "wash_water"])
    assert result.exit_code == 0, result.output
    assert device not in result.output
    with patch("pioreactor.cli.calibrations.CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        result = runner.invoke(calibration, ["list", "--device", "pump:wash_water"])
    assert result.exit_code == 0, result.output
    assert registry.read_pwm()["2"] == ""
    assert "pump:wash_water" in result.output and "water-test" in result.output
    assert device not in result.output
    protocols = client.get("/unit_api/calibration_protocols").get_json()
    protocol = next(p for p in protocols if p["target_device"] == device)
    assert protocol["device_label"] == "wash_water (pump)"
    assert protocol["title"] == "Calibrate wash_water (pump)"
    assert registry.cfg.get_config.__wrapped__()["PWM"]["2"] == "pump:wash_water"
    result = runner.invoke(calibration, ["protocols"])
    assert result.exit_code == 0, result.output
    assert "pump:wash_water: duration_based" in result.output
    assert device not in result.output
    result = runner.invoke(calibration, ["list", "--device", "pump:water"])
    assert result.exit_code != 0 and "Unknown pump device" in result.output
    assert "wash_water (pump)" in protocol["description"]
    assert "wash_water (pump)" in str(protocol["requirements"])
    with patch.object(unit_api, "CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        details = client.get(f"/unit_api/calibrations/{device}/water-test").get_json()
        assert details["device_label"] == "wash_water (pump)"
        assert details["is_active"]
    assert runner.invoke(pumps, ["remove", "wash_water"]).exit_code == 0
    assert registry.device_label(device) == "wash_water (removed pump)"
    with patch.object(unit_api, "CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        details = client.get(f"/unit_api/calibrations/{device}/water-test").get_json()
        assert details["device_label"] == "wash_water (removed pump)"
        assert details["device_removed"] and not details["is_active"]
        assert client.get("/unit_api/calibrations").get_json()[device][0]["device_removed"]


def test_runtime_and_merged_pwm_follow_registry(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    activate_legacy_pumps("media")
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n4=fan\n")
    run_update_migration()
    registry.update_registry("edit", "media_pump", {"name": "feed", "port": "3", "role": "alt_media"})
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
    assert registry.read_pwm()["2"] == ""


@pytest.mark.parametrize("name", registry.ROLES)
def test_reserved_names_require_matching_role(name: str) -> None:
    values = dict(name=name, port="2", tracking="outflow" if name == "waste" else "inflow")
    with pytest.raises(ValueError, match="requires"):
        registry.update_registry("add", values=values)
    registry.update_registry("add", values=values | {"role": name})
    (pump,) = registry.dosing_pumps()
    with pytest.raises(ValueError, match="requires"):
        registry.update_registry("edit", pump.id, {"role": "alt_media" if name == "media" else "media"})
    assert registry.dosing_pumps() == [pump]


def test_pump_suffix_is_part_of_the_name(client: FlaskClient) -> None:
    from pioreactor.cli.calibrations import calibration

    for port, name in (("2", "waste"), ("3", "waste_pump")):
        registry.update_registry(
            "add",
            values=dict(name=name, port=port, tracking="outflow", role="waste" if name == "waste" else None),
        )
    protocols = client.get("/unit_api/calibration_protocols").get_json()
    labels = {p["target_device"]: p.get("device_label") for p in protocols}
    result = CliRunner().invoke(calibration, ["protocols"])
    assert result.exit_code == 0, result.output
    for installation in registry.dosing_pumps():
        assert labels[installation.id] == f"{installation.name} (pump)"
        assert f"pump:{installation.name}: duration_based" in result.output


def test_cli_resolves_current_name_after_renaming_a_migrated_pump(tmp_path: Path) -> None:
    from pioreactor.cli.calibrations import calibration

    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n")
    cal = pump.get_default_calibration()
    cal.calibration_name = "original"
    cal.set_as_active_calibration_for_device("media_pump")
    run_update_migration()
    registry.update_registry("edit", "media_pump", {"name": "feed", "role": None})
    registry.update_registry("add", values=dict(name="media", port="3", tracking="inflow", role="media"))
    runner = CliRunner()
    with patch("pioreactor.cli.calibrations.CALIBRATION_PATH", calibrations.CALIBRATION_PATH):
        feed = runner.invoke(calibration, ["list", "--device", "pump:feed"])
        media = runner.invoke(calibration, ["list", "--device", "pump:media"])
    assert feed.exit_code == 0 and "original" in feed.output
    assert media.exit_code == 0 and "original" not in media.output
    registry.update_registry("remove", "media_pump")
    assert registry.calibration_device_info("media_pump") == ("feed (removed pump)", True)


def test_calibration_stays_with_its_pump_after_role_reassignment(tmp_path: Path) -> None:
    (tmp_path / "unit_config.ini").write_text("[PWM]\n2=media\n")
    cal = pump.get_default_calibration()
    cal.calibration_name = "original"
    cal.set_as_active_calibration_for_device("media_pump")
    run_update_migration()
    registry.update_registry("edit", "media_pump", {"name": "feed", "role": "alt_media"})
    registry.update_registry("add", values=dict(name="fresh", port="3", tracking="inflow", role="media"))
    with pytest.raises(CalibrationError, match="`fresh` must be calibrated"):
        check_pump_calibrations_and_pwm_channels_are_configured(("media_pump",))
    check_pump_calibrations_and_pwm_channels_are_configured(("alt_media_pump",))
    assert calibrations.load_active_calibration("media_pump") == cal


def test_aeration_pump_is_port_only(client: FlaskClient) -> None:
    result = CliRunner().invoke(pumps, ["add", "--model", "aeration-pump-v1.0", "--port", "3"])
    assert result.exit_code == 0, result.output
    (air_pump,) = registry.installed()
    assert isinstance(air_pump, registry.AerationPump)
    assert decode(result.output)["pumps"] == [
        {"model": "aeration-pump-v1.0", "name": "Aeration", "port": "3"}
    ]
    assert registry.dosing_pumps() == []
    assert air_pump.id not in get_calibration_protocols()
    assert registry.cfg.get_config.__wrapped__().get("PWM_reverse", "air_bubbler") == "3"
    for values in (
        {"model": "aeration-pump-v1.0", "port": "4"},
        {"name": "water", "tracking": "inflow", "port": "3"},
    ):
        with pytest.raises(ValueError):
            registry.update_registry("add", values=values)
    for values in ({"tracking": "inflow"}, {"role": "media"}, {"name": "gas"}, {"model": "peristaltic-v1.0"}):
        with pytest.raises(ValueError):
            registry.update_registry("edit", air_pump.id, values)
    response = client.post(
        "/unit_api/pumps", json={"action": "edit", "pump_id": air_pump.id, "values": {"port": "4"}}
    )
    assert response.status_code == 200, response.data
    assert response.get_json()["ports"] == ["2", "3"]
    assert registry.cfg.get_config.__wrapped__().get("PWM_reverse", "air_bubbler") == "4"
    with patch.object(registry, "is_pio_job_running", return_value=[False, True]) as running, pytest.raises(
        ValueError, match="Stop aeration"
    ):
        registry.update_registry("remove", air_pump.id)
    running.assert_called_once_with(["air_bubbler", "air_bubbler_continuous"])
    registry.update_registry("remove", air_pump.id)
    assert "air_bubbler" not in registry.cfg.get_config.__wrapped__()["PWM_reverse"]


def test_upgrade_skips_uncalibrated_defaults_and_keeps_empty_registry(tmp_path: Path) -> None:
    local = tmp_path / "unit_config.ini"
    defaults = "[PWM]\n2=media\n3=alt_media\n4=waste\n"
    local.write_text(defaults)
    run_update_migration()
    assert registry.installed() == []
    assert registry.inventory()["ports"] == ["2", "3", "4"]

    activate_legacy_pumps("media")
    local.write_text(defaults)
    run_update_migration()
    assert registry.installed() == []
    assert local.read_text() == "[PWM]\n2=\n3=\n4=\n"


def test_migrate_air_bubbler(tmp_path: Path) -> None:
    activate_legacy_pumps("media")
    shared = tmp_path / "config.ini"
    shared.write_text(shared.read_text().replace("2=\n3=", "2=media\n3=air_bubbler"))
    local = tmp_path / "unit_config.ini"
    local.write_text("[PWM]\n3=fan\n4=air_bubbler\n")
    run_update_migration()
    liquid, air_pump = registry.installed()
    assert liquid.name == "media"
    assert isinstance(air_pump, registry.AerationPump) and air_pump.port == "4"
    assert air_pump.model == "aeration-pump-v1.0"
    assert "air_bubbler" not in shared.read_text() + local.read_text()
    assert registry.read_pwm()["3"] == "fan"
    # A stale config on retry must not reinstall an aeration pump removed in Inventory.
    registry.update_registry("remove", air_pump.id)
    local.write_text("[PWM]\n3=fan\n4=air_bubbler\n")
    run_update_migration()
    assert registry.installed() == [liquid]
    assert registry.read_pwm()["4"] == ""


def test_named_pump_blocks_calibration_until_stopped(client: FlaskClient) -> None:
    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow"))
    registry.update_registry("add", values=dict(name="water", port="3", tracking="inflow"))
    feed, water = registry.dosing_pumps()
    url = "/unit_api/calibrations/sessions"
    with managed_lifecycle("unit1", "test_registry", feed.selector):
        for target in (feed, water):
            response = client.post(url, json={"protocol_name": "duration_based", "target_device": target.id})
            assert response.status_code == 400, response.data
            assert feed.selector in response.get_json()["error"]

    response = client.post(url, json={"protocol_name": "duration_based", "target_device": feed.id})
    assert response.status_code == 201, response.data


def test_pump_cli_rejects_stale_names() -> None:
    runner = CliRunner()
    registry.update_registry("add", values=dict(name="feed", port="2", tracking="inflow"))
    registry.update_registry("edit", registry.installed()[0].id, {"name": "water"})
    for name in ("feed", "unknown"):
        result = runner.invoke(pump.click_run_pump, [name, "--ml", "1"])
        assert result.exit_code == 1
        assert f"Pump `{name}` is not installed" in result.output


def test_pump_cli_positional_names() -> None:
    from pioreactor.cli.run import run

    runner = CliRunner()
    assert (
        runner.invoke(pumps, ["add", "--name", "water", "--port", "2", "--tracking", "inflow"]).exit_code == 2
    )
    assert runner.invoke(pumps, ["add", "water", "--port", "2", "--tracking", "inflow"]).exit_code == 0
    assert runner.invoke(pumps, ["edit", "water", "--name", "feed"]).exit_code == 0
    with patch.object(pump, "run_pump") as execute:
        result = runner.invoke(run, ["pump", "feed", "--ml", "5"])
        assert result.exit_code == 0, result.output
        execute.assert_called_once_with(
            "feed", raise_on_missing=True, duration=None, ml=5.0, continuously=False, source_of_event="CLI"
        )
    assert runner.invoke(pumps, ["remove", "feed"]).exit_code == 0
    assert registry.installed() == []


def test_named_inflow_checks_positional_name_before_dispatch(client: FlaskClient) -> None:
    registry.update_registry("add", values=dict(name="water", port="2", tracking="inflow"))
    with patch("pioreactor.web.unit_api.is_rate_limited", return_value=False), patch(
        "pioreactor.web.unit_api.get_bioreactor_value", return_value=0.0
    ), patch.object(tasks, "pio_run") as dispatch:
        response = client.post(
            "/unit_api/jobs/run/job_name/pump",
            json={"args": ["water"], "options": {"ml": 1000}, "env": {"EXPERIMENT": "test"}},
        )
        assert response.status_code == 400, response.data
        assert "safety threshold" in response.get_json()["error"]
        dispatch.assert_not_called()


def test_editing_onto_a_used_port_swaps_pumps_and_keeps_calibrations() -> None:
    for name, port in (("media", "2"), ("alt_media", "3")):
        registry.update_registry(
            "add", values={"name": name, "role": name, "tracking": "inflow", "port": port}
        )
    registry.update_registry("add", values={"model": registry.AERATION_MODEL, "port": "4"})
    ids = {p.name: p.id for p in registry.installed()}
    calibration = pump.get_default_calibration()
    calibration.calibration_name = "active"
    for name in ("media", "alt_media"):
        calibration.set_as_active_calibration_for_device(ids[name])

    result = CliRunner().invoke(pumps, ["edit", "media", "--port", "3"])
    assert result.exit_code == 0, result.output
    assert {p.name: p.port for p in registry.installed()} == {"media": "3", "alt_media": "2", "Aeration": "4"}
    assert {p.name: p.id for p in registry.installed()} == ids
    for name in ("media", "alt_media"):
        assert calibrations.load_active_calibration(ids[name]) == calibration

    # Adding a pump must never displace an installed one.
    with pytest.raises(ValueError, match="unavailable"):
        registry.update_registry("add", values={"name": "feed", "tracking": "inflow", "port": "2"})


@pytest.mark.parametrize("mover", ["media", "Aeration"])
@pytest.mark.parametrize("busy_job", ["pump", "air_bubbler"])
def test_swap_is_refused_while_either_pump_may_be_running(
    mover: str, busy_job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.update_registry(
        "add", values={"name": "media", "role": "media", "tracking": "inflow", "port": "2"}
    )
    registry.update_registry("add", values={"model": registry.AERATION_MODEL, "port": "4"})
    before = registry.installed()
    moving = next(p for p in before if p.name == mover)
    monkeypatch.setattr(registry, "is_pio_job_running", lambda jobs: [job == busy_job for job in jobs])
    with pytest.raises(ValueError, match="^Stop "):
        registry.update_registry("edit", moving.id, {"port": "4" if moving.port == "2" else "2"})
    assert registry.installed() == before
