# -*- coding: utf-8 -*-
"""
Additional unit tests for unit_api endpoints.
"""
import zipfile
from collections import namedtuple
from datetime import datetime
from datetime import timezone
from datetime import UTC
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask.testing import FlaskClient
from huey import SqliteHuey
from huey.exceptions import TaskException
from msgspec.yaml import encode as yaml_encode
from pioreactor.bioreactor import set_bioreactor_value
from pioreactor.camera import camera_focus_preview_path
from pioreactor.camera import store_camera_still
from pioreactor.config import ConfigParserMod
from pioreactor.structs import OD600Calibration
from pioreactor.structs import ODFusionEstimator
from pioreactor.structs import PolyFitCoefficients
from pioreactor.structs import SimplePeristalticPumpCalibration
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.sqlite_cache import cache as SqliteCache
from pioreactor.web import unit_api
from pioreactor.web.app import HOSTNAME
from tests.utils import FakeMQTTClient


class FakeTaskResult:
    def __init__(self, value: bool) -> None:
        self.value = value

    def get(self, blocking: bool = True, timeout: float | None = None) -> bool:
        return self.value


def _build_valid_calibration_yaml(calibration_name: str) -> str:
    calibration = SimplePeristalticPumpCalibration(
        calibration_name=calibration_name,
        calibrated_on_pioreactor_unit="unit1",
        created_at=datetime.now(timezone.utc),
        curve_data_=PolyFitCoefficients(coefficients=[0.0, 1.0]),
        recorded_data={"x": [0.0, 1.0], "y": [0.0, 1.0]},
        hz=250.0,
        dc=60.0,
        voltage=3.3,
    )
    return yaml_encode(calibration).decode()


@pytest.mark.parametrize("kind", ["calibrations", "estimators"])
@pytest.mark.parametrize("initial_active", ["a", None])
def test_artifact_listing_reads_active_selection_once_per_device(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    initial_active: str | None,
) -> None:
    monkeypatch.setattr(
        unit_api, "CALIBRATION_PATH" if kind == "calibrations" else "ESTIMATOR_PATH", tmp_path
    )
    for device in ("device1", "device2"):
        directory = tmp_path / device
        directory.mkdir()
        (directory / "0_broken.yaml").write_text("[invalid", encoding="utf-8")
        for name in ("a", "b"):
            if kind == "calibrations":
                content = _build_valid_calibration_yaml(name)
            else:
                content = yaml_encode(
                    ODFusionEstimator(
                        estimator_name=name,
                        calibrated_on_pioreactor_unit="unit1",
                        created_at=datetime.now(UTC),
                        ir_led_intensity=80.0,
                        angles=[],
                        mu_splines={},
                        sigma_splines_log={},
                        min_logc=-2.0,
                        max_logc=2.0,
                        sigma_floor=0.01,
                        recorded_data={},
                    )
                ).decode()
            (directory / f"{name}.yaml").write_text(content, encoding="utf-8")

    table = f"active_{kind}"
    with local_persistent_storage(table) as storage:
        for device in ("device1", "device2"):
            if initial_active is not None:
                storage[device] = initial_active

    reads: list[object] = []
    original_get = SqliteCache.get

    def get_and_switch(self: SqliteCache, key: object, default: object = None) -> object:
        value = original_get(self, key, default)
        if self.table_name == f"cache_{table}":
            reads.append(key)
            # A separate connection activates b after this request's first read.
            with local_persistent_storage(table) as writer:
                writer[key] = "b"
        return value

    monkeypatch.setattr(SqliteCache, "get", get_and_switch)
    name_key = "calibration_name" if kind == "calibrations" else "estimator_name"
    for expected_active in (initial_active, "b"):
        reads.clear()
        response = client.get(f"/unit_api/{kind}")
        assert response.status_code == 200
        assert reads == ["device1", "device2"]
        payload = response.get_json()
        for device in ("device1", "device2"):
            assert {row[name_key]: row["is_active"] for row in payload[device]} == {
                "a": expected_active == "a",
                "b": expected_active == "b",
            }


def test_task_results_pending(client) -> None:
    """GET on non-existent task should return pending status."""
    resp = client.get("/unit_api/task_results/does_not_exist")
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["status"] == "pending"


def test_system_ipv4_returns_local_ip(client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pioreactor.web.unit_api.get_ip", lambda: "192.168.1.5")

    resp = client.get("/unit_api/system/ipv4")

    assert resp.status_code == 200
    assert resp.get_json() == {"ipv4_address": "192.168.1.5"}


def test_leave_cluster_rejects_different_hostname(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    leave = Mock()
    monkeypatch.setattr(unit_api.tasks, "leave_cluster_and_reboot", leave)

    response = client.post("/unit_api/cluster/leave", headers={"X-Pioreactor-Target": "nightlytest"})

    assert response.status_code == 409
    leave.assert_not_called()


@pytest.mark.parametrize("target", ["another-worker", ""])
@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/unit_api/jobs/stop/all"),
        ("PATCH", "/unit_api/jobs/stop/all"),
        ("POST", "/unit_api/jobs/run/job_name/stirring"),
        ("POST", "/unit_api/system/reboot"),
        ("POST", "/unit_api/system/shutdown"),
        ("POST", "/unit_api/cluster/leave"),
        ("POST", "/unit_api/system/remove_file"),
        ("PUT", "/unit_api/config/specific"),
        ("DELETE", "/unit_api/calibrations/stirring/example"),
        ("POST", "/unit_api/calibrations/sessions"),
    ],
)
def test_mutation_rejects_wrong_target_before_queuing_work(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, target: str, method: str, path: str
) -> None:
    adapter = client.application.url_map.bind("localhost")
    endpoint, _ = adapter.match(path, method=method)
    handler = Mock(return_value={"unexpected": "mutation reached handler"})
    monkeypatch.setitem(client.application.view_functions, endpoint, handler)

    response = client.open(path, method=method, headers={"X-Pioreactor-Target": target})

    assert response.status_code == 409
    assert HOSTNAME in response.get_json()["cause"]
    handler.assert_not_called()


@pytest.mark.parametrize("target", [None, HOSTNAME])
def test_mutation_accepts_matching_or_absent_target(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, target: str | None
) -> None:
    stop_jobs = Mock(return_value=SimpleNamespace(id="stop-task"))
    monkeypatch.setattr(unit_api.tasks, "kill_jobs_task", stop_jobs)
    headers = {} if target is None else {"X-Pioreactor-Target": target}

    response = client.post("/unit_api/jobs/stop/all", headers=headers)

    assert response.status_code == 202
    stop_jobs.assert_called_once_with(all_jobs=True)


def test_stop_job_preserves_uuid(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    stop = Mock(return_value=SimpleNamespace(id="stop-task"))
    monkeypatch.setattr(unit_api.tasks, "kill_jobs_task", stop)
    job_id = "e12d9312-515f-461b-8fc5-22e336b05cf8"
    response = client.post("/unit_api/jobs/stop", json={"job_id": job_id})
    assert response.status_code == 202
    stop.assert_called_once_with(job_name=None, experiment=None, job_source=None, job_id=job_id)


def test_read_requests_are_not_subject_to_mutation_target_check(client: FlaskClient) -> None:
    response = client.get("/unit_api/task_results/unknown", headers={"X-Pioreactor-Target": "other"})

    assert response.status_code == 202


@pytest.mark.parametrize("target", [None, HOSTNAME])
@pytest.mark.parametrize(
    "body, running, status, queued_with",
    [
        (None, False, 202, False),
        ({"stop_activities": True}, True, 202, True),
        (None, True, 409, None),
    ],
)
def test_leave_cluster_queues_leave_unless_activities_are_running(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    target: str | None,
    body: dict | None,
    running: bool,
    status: int,
    queued_with: bool | None,
) -> None:
    leave = Mock(return_value=SimpleNamespace(id="leave-task"))
    monkeypatch.setattr(unit_api.tasks, "leave_cluster_and_reboot", leave)
    monkeypatch.setattr("pioreactor.cluster_membership.activities_are_running", lambda: running)
    monkeypatch.setattr("pioreactor.cluster_membership._read_shared_config", ConfigParserMod)

    headers = {} if target is None else {"X-Pioreactor-Target": target}
    response = client.post("/unit_api/cluster/leave", headers=headers, json=body)

    assert response.status_code == status
    if queued_with is None:
        leave.assert_not_called()
    else:
        leave.assert_called_once_with(queued_with)


def test_leave_cluster_refuses_on_the_leader(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    leave = Mock()
    monkeypatch.setattr(unit_api.tasks, "leave_cluster_and_reboot", leave)
    shared_config = ConfigParserMod()
    shared_config.read_dict({"cluster.topology": {"leader_hostname": HOSTNAME}})
    monkeypatch.setattr("pioreactor.cluster_membership._read_shared_config", lambda: shared_config)

    response = client.post("/unit_api/cluster/leave", json={"stop_activities": True})

    assert response.status_code == 409
    assert "leader" in response.get_json()["error"]
    leave.assert_not_called()


def test_leave_cluster_ignores_a_leader_that_is_not_its_own(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    leave = Mock()
    monkeypatch.setattr(unit_api.tasks, "leave_cluster_and_reboot", leave)
    monkeypatch.setattr("pioreactor.cluster_membership.activities_are_running", lambda: False)
    shared_config = ConfigParserMod()
    shared_config.read_dict({"cluster.topology": {"leader_hostname": "its_leader"}})
    monkeypatch.setattr("pioreactor.cluster_membership._read_shared_config", lambda: shared_config)

    response = client.post(
        "/unit_api/cluster/leave", json={"stop_activities": True, "leader": "another_leader"}
    )

    assert response.status_code == 409
    assert "another_leader" in response.get_json()["error"]
    leave.assert_not_called()


def test_leave_cluster_respects_file_system_lock(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "DISALLOW_UI_FILE_SYSTEM").touch()
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    leave = Mock()
    monkeypatch.setattr(unit_api.tasks, "leave_cluster_and_reboot", leave)

    response = client.post("/unit_api/cluster/leave", headers={"X-Pioreactor-Target": HOSTNAME})

    assert response.status_code == 403
    leave.assert_not_called()


def test_unscoped_camera_status_route_is_not_available(client) -> None:
    assert client.get("/unit_api/camera/status").status_code == 404


def test_update_camera_settings_persists_auto_capture_preference(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod.huey, "immediate", True)

    response = client.patch("/unit_api/camera/settings", json={"auto_capture_enabled": False})

    assert response.status_code == 200
    assert response.get_json() == {"unit": HOSTNAME, "auto_capture_enabled": False}

    status_response = client.get("/unit_api/camera/experiments/experiment-a/status")

    assert status_response.status_code == 200
    assert status_response.get_json()["auto_capture_enabled"] is False


def test_experiment_camera_status_filters_latest_still_by_experiment(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod.huey, "immediate", True)
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")

    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="old-experiment",
        captured_at=datetime(2026, 6, 10, 12, 10, tzinfo=UTC),
        image_id="old-image",
    )

    empty_response = client.get("/unit_api/camera/experiments/new-experiment/status")

    assert empty_response.status_code == 200
    assert empty_response.get_json()["latest_still"] is None

    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="new-experiment",
        captured_at=datetime(2026, 6, 10, 12, 5, tzinfo=UTC),
        image_id="new-image",
    )

    scoped_response = client.get("/unit_api/camera/experiments/new-experiment/status")
    assert scoped_response.status_code == 200
    assert scoped_response.get_json()["latest_still"]["image_id"] == "new-image"


def test_unscoped_latest_camera_still_route_is_not_available(client) -> None:
    assert client.get("/unit_api/camera/latest.jpg").status_code == 404


def test_list_camera_stills_for_experiment_returns_matching_stills(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        captured_at=datetime(2026, 6, 10, 12, 0, tzinfo=UTC),
        image_id="image-a",
    )
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-b",
        captured_at=datetime(2026, 6, 10, 12, 1, tzinfo=UTC),
        image_id="image-b",
    )

    response = client.get("/unit_api/camera/experiments/experiment-a/stills")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["unit"] == HOSTNAME
    assert payload["experiment"] == "experiment-a"
    assert [still["image_id"] for still in payload["stills"]] == ["image-a"]


def test_capture_camera_still_for_experiment_returns_delayed_response(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.web.unit_api as mod

    captured: dict[str, str] = {}

    class DummyTask:
        id = "camera-capture-task"

    def fake_capture_camera_still_task(unit: str, experiment: str) -> DummyTask:
        captured["unit"] = unit
        captured["experiment"] = experiment
        return DummyTask()

    monkeypatch.setattr(mod.whoami, "get_assigned_experiment_name", lambda unit: "experiment-a")
    monkeypatch.setattr(mod.tasks, "capture_camera_still_task", fake_capture_camera_still_task)

    response = client.post("/unit_api/camera/experiments/experiment-a/stills")

    assert response.status_code == 202
    assert response.get_json()["result_url_path"] == "/unit_api/task_results/camera-capture-task"
    assert captured == {
        "unit": HOSTNAME,
        "experiment": "experiment-a",
    }


def test_capture_camera_still_rejects_historical_experiment(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod.whoami, "get_assigned_experiment_name", lambda unit: "current-experiment")
    monkeypatch.setattr(
        mod.tasks,
        "capture_camera_still_task",
        lambda unit, experiment: pytest.fail("A rejected snapshot must not start a capture task."),
    )

    response = client.post("/unit_api/camera/experiments/historical-experiment/stills")

    assert response.status_code == 409
    assert response.get_json()["error"] == "Camera snapshot experiment does not match this worker."


def test_camera_focus_preview_is_served_outside_experiment_still_storage(
    client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    preview_path = camera_focus_preview_path("session-a")
    preview_path.parent.mkdir(parents=True)
    preview_path.write_bytes(b"focus preview")

    response = client.get("/unit_api/camera/focus_sessions/session-a/preview.jpg")

    assert response.status_code == 200
    assert response.data == b"focus preview"
    assert response.content_type == "image/jpeg"


def test_camera_still_for_experiment_requires_matching_experiment(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        image_id="image-a",
    )

    response = client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg")
    wrong_experiment_response = client.get("/unit_api/camera/experiments/experiment-b/stills/image-a.jpg")

    assert response.status_code == 200
    assert response.data == b"fake jpeg"
    assert response.content_type == "image/jpeg"
    assert wrong_experiment_response.status_code == 404


def test_delete_camera_still_for_experiment_removes_stored_image(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        image_id="image-a",
    )

    response = client.delete("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg")

    assert response.status_code == 200
    assert response.get_json()["image_id"] == "image-a"
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg").status_code == 404


def test_delete_camera_still_for_experiment_requires_matching_experiment(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        image_id="image-a",
    )

    response = client.delete("/unit_api/camera/experiments/experiment-b/stills/image-a.jpg")

    assert response.status_code == 404
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg").status_code == 200


def test_rename_camera_still_for_experiment_moves_the_photo(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        image_id="image-a",
    )

    response = client.patch(
        "/unit_api/camera/experiments/experiment-a/stills/image-a.jpg",
        json={"new_image_id": "inoculation"},
    )

    assert response.status_code == 200
    assert response.get_json()["image_id"] == "inoculation"
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg").status_code == 404
    renamed_response = client.get("/unit_api/camera/experiments/experiment-a/stills/inoculation.jpg")
    assert renamed_response.status_code == 200
    assert renamed_response.data == b"fake jpeg"


def test_rename_camera_still_for_experiment_rejects_duplicate_and_invalid_names(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    for image_id in ("image-a", "image-b"):
        store_camera_still(
            source_image_path,
            HOSTNAME,
            experiment="experiment-a",
            image_id=image_id,
        )

    duplicate_response = client.patch(
        "/unit_api/camera/experiments/experiment-a/stills/image-a.jpg",
        json={"new_image_id": "image-b"},
    )
    invalid_response = client.patch(
        "/unit_api/camera/experiments/experiment-a/stills/image-a.jpg",
        json={"new_image_id": "new-name.jpg"},
    )

    assert duplicate_response.status_code == 409
    assert duplicate_response.get_json()["error"] == "A camera image with that name already exists."
    assert invalid_response.status_code == 400
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg").status_code == 200
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-b.jpg").status_code == 200


def test_delete_all_camera_stills_for_experiment_preserves_other_experiments(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    source_image_path = tmp_path / "capture.jpg"
    source_image_path.write_bytes(b"fake jpeg")
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-a",
        image_id="image-a",
    )
    store_camera_still(
        source_image_path,
        HOSTNAME,
        experiment="experiment-b",
        image_id="image-b",
    )

    response = client.delete("/unit_api/camera/experiments/experiment-a/stills")

    assert response.status_code == 200
    assert response.get_json() == {
        "deleted_image_ids": ["image-a"],
        "experiment": "experiment-a",
        "unit": HOSTNAME,
    }
    assert client.get("/unit_api/camera/experiments/experiment-a/stills/image-a.jpg").status_code == 404
    assert client.get("/unit_api/camera/experiments/experiment-b/stills/image-b.jpg").status_code == 200

    retry_response = client.delete("/unit_api/camera/experiments/experiment-a/stills")
    assert retry_response.status_code == 200
    assert retry_response.get_json()["deleted_image_ids"] == []


def test_camera_capture_route_is_not_available(client) -> None:
    assert client.post("/unit_api/camera/capture", json={}).status_code == 404


def test_system_path_rejects_symlink_outside_dot_pioreactor(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")
    (dot_pioreactor / "outside-link").symlink_to(outside_file)
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    response = client.get("/unit_api/system/path/outside-link")

    assert response.status_code == 403


def test_zipped_dot_pioreactor_skips_symlink_outside_root(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text("[section]\n", encoding="utf-8")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")
    (dot_pioreactor / "outside-link").symlink_to(outside_file)
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    response = client.get("/unit_api/zipped_dot_pioreactor")

    assert response.status_code == 200
    with zipfile.ZipFile(BytesIO(response.data)) as archive:
        assert archive.read("config.ini") == b"[section]\n"
        assert "outside-link" not in archive.namelist()


def test_zipped_dot_pioreactor_skips_database_backups(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    storage = dot_pioreactor / "storage"
    storage.mkdir(parents=True)
    (storage / "pioreactor.sqlite.backup").write_bytes(b"own")
    (storage / "leader1.pioreactor.sqlite.backup").write_bytes(b"leader's")
    (storage / "notes.txt").write_text("kept", encoding="utf-8")
    (storage / "camera_stills").mkdir()
    (storage / "camera_stills" / "still.jpg").write_bytes(b"jpeg")
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    response = client.get("/unit_api/zipped_dot_pioreactor")

    assert response.status_code == 200
    with zipfile.ZipFile(BytesIO(response.data)) as archive:
        names = archive.namelist()
        assert archive.getinfo("storage/notes.txt").compress_type == zipfile.ZIP_DEFLATED
        assert archive.read("storage/camera_stills/still.jpg") == b"jpeg"
        assert archive.getinfo("storage/camera_stills/still.jpg").compress_type == zipfile.ZIP_STORED
    assert not any(name.endswith(".sqlite.backup") for name in names)


def test_health_gives_the_leader_address_only_on_other_units(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    assert client.get("/unit_api/health").get_json()["leader_address"] is None

    monkeypatch.setattr(mod.whoami, "am_I_leader", lambda: False)
    monkeypatch.setattr(mod, "get_leader_address", lambda: "leader1.local")
    assert client.get("/unit_api/health").get_json()["leader_address"] == "leader1.local"


def test_health_says_whether_the_unit_is_free_to_join_a_cluster(client, monkeypatch) -> None:
    monkeypatch.setattr(unit_api, "get_leader_hostname", lambda: HOSTNAME)
    monkeypatch.setattr(unit_api, "get_all_workers", lambda: [HOSTNAME])
    standalone = client.get("/unit_api/health").get_json()
    assert (standalone["leader_hostname"], standalone["has_workers"]) == (HOSTNAME, False)

    monkeypatch.setattr(unit_api, "get_all_workers", lambda: [HOSTNAME, "unit2"])
    assert client.get("/unit_api/health").get_json()["has_workers"] is True

    # A joined worker keeps its standalone inventory, but doesn't lead anyone.
    monkeypatch.setattr(unit_api.whoami, "am_I_leader", lambda: False)
    monkeypatch.setattr(unit_api, "get_leader_hostname", lambda: "leader1")
    joined = client.get("/unit_api/health").get_json()
    assert (joined["leader_hostname"], joined["has_workers"]) == ("leader1", False)


def test_task_results_complete_is_preserved_across_polls(client: FlaskClient) -> None:
    unit = "archive_update"
    fanout = {unit: unit_api.tasks.fanout_success(unit, True)}
    result = unit_api.tasks.finished_task_result(fanout)
    for _ in range(2):
        response = client.get(f"/unit_api/task_results/{result.id}")
        assert response.status_code == 200
        assert response.get_json()["status"] == "succeeded"
        assert response.get_json()["result"] == fanout


def test_task_results_complete_when_stored_result_is_none(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod.huey.storage, "has_data_for_key", lambda task_id: task_id == "task-2")
    monkeypatch.setattr(mod.huey, "result", lambda task_id, preserve=False: None)

    resp = client.get("/unit_api/task_results/task-2")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "succeeded"
    assert data["result"] is None


def test_task_results_failed_when_taskexception_contains_plain_error(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod
    from huey.exceptions import TaskException

    task_id = "task-3"
    error_message = (
        'RuntimeError("Command exited during startup grace window. Exit code 2. No such command.")'
    )

    monkeypatch.setattr(mod.huey.storage, "has_data_for_key", lambda candidate: candidate == task_id)
    monkeypatch.setattr(
        mod.huey,
        "result",
        lambda candidate, preserve=False: (_ for _ in ()).throw(TaskException({"error": error_message})),
    )

    resp = client.get(f"/unit_api/task_results/{task_id}")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "failed"
    assert data["error"] == "Command exited during startup grace window. Exit code 2. No such command."


def test_task_rate_limit_rejection_is_terminal_and_readable(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    queue = SqliteHuey(filename=tmp_path / "rate-limit.db")
    monkeypatch.setattr(unit_api, "huey", queue)

    @queue.task()
    @queue.rate_limit("power-actions", limit=1, per=15, retry=False)
    def limited_operation() -> bool:
        return True

    first = limited_operation()
    queue.execute(queue.dequeue())
    assert first.get() is True

    rejected = limited_operation()
    queue.execute(queue.dequeue())
    response = client.get(f"/unit_api/task_results/{rejected.id}")

    assert response.status_code == 200
    assert response.get_json()["status"] == "failed"
    assert response.get_json()["error"] == (
        "Too many requests for this operation. Wait a moment, then try again."
    )
    assert queue.pending_count() == 0
    assert queue.scheduled_count() == 0
    queue.storage.close()


@pytest.mark.parametrize("lock_name", ["delete-experiment-lock", "plugins-lock"])
def test_task_lock_rejection_is_terminal(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, lock_name: str
) -> None:
    def locked_result(task_id: str, preserve: bool = False) -> None:
        raise TaskException({"error": f"TaskLockedException('unable to acquire lock {lock_name}')"})

    monkeypatch.setattr(unit_api.huey.storage, "has_data_for_key", lambda task_id: True)
    monkeypatch.setattr(unit_api.huey, "result", locked_result)

    response = client.get("/unit_api/task_results/locked-task")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "failed"
    assert payload["error"] == "Another operation is in progress. Wait for it to finish, then try again."


def test_invalid_update_target(client) -> None:
    """Invalid target for system update should return 404."""
    resp = client.post(
        "/unit_api/system/update/invalid",
        json={"args": [], "options": {}, "env": {}},
    )
    assert resp.status_code == 404
    assert resp.mimetype == "application/json"
    data = resp.get_json()
    assert data.get("error") == "Invalid target"
    assert data.get("status") == 404
    assert data.get("cause") == "Invalid target"
    assert data.get("remediation") is None


def test_update_app_rejects_malicious_branch_payload(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    def fail_pio_update_app(*_args: str):
        raise AssertionError("update task should not be scheduled")

    monkeypatch.setattr(mod.tasks, "pio_update_app", fail_pio_update_app)

    resp = client.post(
        "/unit_api/system/update/app",
        json={"args": [], "options": {"branch": 'main"; /usr/bin/touch /tmp/pwned #'}, "env": {}},
    )

    assert resp.status_code == 400
    assert "branch/ref" in resp.get_json()["error"]


def test_update_app_rejects_malicious_repo_payload(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    def fail_pio_update_app(*_args: str):
        raise AssertionError("update task should not be scheduled")

    monkeypatch.setattr(mod.tasks, "pio_update_app", fail_pio_update_app)

    resp = client.post(
        "/unit_api/system/update/app",
        json={"args": [], "options": {"branch": "main", "repo": "pioreactor/pioreactor;touch"}, "env": {}},
    )

    assert resp.status_code == 400
    assert "owner/repo" in resp.get_json()["error"]


def test_update_app_validates_and_schedules_safe_update_payload(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.web.unit_api as mod

    captured_args: list[str] = []

    class DummyTask:
        id = "update-app-task"

    def fake_pio_update_app(*args: str):
        captured_args.extend(args)
        return DummyTask()

    monkeypatch.setattr(mod.tasks, "pio_update_app", fake_pio_update_app)

    resp = client.post(
        "/unit_api/system/update/app",
        json={"args": [], "options": {"branch": "feature/test", "repo": "pioreactor/pioreactor"}, "env": {}},
    )

    assert resp.status_code == 202
    assert resp.get_json()["task_id"] == "update-app-task"
    assert captured_args == ["--branch", "feature/test", "--repo", "pioreactor/pioreactor"]


def test_extract_error_message_uses_error_field_only() -> None:
    from pioreactor.web.utils import _extract_error_message

    assert _extract_error_message({"error": " Invalid target "}) == "Invalid target"
    assert _extract_error_message({"description": "Invalid target"}) == "Request failed."


def test_create_task_response_uses_chord_callback_id(client) -> None:
    from pioreactor.web.utils import create_task_response

    class DummyCallback:
        id = "callback-task"

    class DummyChordResult:
        callback = DummyCallback()

    with client.application.app_context():
        response, status_code = create_task_response(DummyChordResult())

    assert status_code == 202
    assert response.get_json()["task_id"] == "callback-task"
    assert response.get_json()["status"] == "accepted"


def test_locked_task_response_describes_running_operation(client) -> None:
    from pioreactor.web.unit_api import _locked_task_response

    with client.application.app_context():
        response, status_code = _locked_task_response("power-lock")

    assert status_code == 202
    assert response.get_json() == {
        "status": "running",
        "lock": "power-lock",
        "retry_after_s": 1,
        "remediation": "Wait for the running operation to finish, then retry.",
    }


def test_get_usb_status_returns_status_payload(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    class FakeUsbStatus:
        def as_dict(self) -> dict[str, object]:
            return {"status": "absent", "partitions": [], "active_mount": None}

    monkeypatch.setattr(mod.usb_utils, "get_usb_status", lambda: FakeUsbStatus())

    resp = client.get("/unit_api/usb")

    assert resp.status_code == 200
    assert resp.get_json() == {"status": "absent", "partitions": [], "active_mount": None}


def test_usb_mount_schedules_task(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    class DummyTask:
        id = "mount-usb-task"

    monkeypatch.setattr(mod.tasks, "mount_usb_task", lambda device=None: DummyTask())

    resp = client.post("/unit_api/usb/mount", json={"device": "/dev/sda1"})

    assert resp.status_code == 202
    assert resp.get_json()["task_id"] == "mount-usb-task"


def test_install_plugin_from_usb_requires_filepath(client) -> None:
    resp = client.post("/unit_api/plugins/install-from-usb", json={})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Invalid request body."
    assert resp.get_json()["remediation"] == "Send a JSON object with the required fields: filepath."


def test_install_python_plugin_file_from_leader_copy_schedules_task(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.web.unit_api as mod

    class DummyTask:
        id = "install-python-plugin-task"

    captured: dict[str, str] = {}

    def fake_install_python_plugin_file_from_leader_copy_task(filename: str) -> DummyTask:
        captured["filename"] = filename
        return DummyTask()

    monkeypatch.setattr(
        mod.tasks,
        "install_python_plugin_file_from_leader_copy_task",
        fake_install_python_plugin_file_from_leader_copy_task,
    )

    resp = client.post(
        "/unit_api/plugins/install-python-file-from-leader-copy",
        json={"filename": "../dropin_plugin.py"},
    )

    assert resp.status_code == 202
    assert resp.get_json()["task_id"] == "install-python-plugin-task"
    assert captured == {"filename": "dropin_plugin.py"}


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("post", "/unit_api/usb/mount"),
        ("post", "/unit_api/hardware/check"),
        ("post", "/unit_api/system/remove_file"),
        ("post", "/unit_api/system/utc_clock"),
        ("post", "/unit_api/jobs/stop"),
        ("patch", "/unit_api/bioreactor/experiments/exp1"),
        ("post", "/unit_api/plugins/install-from-usb"),
        ("post", "/unit_api/plugins/install-python-file-from-leader-copy"),
        ("post", "/unit_api/calibrations/media_pump"),
    ],
)
def test_typed_mutation_routes_reject_malformed_json(client, method: str, endpoint: str) -> None:
    resp = client.open(endpoint, method=method, data=b"{", content_type="application/json")

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Invalid request body."


@pytest.mark.parametrize(
    "endpoint, task_name",
    [
        ("/unit_api/system/reboot", "reboot"),
        ("/unit_api/system/shutdown", "shutdown"),
        ("/unit_api/system/repair", "repair_system"),
    ],
)
def test_system_action_endpoints_schedule_task(
    client, endpoint: str, task_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """System action endpoints should schedule background tasks."""
    task = Mock(return_value=Mock(id="system-task"))
    monkeypatch.setattr(f"pioreactor.web.unit_api.tasks.{task_name}", task)
    resp = client.post(endpoint)
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["task_id"] == "system-task" and "result_url_path" in data
    task.assert_called_once()


def test_reboot_leader_delays_inside_task_not_http_handler(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    class FakeTask:
        id = "reboot-task"

    captured: dict[str, int] = {}

    def fake_reboot(*, wait: int = 0) -> FakeTask:
        captured["wait"] = wait
        return FakeTask()

    def fail_sleep(_seconds: float) -> None:
        raise AssertionError("reboot handler should not sleep before returning task response")

    monkeypatch.setattr(mod, "HOSTNAME", "leader", raising=False)
    monkeypatch.setattr(mod, "get_leader_hostname", lambda: "leader", raising=False)
    monkeypatch.setattr(mod, "_task_is_locked", lambda _lock_name: False)
    monkeypatch.setattr(mod.tasks, "reboot", fake_reboot)
    monkeypatch.setattr(mod, "sleep", fail_sleep, raising=False)

    resp = client.post("/unit_api/system/reboot")

    assert resp.status_code == 202
    assert resp.get_json()["task_id"] == "reboot-task"
    assert captured == {"wait": 5}


@pytest.mark.parametrize("synchronized", [True, False, None])
def test_get_clock_time_success(client, monkeypatch: pytest.MonkeyPatch, synchronized: bool | None) -> None:
    """GET clock time returns success and a timestamp."""
    monkeypatch.setattr("pioreactor.web.unit_api.is_clock_synchronized", lambda: synchronized)
    resp = client.get("/unit_api/system/utc_clock")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data.get("status") == "success"
    assert "clock_time" in data
    assert data["synchronized"] is synchronized


def test_get_disk_space(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    Usage = namedtuple("Usage", ("total", "used", "free"))
    monkeypatch.setattr(mod.shutil, "disk_usage", lambda _path: Usage(total=1000, used=600, free=400))

    resp = client.get("/unit_api/system/disk_space")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data == {
        "available_bytes": 400,
        "total_bytes": 1000,
    }


def test_get_memory(client, monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod, "read_memory_stats", lambda: (200, 1000))

    resp = client.get("/unit_api/system/memory")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data == {
        "available_bytes": 200,
        "total_bytes": 1000,
    }


def test_read_memory_stats_uses_proc_meminfo(tmp_path: Path) -> None:
    from pioreactor.web.unit_api import read_memory_stats

    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        """\
MemTotal:        1024 kB
MemFree:          128 kB
MemAvailable:     512 kB
""",
        encoding="utf-8",
    )

    assert read_memory_stats(meminfo) == (512 * 1024, 1024 * 1024)


def test_read_memory_stats_handles_missing_available_pages_sysconf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pioreactor.web.unit_api as mod

    def fake_sysconf(name: str) -> int:
        if name == "SC_PAGE_SIZE":
            return 4096
        if name == "SC_PHYS_PAGES":
            return 1000
        raise ValueError("unrecognized configuration name")

    monkeypatch.setattr(mod.os, "sysconf_names", {"SC_PAGE_SIZE": 30, "SC_PHYS_PAGES": 31})
    monkeypatch.setattr(mod.os, "sysconf", fake_sysconf)
    monkeypatch.setattr(mod, "read_available_memory_bytes_from_vm_stat", lambda: 800_000)

    assert mod.read_memory_stats(tmp_path / "missing-meminfo") == (800_000, 4_096_000)


def test_set_clock_non_leader(client) -> None:
    resp = client.post("/unit_api/system/utc_clock", json={})
    assert resp.status_code == 400  # need to provide clock data, else it errors
    data = resp.get_json()
    assert data.get("status") == 400
    assert isinstance(data.get("remediation"), str)


def test_set_clock_time_patch_compatibility_alias(client, monkeypatch) -> None:
    """The legacy PATCH alias schedules the same clock-sync task."""
    # Force non-leader behavior
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod, "HOSTNAME", "worker1", raising=False)
    monkeypatch.setattr(mod, "get_leader_hostname", lambda: "leader", raising=False)
    resp = client.patch("/unit_api/system/utc_clock")
    assert resp.status_code == 202
    data = resp.get_json()
    assert data.get("result_url_path", "").startswith("/unit_api/task_results/")


def test_get_versions_endpoints(client) -> None:
    r_app = client.get("/unit_api/versions/app")
    assert r_app.status_code == 200
    v_app = r_app.get_json()
    assert "version" in v_app and isinstance(v_app["version"], str)


def test_get_job_descriptors_endpoint_returns_builtin_and_plugin_jobs(client) -> None:
    response = client.get("/unit_api/jobs/descriptors")

    assert response.status_code == 200
    data = response.get_json()
    assert isinstance(data, list)

    job_names = {job["job_name"] for job in data}
    assert "stirring" in job_names
    assert "self_test" in job_names


def test_get_settings_descriptors_endpoint_returns_settings_collections(
    client,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ui_settings_dir = tmp_path / "ui" / "settings"
    ui_settings_dir.mkdir(parents=True)
    (ui_settings_dir / "00_bioreactor.yaml").write_text(
        """\
key: bioreactor
display_name: Bioreactor
display: false
published_settings:
  - key: current_volume_ml
    label: Current volume
    type: numeric
    display: true
""",
        encoding="utf-8",
    )
    (ui_settings_dir / "05_leds.yaml").write_text(
        """\
key: leds
display_name: LED settings
display: false
published_settings:
  - key: intensity
    label: LED intensity
    type: string
    display: true
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))

    response = client.get("/unit_api/settings/descriptors")

    assert response.status_code == 200
    data = response.get_json()
    assert isinstance(data, list)

    setting_keys = {descriptor["key"] for descriptor in data}
    assert "bioreactor" in setting_keys
    assert "leds" in setting_keys


def test_get_automation_descriptors_endpoint_returns_builtin_and_plugin_automations(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    for root, name in [(tmp_path, "builtin_dosing"), (tmp_path / "plugins", "plugin_dosing")]:
        folder = root / "ui" / "automations" / "dosing"
        folder.mkdir(parents=True)
        (folder / f"{name}.yaml").write_bytes(
            yaml_encode({"automation_name": name, "display_name": name, "description": name})
        )

    response = client.get("/unit_api/automations/descriptors/dosing")

    assert response.status_code == 200
    assert {automation["automation_name"] for automation in response.get_json()} == {
        "builtin_dosing",
        "plugin_dosing",
    }


def test_get_bioreactor_values_endpoint_returns_defaults(client) -> None:
    resp = client.get("/unit_api/bioreactor/experiments/exp1")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["values"]["current_volume_ml"] == pytest.approx(14.0)
    assert data["values"]["efflux_tube_volume_ml"] == pytest.approx(14.0)
    assert data["values"]["alt_media_fraction"] == pytest.approx(0.0)


def test_get_bioreactor_values_endpoint_returns_persisted_values(client) -> None:
    set_bioreactor_value("exp1", "current_volume_ml", 11.2)
    set_bioreactor_value("exp1", "efflux_tube_volume_ml", 15.0)
    set_bioreactor_value("exp1", "alt_media_fraction", 0.3)

    resp = client.get("/unit_api/bioreactor/experiments/exp1")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["values"]["current_volume_ml"] == pytest.approx(11.2)
    assert data["values"]["efflux_tube_volume_ml"] == pytest.approx(15.0)
    assert data["values"]["alt_media_fraction"] == pytest.approx(0.3)


def test_update_bioreactor_values_endpoint_persists_and_publishes(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mqtt = FakeMQTTClient()
    logged: list[str] = []

    class FakeLogger:
        def info(self, message: str) -> None:
            logged.append(message)

        def clean_up(self) -> None:
            pass

    monkeypatch.setattr(unit_api, "create_client", lambda: mqtt)
    monkeypatch.setattr("pioreactor.web.unit_api.create_logger", lambda *args, **kwargs: FakeLogger())

    resp = client.patch(
        "/unit_api/bioreactor/experiments/exp1",
        json={"values": {"current_volume_ml": 11.2, "alt_media_fraction": 0.3}},
    )

    assert resp.status_code == 200
    assert resp.get_json() == {"status": "success"}
    values = client.get("/unit_api/bioreactor/experiments/exp1").get_json()["values"]
    assert values["current_volume_ml"] == 11.2
    assert values["alt_media_fraction"] == 0.3
    assert [topic for topic, _, retain in mqtt.published if retain] == [
        f"pioreactor/{HOSTNAME}/exp1/bioreactor/current_volume_ml",
        f"pioreactor/{HOSTNAME}/exp1/bioreactor/alt_media_fraction",
    ]
    assert logged == [
        "Updated current_volume_ml from 14.0 mL to 11.2 mL.",
        "Updated alt_media_fraction from 0.0 to 0.3.",
    ]


@pytest.mark.parametrize("invalid", [100.0, -1, "nan", True, None])
def test_invalid_bioreactor_patch_neither_persists_nor_publishes(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, invalid: object
) -> None:
    mqtt = FakeMQTTClient()
    monkeypatch.setattr(unit_api, "create_client", lambda: mqtt)
    monkeypatch.setattr(unit_api, "create_logger", lambda *args, **kwargs: Mock())
    path = "/unit_api/bioreactor/experiments/exp1"
    before = client.get(path).get_json()

    resp = client.patch(path, json={"values": {"current_volume_ml": 10, "efflux_tube_volume_ml": invalid}})

    assert resp.status_code == 400
    assert "efflux_tube_volume_ml" in resp.get_json()["error"]
    assert not mqtt.published
    assert client.get(path).get_json() == before


def test_valid_patch_replaces_volume_previously_stored_as_null(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mqtt = FakeMQTTClient()
    monkeypatch.setattr(unit_api, "create_client", lambda: mqtt)
    monkeypatch.setattr(unit_api, "create_logger", lambda *args, **kwargs: Mock())
    path = "/unit_api/bioreactor/experiments/exp1"
    with local_persistent_storage("bioreactor") as cache:
        cache[("exp1", "current_volume_ml")] = None  # SQLite stored NaN as NULL.

    assert client.get(path).status_code == 409
    assert client.patch(path, json={"values": {"current_volume_ml": "12.5"}}).status_code == 200
    assert client.get(path).get_json()["values"]["current_volume_ml"] == 12.5
    assert len(mqtt.published) == 1


def test_run_job_rejects_manual_add_media_that_reaches_safety_threshold(
    client, monkeypatch, installed_pumps
) -> None:
    from pioreactor.unit_model import save_local_model

    save_local_model("pioreactor_20ml", "1.5")
    import pioreactor.web.unit_api as mod

    set_bioreactor_value("exp1", "current_volume_ml", 12.0)
    monkeypatch.setattr(mod, "is_rate_limited", lambda _job_name: False)
    monkeypatch.setattr(
        mod.tasks,
        "pio_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not run")),
    )

    response = client.post(
        "/unit_api/jobs/run/job_name/add_media",
        json={
            "args": [],
            "options": {"ml": 6.0},
            "env": {"EXPERIMENT": "exp1"},
            "config_overrides": [],
        },
    )

    assert response.status_code == 400
    data = response.get_json()
    assert data["error"] == "Requested dose would meet or exceed the reactor safety threshold."


def test_run_job_preserves_profile_pump_steps(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(return_value=SimpleNamespace(id="pump-sequence"))
    monkeypatch.setattr(unit_api.tasks, "pio_run", run)
    monkeypatch.setattr(unit_api, "is_rate_limited", lambda _job_name: False)
    response = client.post(
        "/unit_api/jobs/run/job_name/pumps",
        json={"options": {"alt_media": 2, "sleep": 5, "waste": 2, "alt_media_": 1.5}},
    )

    assert response.status_code == 202
    assert run.call_args.args == (
        "pumps",
        "--alt_media",
        "2",
        "--sleep",
        "5",
        "--waste",
        "2",
        "--alt_media_",
        "1.5",
    )


def test_run_job_rejects_unknown_request_fields(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod, "is_rate_limited", lambda _job_name: False)
    monkeypatch.setattr(
        mod.tasks,
        "pio_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not run")),
    )

    response = client.post(
        "/unit_api/jobs/run/job_name/stirring",
        json={"optoins": {"target_rpm": 10}},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."
    assert response.get_json()["status"] == 400


def test_run_job_allows_manual_add_media_below_safety_threshold(client, monkeypatch, installed_pumps) -> None:
    from pioreactor.unit_model import save_local_model

    save_local_model("pioreactor_20ml", "1.5")
    import pioreactor.web.unit_api as mod

    class DummyTask:
        id = "task-allow-add-media"

    set_bioreactor_value("exp1", "current_volume_ml", 12.0)
    monkeypatch.setattr(mod, "is_rate_limited", lambda _job_name: False)
    monkeypatch.setattr(mod.tasks, "pio_run", lambda *_args, **_kwargs: DummyTask())

    response = client.post(
        "/unit_api/jobs/run/job_name/add_media",
        json={
            "args": [],
            "options": {"ml": 5.9},
            "env": {"EXPERIMENT": "exp1"},
            "config_overrides": [],
        },
    )

    assert response.status_code == 202


def test_manual_dosing_ignores_stale_request_model(
    client, monkeypatch: pytest.MonkeyPatch, installed_pumps: None
) -> None:
    from pioreactor.unit_model import save_local_model

    save_local_model("pioreactor_20ml", "1.5")
    set_bioreactor_value("exp1", "current_volume_ml", 17.0)
    monkeypatch.setattr(unit_api, "is_rate_limited", lambda _job_name: False)
    response = client.post(
        "/unit_api/jobs/run/job_name/add_media",
        json={
            "args": [],
            "options": {"ml": 2.0},
            "env": {"EXPERIMENT": "exp1", "MODEL_NAME": "pioreactor_40ml", "MODEL_VERSION": "1.5"},
            "config_overrides": [],
        },
    )
    assert response.status_code == 400
    assert "safety threshold" in response.get_json()["error"]


def test_hardware_check_requires_model_payload(client) -> None:
    resp = client.post("/unit_api/hardware/check", json={})
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["error"] == "Invalid request body."
    assert data.get("status") == 400
    assert data.get("remediation") == (
        "Send a JSON object with the required fields: model_name, model_version."
    )


def test_hardware_check_queues_task(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    class DummyTask:
        id = "task-456"

    monkeypatch.setattr(mod.tasks, "check_model_hardware", lambda *_args, **_kwargs: DummyTask())

    resp = client.post(
        "/unit_api/hardware/check",
        json={"model_name": "pioreactor_20ml", "model_version": "1.5"},
    )
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["task_id"] == "task-456"


@pytest.mark.xfail(
    reason="pio-h4k6: API plugin allowlist enforcement is commented out; missing allowlist does not reject installation.",
    strict=True,
    raises=AssertionError,
)
def test_install_plugin_rejects_without_allowlist(client, monkeypatch, tmp_path) -> None:
    """API install should fail closed if allowlist is missing."""
    import pioreactor.web.unit_api as mod

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setattr(
        mod.tasks,
        "install_plugin_task",
        lambda *args, **kwargs: SimpleNamespace(id="unexpected-install"),
    )

    resp = client.post(
        "/unit_api/plugins/install",
        json={"args": ["safe-plugin"], "options": {}, "env": {}},
    )
    assert resp.status_code == 403
    assert b"allowlist" in resp.data


@pytest.mark.xfail(
    reason="pio-h4k6: API plugin allowlist enforcement is commented out; unlisted package does not reject installation.",
    strict=True,
    raises=AssertionError,
)
def test_install_plugin_rejects_not_allowlisted(client, monkeypatch) -> None:
    """API install should reject plugins not on the allowlist."""
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(
        mod.tasks,
        "install_plugin_task",
        lambda *args, **kwargs: SimpleNamespace(id="unexpected-install"),
    )

    resp = client.post(
        "/unit_api/plugins/install",
        json={"args": ["blocked-plugin"], "options": {}, "env": {}},
    )
    assert resp.status_code == 403
    assert b"allowlist" in resp.data


def test_install_plugin_forwards_version(client, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str | None] = {}

    class DummyTask:
        id = "task-123"

    def fake_install_plugin_task(
        name: str, source: str | None = None, version: str | None = None
    ) -> DummyTask:
        captured.update(name=name, source=source, version=version)
        return DummyTask()

    monkeypatch.setattr("pioreactor.web.unit_api.tasks.install_plugin_task", fake_install_plugin_task)

    response = client.post(
        "/unit_api/plugins/install",
        json={"args": ["pioreactor-air-bubbler"], "options": {"version": "0.12.1"}},
    )

    assert response.status_code == 202
    assert captured == {
        "name": "pioreactor-air-bubbler",
        "source": None,
        "version": "0.12.1",
    }


def test_install_plugin_rejects_source_with_version(client) -> None:
    response = client.post(
        "/unit_api/plugins/install",
        json={
            "args": ["pioreactor-air-bubbler"],
            "options": {"source": "plugin.whl", "version": "0.12.1"},
        },
    )

    assert response.status_code == 400


def test_install_plugin_allows_allowlisted(client, monkeypatch) -> None:
    """API install should proceed for allowlisted plugins."""
    import pioreactor.web.unit_api as mod

    captured = {}

    def fake_install_plugin_task(*args, **kwargs):
        captured["args"] = args

        class DummyTask:
            id = "task-123"

        return DummyTask()

    monkeypatch.setattr(mod.tasks, "install_plugin_task", fake_install_plugin_task)

    resp = client.post(
        "/unit_api/plugins/install",
        json={"args": ["pioreactor-air-bubbler"], "options": {}, "env": {}},
    )
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["task_id"] == "task-123"
    assert captured["args"] == ("pioreactor-air-bubbler",)


def test_uninstall_plugin_rejects_when_ui_installs_are_disabled(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import pioreactor.web.unit_api as mod

    (tmp_path / "DISALLOW_UI_INSTALLS").touch()
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setattr(
        mod.tasks,
        "uninstall_plugin_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not run")),
    )

    response = client.post(
        "/unit_api/plugins/uninstall",
        json={"args": ["example-plugin"], "options": {}, "env": {}},
    )

    assert response.status_code == 403
    assert response.get_json() == {
        "error": "DISALLOW_UI_INSTALLS is present",
        "status": 403,
        "cause": "Plugin installs are disabled on this unit.",
        "remediation": "Remove DISALLOW_UI_INSTALLS or install via SSH.",
    }


def test_uninstall_plugin_queues_task(client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import pioreactor.web.unit_api as mod

    class DummyTask:
        id = "task-123"

    captured: list[str] = []
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setattr(
        mod.tasks,
        "uninstall_plugin_task",
        lambda plugin_name: captured.append(plugin_name) or DummyTask(),
    )

    response = client.post(
        "/unit_api/plugins/uninstall",
        json={"args": ["example-plugin"], "options": {}, "env": {}},
    )

    assert response.status_code == 202
    assert response.get_json()["task_id"] == "task-123"
    assert captured == ["example-plugin"]


def test_get_jobs_returns_history(client) -> None:
    from time import sleep

    from pioreactor.utils.job_manager import JobManager

    with JobManager() as jm:
        old_job_id = jm.register_and_set_running(
            unit="unit1",
            experiment="exp_old",
            job_name="old_job",
            job_source="test",
            pid=1001,
            leader="leader",
            is_long_running_job=False,
        )
        jm.set_not_running(old_job_id)

        sleep(0.02)

        newest_job_id = jm.register_and_set_running(
            unit="unit1",
            experiment="exp_new",
            job_name="new_job",
            job_source="test",
            pid=1002,
            leader="leader",
            is_long_running_job=False,
        )

    response = client.get("/unit_api/jobs")
    assert response.status_code == 200
    rows = response.get_json()
    assert isinstance(rows, list)
    assert [row["job_id"] for row in rows[:2]] == [newest_job_id, old_job_id]
    assert set(rows[0]) == {
        "job_id",
        "job_name",
        "experiment",
        "job_source",
        "unit",
        "started_at",
        "ended_at",
    }


def test_get_running_jobs_endpoint_filters_results(client) -> None:
    from pioreactor.utils.job_manager import JobManager

    with JobManager() as jm:
        stopped_job_id = jm.register_and_set_running(
            unit="unit1",
            experiment="exp_old",
            job_name="old_job",
            job_source="test",
            pid=1003,
            leader="leader",
            is_long_running_job=False,
        )
        jm.set_not_running(stopped_job_id)

        running_job_id = jm.register_and_set_running(
            unit="unit1",
            experiment="exp_new",
            job_name="new_job",
            job_source="test",
            pid=1004,
            leader="leader",
            is_long_running_job=False,
        )

    response = client.get("/unit_api/jobs/running")
    assert response.status_code == 200
    rows = response.get_json()
    assert isinstance(rows, list)
    assert [row["job_id"] for row in rows] == [running_job_id]


@pytest.mark.parametrize("device", ["od", "od45", "media_pump"])
def test_upload_od_calibration_rejects_wrong_device(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, device: str
) -> None:
    from pioreactor import calibrations

    monkeypatch.setattr(calibrations, "CALIBRATION_PATH", tmp_path / "calibrations")
    save_file = Mock()
    monkeypatch.setattr(unit_api.tasks, "save_uploaded_calibration", save_file)
    calibration = OD600Calibration(
        calibration_name="wrong_device",
        calibrated_on_pioreactor_unit="unit1",
        created_at=datetime.now(timezone.utc),
        curve_data_=PolyFitCoefficients(coefficients=[0.0, 1.0]),
        recorded_data={"x": [0.0, 1.0], "y": [0.0, 1.0]},
        ir_led_intensity=80,
        angle="90",
        pd_channel="2",
    )
    response = client.post(
        f"/unit_api/calibrations/{device}",
        json={"calibration_data": yaml_encode(calibration).decode(), "set_as_active": True},
    )

    assert response.status_code == 400
    assert "Use device `od90`" in response.get_json()["error"]
    save_file.assert_not_called()
    assert not (tmp_path / "calibrations").exists()
    with local_persistent_storage("active_calibrations") as cache:
        assert cache.get(device) != "wrong_device"


def test_upload_od_calibration_saves_to_matching_device(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor import calibrations

    calibration_root = tmp_path / "calibrations"
    (calibration_root / "od90").mkdir(parents=True)
    monkeypatch.setattr(calibrations, "CALIBRATION_PATH", calibration_root)
    monkeypatch.setattr(unit_api.tasks.huey, "immediate", True)
    calibration = OD600Calibration(
        calibration_name="copied_od90",
        calibrated_on_pioreactor_unit="unit1",
        created_at=datetime.now(timezone.utc),
        curve_data_=PolyFitCoefficients(coefficients=[0.0, 1.0]),
        recorded_data={"x": [0.0, 1.0], "y": [0.0, 1.0]},
        ir_led_intensity=80,
        angle="90",
        pd_channel="2",
    )
    raw_yaml = yaml_encode(calibration).decode()
    response = client.post(
        "/unit_api/calibrations/od90",
        json={"calibration_data": raw_yaml, "set_as_active": True},
    )

    assert response.status_code == 201
    assert (calibration_root / "od90" / "copied_od90.yaml").read_text() == raw_yaml
    with local_persistent_storage("active_calibrations") as cache:
        assert cache["od90"] == "copied_od90"


def test_create_calibration_sets_active_when_requested(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(
        mod.tasks, "save_uploaded_calibration", lambda *_args, **_kwargs: FakeTaskResult(True)
    )

    response = client.post(
        "/unit_api/calibrations/media_pump",
        json={
            "calibration_data": _build_valid_calibration_yaml("uploaded_active"),
            "set_as_active": True,
        },
    )

    assert response.status_code == 201
    with local_persistent_storage("active_calibrations") as cache:
        assert cache.get("media_pump") == "uploaded_active"


def test_create_calibration_does_not_set_active_by_default(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(
        mod.tasks, "save_uploaded_calibration", lambda *_args, **_kwargs: FakeTaskResult(True)
    )

    response = client.post(
        "/unit_api/calibrations/media_pump",
        json={"calibration_data": _build_valid_calibration_yaml("uploaded_inactive")},
    )

    assert response.status_code == 201
    with local_persistent_storage("active_calibrations") as cache:
        assert cache.get("media_pump") is None


def test_create_calibration_rejects_non_boolean_set_as_active(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(
        mod.tasks, "save_uploaded_calibration", lambda *_args, **_kwargs: FakeTaskResult(True)
    )

    response = client.post(
        "/unit_api/calibrations/media_pump",
        json={
            "calibration_data": _build_valid_calibration_yaml("invalid_bool"),
            "set_as_active": "yes",
        },
    )

    assert response.status_code == 400


@pytest.mark.parametrize("candidate_name", ["reference", "replacement"])
def test_create_calibration_returns_error_if_save_fails(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, candidate_name: str
) -> None:
    from pioreactor import calibrations

    monkeypatch.setattr(calibrations, "CALIBRATION_PATH", tmp_path)
    monkeypatch.setattr(unit_api.tasks.huey, "immediate", True)
    endpoint = "/unit_api/calibrations/media_pump"
    original = _build_valid_calibration_yaml("reference")
    path = tmp_path / "media_pump" / "reference.yaml"
    path.parent.mkdir()
    initial = client.post(endpoint, json={"calibration_data": original, "set_as_active": True})
    assert initial.status_code == 201
    path.chmod(0o664)
    candidate = _build_valid_calibration_yaml(candidate_name).replace("hz: 250.0", "hz: 500.0")

    def fail_replace(self: Path, target: Path) -> None:
        raise OSError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        response = client.post(endpoint, json={"calibration_data": candidate, "set_as_active": True})
    assert response.status_code == 500
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == original.encode()
    active = calibrations.load_active_calibration("media_pump")
    assert active is not None and active.calibration_name == "reference" and active.hz == 250.0

    response = client.post(endpoint, json={"calibration_data": candidate, "set_as_active": True})
    assert response.status_code == 201
    active = calibrations.load_active_calibration("media_pump")
    assert active is not None and active.calibration_name == candidate_name and active.hz == 500.0
    assert path.stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize(
    ("method", "endpoint", "invalid_field"),
    [
        ("get", "/unit_api/calibrations/%2E%2E", "device"),
        ("get", "/unit_api/calibrations/media_pump/%2E%2E", "calibration_name"),
        ("delete", "/unit_api/calibrations/%2E%2E/reference", "device"),
        ("patch", "/unit_api/active_calibrations/media_pump/%2E%2E", "calibration_name"),
        ("delete", "/unit_api/active_calibrations/%2E%2E", "device"),
        ("get", "/unit_api/estimators/%2E%2E", "device"),
        ("get", "/unit_api/estimators/od_fused/%2E%2E", "estimator_name"),
        ("delete", "/unit_api/estimators/%2E%2E/reference", "device"),
        ("patch", "/unit_api/active_estimators/od_fused/%2E%2E", "estimator_name"),
        ("delete", "/unit_api/active_estimators/%2E%2E", "device"),
    ],
)
def test_calibration_and_estimator_routes_reject_invalid_path_components(
    client, method: str, endpoint: str, invalid_field: str
) -> None:
    response = client.open(endpoint, method=method)

    assert response.status_code == 400
    assert response.get_json()["error"] == f"Missing or invalid '{invalid_field}'."
    assert response.get_json()["cause"] == (
        f"{invalid_field.replace('_', ' ').capitalize()} is missing or contains invalid characters."
    )
    assert response.get_json()["remediation"] is not None


def test_create_calibration_accepts_valid_filename_characters(client, monkeypatch) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(
        mod.tasks, "save_uploaded_calibration", lambda *_args, **_kwargs: FakeTaskResult(True)
    )

    response = client.post(
        "/unit_api/calibrations/media-pump_2.1",
        json={"calibration_data": _build_valid_calibration_yaml("reference 2.1")},
    )

    assert response.status_code == 201


def test_set_active_calibration_rejects_missing_file(client, monkeypatch, tmp_path) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod, "CALIBRATION_PATH", tmp_path)

    response = client.patch("/unit_api/active_calibrations/od90/missing")

    assert response.status_code == 404
    with local_persistent_storage("active_calibrations") as cache:
        assert cache.get("od90") is None


def test_set_active_estimator_rejects_missing_file(client, monkeypatch, tmp_path) -> None:
    import pioreactor.web.unit_api as mod

    monkeypatch.setattr(mod, "ESTIMATOR_PATH", tmp_path)

    response = client.patch("/unit_api/active_estimators/od_fused/missing")

    assert response.status_code == 404
    with local_persistent_storage("active_estimators") as cache:
        assert cache.get("od_fused") is None
