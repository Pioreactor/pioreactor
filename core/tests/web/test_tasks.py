# -*- coding: utf-8 -*-
import json
import os
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime
from datetime import UTC
from http.client import HTTPMessage
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any
from unittest.mock import Mock
from urllib.parse import urlparse

import pytest
from flask.testing import FlaskClient
from huey.exceptions import RateLimitExceeded
from huey.storage import SqliteStorage
from pioreactor import hardware
from pioreactor import pubsub
from pioreactor.camera import CameraStillMetadata
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.mureq import HTTPException
from pioreactor.mureq import Response
from pioreactor.web import db as web_db
from pioreactor.web import tasks


def _response(status_code: int, payload: dict[str, Any]) -> Response:
    return Response("http://unit.local", status_code, HTTPMessage(), json.dumps(payload).encode())


def _clear_rate_limit(name: str) -> None:
    tasks.huey.delete(f"{tasks.huey.name}.rl.{name}.w")
    tasks.huey.storage.delete_counter(f"{tasks.huey.name}.rl.{name}")


def _clear_lock(name: str) -> None:
    tasks.huey.delete(f"{tasks.huey.name}.lock.{name}")


def test_importing_tasks_does_not_import_web_app() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import pioreactor.web.tasks; print('pioreactor.web.app' in sys.modules)",
        ],
        check=True,
        capture_output=True,
        text=True,
        env={**dict(os.environ), "SKIP_PLUGINS": "1"},
    )

    assert result.stdout.strip() == "False"


def test_periodic_camera_capture_attempts_capture_when_detection_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable_camera(unit: str, *, experiment: str | None, capture_reason: str) -> CameraStillMetadata:
        raise tasks.CameraUnavailableError("camera unavailable")

    _clear_lock("camera-lock")
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit-a")
    monkeypatch.setattr(tasks.whoami, "get_assigned_experiment_name", lambda unit: "experiment-a")
    monkeypatch.setattr(tasks, "get_camera_detection_status", lambda: "unknown")
    monkeypatch.setattr(tasks, "camera_snapshot_is_due", lambda unit, experiment, interval: True)
    monkeypatch.setattr(tasks, "capture_camera_still", unavailable_camera)

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result == {"captured": False, "reason": "camera_unavailable"}


def test_periodic_camera_capture_skips_confirmed_missing_camera(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit-a")
    monkeypatch.setattr(tasks.whoami, "is_active", lambda unit: True)
    monkeypatch.setattr(
        tasks.whoami,
        "get_assigned_experiment_name",
        lambda unit: pytest.fail("a unit without a camera must not ask the leader for its experiment"),
    )
    monkeypatch.setattr(tasks, "get_camera_detection_status", lambda: "configured_camera_not_detected")
    monkeypatch.setattr(
        tasks,
        "capture_camera_still",
        lambda *_args, **_kwargs: pytest.fail("confirmed missing cameras must not be captured"),
    )

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result == {"captured": False, "reason": "camera_unavailable"}


def test_periodic_camera_capture_skips_capture_before_snapshot_is_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit-a")
    monkeypatch.setattr(tasks.whoami, "get_assigned_experiment_name", lambda unit: "experiment-a")
    monkeypatch.setattr(tasks, "get_camera_detection_status", lambda: "detected")
    monkeypatch.setattr(tasks, "camera_snapshot_is_due", lambda unit, experiment, interval: False)
    monkeypatch.setattr(
        tasks,
        "capture_camera_still",
        lambda *_args, **_kwargs: pytest.fail("a snapshot that isn't due must not be captured"),
    )

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result == {"captured": False, "reason": "not_due"}


def test_periodic_camera_capture_noops_when_auto_capture_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "camera_auto_capture_is_enabled", lambda: False)
    monkeypatch.setattr(
        tasks,
        "get_unit_name",
        lambda: pytest.fail("disabled camera auto-capture must not inspect the unit"),
    )

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result == {"captured": False, "reason": "disabled"}


def test_periodic_camera_capture_noops_when_worker_is_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit-a")
    monkeypatch.setattr(tasks.whoami, "is_active", lambda unit: False)
    monkeypatch.setattr(tasks.whoami, "get_assigned_experiment_name", lambda unit: "experiment-a")
    monkeypatch.setattr(
        tasks,
        "get_camera_detection_status",
        lambda: pytest.fail("inactive workers must not probe the camera"),
    )

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result == {"captured": False, "reason": "inactive"}


def test_periodic_camera_capture_ignores_legacy_camera_feature_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    monkeypatch.setitem(tasks.pioreactor_config["camera"], "enabled", "0")
    monkeypatch.setattr(tasks, "camera_auto_capture_is_enabled", lambda: True)
    monkeypatch.setattr(tasks, "camera_snapshot_interval_minutes", lambda: 1)
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit-a")
    monkeypatch.setattr(tasks.whoami, "is_active", lambda unit: True)
    monkeypatch.setattr(tasks.whoami, "get_assigned_experiment_name", lambda unit: "experiment-a")
    monkeypatch.setattr(tasks, "camera_snapshot_is_due", lambda unit, experiment, interval: True)
    monkeypatch.setattr(tasks, "get_camera_detection_status", lambda: "detected")
    metadata = CameraStillMetadata(
        experiment="experiment-a",
        captured_at=datetime(2026, 6, 10, 12, 0, tzinfo=UTC),
        image_id="scheduled-image",
    )
    captures: list[tuple[str, str | None, str]] = []

    def capture(unit: str, *, experiment: str | None, capture_reason: str) -> CameraStillMetadata:
        captures.append((unit, experiment, capture_reason))
        return metadata

    publications: list[tuple[str, str, CameraStillMetadata]] = []
    monkeypatch.setattr(tasks, "capture_camera_still", capture)
    monkeypatch.setattr(
        tasks,
        "enqueue_latest_camera_still_publication",
        lambda unit, experiment, still: publications.append((unit, experiment, still)),
    )

    result = tasks.capture_camera_still_periodic_task.call_local()

    assert result["captured"] is True
    assert captures == [("unit-a", "experiment-a", "scheduled")]
    assert publications == [("unit-a", "experiment-a", metadata)]


def test_huey_lifecycle_starts_and_stops_camera_warmer(monkeypatch: pytest.MonkeyPatch) -> None:
    lifecycle: list[str] = []
    monkeypatch.setattr(tasks, "get_plugins", lambda: [])
    monkeypatch.setattr(tasks, "start_camera_warmer", lambda: lifecycle.append("start") or True)
    monkeypatch.setattr(tasks, "stop_camera_warmer", lambda: lifecycle.append("stop"))

    tasks.initialized()
    tasks.clean_up_camera_warmer()

    assert lifecycle == ["start", "stop"]


def test_user_requested_camera_capture_records_capture_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    captured_reasons: list[str] = []
    metadata = CameraStillMetadata(
        experiment="experiment-a",
        captured_at=datetime(2026, 6, 10, 12, 0, tzinfo=UTC),
        image_id="image-a",
    )

    def fake_capture_camera_still(
        unit: str, *, experiment: str | None, capture_reason: str
    ) -> CameraStillMetadata:
        captured_reasons.append(capture_reason)
        return metadata

    monkeypatch.setattr(tasks, "capture_camera_still", fake_capture_camera_still)

    tasks.capture_camera_still_task.call_local("unit-a", "experiment-a")

    assert captured_reasons == ["manual"]


def test_latest_camera_still_publication_is_retained_and_scoped_to_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[tuple[str, bytes | None, dict[str, object]]] = []

    def fake_publish(topic: str, message: bytes | None, **kwargs: object) -> None:
        published.append((topic, message, kwargs))

    monkeypatch.setattr(tasks, "publish", fake_publish)

    tasks.publish_latest_camera_still_task.call_local(
        "unit-a",
        "experiment-a",
        {"image_id": "image-a"},
    )

    assert published == [
        (
            "pioreactor/unit-a/experiment-a/camera/latest_still",
            b'{"image_id":"image-a"}',
            {"retries": 1, "retain": True},
        )
    ]


@pytest.mark.parametrize(
    ("now", "captured_at", "interval_minutes", "expected"),
    [
        (
            datetime(2026, 6, 10, 12, 0, 59, tzinfo=UTC),
            datetime(2026, 6, 10, 12, 0, 1, tzinfo=UTC),
            1,
            False,
        ),
        (
            datetime(2026, 6, 10, 12, 1, 45, tzinfo=UTC),
            datetime(2026, 6, 10, 12, 0, 46, tzinfo=UTC),
            1,
            True,
        ),
        (
            datetime(2026, 6, 10, 12, 1, 45, tzinfo=UTC),
            datetime(2026, 6, 10, 12, 0, 46, tzinfo=UTC),
            2,
            False,
        ),
        (
            datetime(2026, 6, 10, 12, 2, 45, tzinfo=UTC),
            datetime(2026, 6, 10, 12, 0, 46, tzinfo=UTC),
            2,
            True,
        ),
    ],
)
def test_camera_snapshot_is_due_uses_scheduler_minute_intervals(
    now: datetime,
    captured_at: datetime,
    interval_minutes: int,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = CameraStillMetadata(
        experiment="experiment-a",
        captured_at=captured_at,
        image_id="image-a",
    )
    monkeypatch.setattr(tasks, "current_utc_datetime", lambda: now)
    monkeypatch.setattr(
        tasks,
        "list_camera_still_metadata",
        lambda unit, *, experiment, limit: [metadata],
    )

    assert tasks.camera_snapshot_is_due("unit-a", "experiment-a", interval_minutes) is expected


def test_camera_snapshot_interval_minutes_rejects_negative_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tasks.pioreactor_config,
        "getint",
        lambda section, option, *, fallback: -1,
    )

    with pytest.raises(ValueError, match="must be 0 or a positive integer"):
        tasks.camera_snapshot_interval_minutes()


def test_camera_focus_calibration_action_uses_ephemeral_preview_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = object()
    captured: dict[str, str] = {}

    def fake_capture_task(unit: str, session_id: str) -> object:
        captured["unit"] = unit
        captured["session_id"] = session_id
        return task

    monkeypatch.setattr(tasks, "capture_camera_focus_preview_task", fake_capture_task)

    handler = tasks.get_calibration_action("camera_focus_capture")
    returned_task, error_label, normalize = handler({"unit": "unit-a", "session_id": "session-a"})

    assert returned_task is task
    assert error_label == "Camera focus preview"
    assert normalize({"captured": True}) == {"captured": True}
    assert captured == {
        "unit": "unit-a",
        "session_id": "session-a",
    }


def test_camera_focus_preview_task_captures_without_experiment_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("camera-lock")
    captured: list[tuple[str, str]] = []

    def fake_capture(unit: str, session_id: str) -> tuple[Path, int]:
        captured.append((unit, session_id))
        return Path("/tmp/preview.jpg"), 1750

    monkeypatch.setattr(tasks, "capture_camera_focus_preview", fake_capture)

    result = tasks.capture_camera_focus_preview_task.call_local("unit-a", "session-a")

    assert result == {"captured": True, "focus_score": 1750}
    assert captured == [("unit-a", "session-a")]


def test_camera_focus_cleanup_action_uses_preview_delete_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = object()
    captured: dict[str, object] = {}

    def fake_delete_task(unit: str, session_id: str) -> object:
        captured.update(unit=unit, session_id=session_id)
        return task

    monkeypatch.setattr(tasks, "delete_camera_focus_preview_task", fake_delete_task)

    handler = tasks.get_calibration_action("camera_focus_cleanup")
    returned_task, error_label, normalize = handler(
        {
            "unit": "unit-a",
            "session_id": "session-a",
        }
    )

    assert returned_task is task
    assert error_label == "Camera focus preview cleanup"
    assert normalize({"deleted": True}) == {"deleted": True}
    assert captured == {
        "unit": "unit-a",
        "session_id": "session-a",
    }


@pytest.mark.parametrize("deleted", [True, False])
def test_camera_focus_cleanup_task_reports_if_preview_was_deleted(
    deleted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "delete_camera_focus_preview", lambda session_id: deleted)

    result = tasks.delete_camera_focus_preview_task.call_local("unit-a", "session-a")

    assert result == {"deleted": deleted}


def test_camera_focus_tasks_publish_results_when_huey_is_not_immediate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", False)
    monkeypatch.setattr(
        tasks.huey,
        "storage",
        SqliteStorage(tasks.huey.name, filename=tmp_path / "huey.db"),
    )
    monkeypatch.setattr(
        tasks,
        "capture_camera_focus_preview",
        lambda unit, session_id: (Path("/tmp/preview.jpg"), 1750),
    )
    monkeypatch.setattr(tasks, "delete_camera_focus_preview", lambda session_id: True)

    capture_result = tasks.capture_camera_focus_preview_task("unit-a", "session-a")
    capture_task = tasks.huey.dequeue()
    assert capture_task is not None
    tasks.huey.execute(capture_task)

    assert capture_result.get(blocking=True, timeout=0.1) == {
        "captured": True,
        "focus_score": 1750,
    }

    cleanup_result = tasks.delete_camera_focus_preview_task("unit-a", "session-a")
    cleanup_task = tasks.huey.dequeue()
    assert cleanup_task is not None
    tasks.huey.execute(cleanup_task)

    assert cleanup_result.get(blocking=True, timeout=0.1) == {"deleted": True}


def test_delete_experiment_task_deletes_and_reports_reclaimable_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "app.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE experiments (
                experiment TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE experiment_worker_assignments (pioreactor_unit TEXT, experiment TEXT);
            INSERT INTO experiment_worker_assignments VALUES ('unit1', 'exp1'), ('unit2', 'exp2');
            CREATE TABLE experiment_worker_assignments_history (experiment TEXT NOT NULL);
            INSERT INTO experiment_worker_assignments_history VALUES ('exp1'), ('exp2');
            CREATE TABLE logs (
                experiment TEXT NOT NULL,
                message TEXT NOT NULL,
                FOREIGN KEY (experiment) REFERENCES experiments (experiment) ON DELETE CASCADE
            );
            INSERT INTO experiments (experiment, created_at) VALUES ('exp1', '2026-01-01T00:00:00Z');
            INSERT INTO logs (experiment, message) VALUES ('exp1', 'hello');
            """
        )

    monkeypatch.setattr(web_db, "get_app_database_path", lambda: db_path)
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    stop = Mock()
    monkeypatch.setattr(tasks.kill_jobs_task, "call_local", stop)
    removed = [
        "pioreactor/unit1/exp1/bioreactor/current_volume_ml",
        "pioreactor/unit2/exp1/camera/latest_still",
        "pioreactor/unit1/$experiment/assignment",
    ]
    preserved = ["pioreactor/unit2/$experiment/assignment", "pioreactor/unit1/exp2/od_blank/means"]
    for topic in removed + preserved:
        pubsub.publish(topic, b"retained", retain=True)
    with temporary_config_change(config, "storage", "persistent_cache", str(tmp_path / "cache.sqlite")):
        with pytest.raises(ValueError, match="not found"):
            tasks.delete_experiment_task.call_local("exp1", "2025-01-01T00:00:00Z", [])
        stop.assert_not_called()
        assert pubsub.subscribe(removed[0], timeout=1) is not None
        result = tasks.delete_experiment_task.call_local("exp1", "2026-01-01T00:00:00Z", [])

    stop.assert_called_once_with(experiment="exp1")
    assert pubsub.subscribe(removed, timeout=0.25) is None
    for topic in preserved:
        assert pubsub.subscribe(topic, timeout=1) is not None
    assert result["result"] is True
    assert result["experiment"] == "exp1"
    assert result["msg"] == "Deleted experiment"
    assert result["database_space"]["reclaimable_bytes"] >= 0

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experiments WHERE experiment='exp1'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 0
        assert conn.execute("SELECT experiment FROM experiment_worker_assignments_history").fetchall() == [
            ("exp2",)
        ]


@pytest.mark.parametrize("units", [[], ["leader"], ["leader", "unit1", "unit2"]])
@pytest.mark.parametrize("stop_fails", [False, True])
def test_delete_experiment_through_huey(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, units: list[str], stop_fails: bool
) -> None:
    db_path = tmp_path / "app.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE experiments (experiment TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        conn.execute("CREATE TABLE experiment_worker_assignments (pioreactor_unit TEXT, experiment TEXT)")
        conn.execute("CREATE TABLE experiment_worker_assignments_history (experiment TEXT NOT NULL)")
        conn.execute("INSERT INTO experiments VALUES ('exp1', '2026-01-01T00:00:00Z')")

    monkeypatch.setattr(web_db, "get_app_database_path", lambda: db_path)
    monkeypatch.setattr(tasks, "delete_camera_stills_for_experiment", Mock())
    monkeypatch.setattr(tasks, "clear_experiment_caches", Mock())
    monkeypatch.setattr(tasks, "prune_retained_messages", Mock())
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "leader")
    monkeypatch.setattr(tasks.huey, "_immediate", False)
    monkeypatch.setattr(tasks.huey, "storage", SqliteStorage(tasks.huey.name, filename=tmp_path / "huey.db"))
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: unit)
    events: list[str] = []

    stop = Mock(side_effect=OSError("stop failed") if stop_fails else None)
    monkeypatch.setattr(tasks.kill_jobs_task, "call_local", stop)

    def cleanup_request(address: str, endpoint: str, **kwargs: Any) -> Response:
        assert endpoint == "/unit_api/cluster/experiments/exp1"
        assert kwargs["json"] == {"leader": "leader", "created_at": "2026-01-01T00:00:00Z"}
        events.append(f"replica:{address}")
        if address == "unit1":
            raise tasks.HTTPException("offline")
        return _response(200, {"result": True})

    post = Mock()
    monkeypatch.setattr(pubsub, "post_into", post)
    monkeypatch.setattr(pubsub, "delete_from", cleanup_request)

    result = tasks.delete_experiment_task("exp1", "2026-01-01T00:00:00Z", units)
    deletion = tasks.huey.dequeue()
    assert deletion is not None
    tasks.huey.execute(deletion)
    payload = result.get(blocking=True, timeout=0.1)
    assert payload["experiment"] == "exp1"
    assert payload["result"] is True
    assert events == []
    stop.assert_called_once_with(experiment="exp1")
    assert "stop_failures" not in payload
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0

    workers = [unit for unit in units if unit != "leader"]
    for _ in workers:
        request = tasks.huey.dequeue()
        assert request is not None
        assert request.retries == 0
        tasks.huey.execute(request)
    assert sorted(events) == [f"replica:{unit}" for unit in sorted(workers)]
    post.assert_not_called()
    assert tasks.huey.dequeue() is None


def test_delayed_result_polling_backs_off_from_short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = _response(202, {"result_url_path": "/unit_api/task_results/abc"})
    responses = [pending] * 5 + [
        _response(200, {"task_id": "abc", "status": "succeeded", "result": {"ok": True}})
    ]
    sleeps: list[float] = []

    monkeypatch.setattr(pubsub, "get_from", lambda *args, **kwargs: responses.pop(0))
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "http://unit.local")
    monkeypatch.setattr(tasks, "sleep", sleeps.append)

    _, result = tasks._request_unit("GET", "unit1", "/unit_api/do")

    assert result["ok"] is True
    assert sleeps == [0.05, 0.1, 0.2, 0.25]


def test_get_from_unit_retries_until_result(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate two pending responses followed by a completed task.
    responses = [
        _response(202, {"result_url_path": "/unit_api/task_results/abc"}),
        _response(202, {"result_url_path": "/unit_api/task_results/abc"}),
        _response(200, {"task_id": "abc", "status": "succeeded", "result": {"ok": True}}),
    ]
    events: list[str] = []

    # Each request pops the next response in sequence.
    def fake_get_from(
        address: str, endpoint: str, json: dict | None = None, timeout: float = 5.0, **_kwargs: Any
    ) -> Response:
        events.append("get")
        return responses.pop(0)

    monkeypatch.setattr(pubsub, "get_from", fake_get_from)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "http://unit.local")
    # Avoid test delays from retry sleeps.
    monkeypatch.setattr(tasks, "sleep", lambda _: events.append("sleep"))

    unit, result = tasks._request_unit("GET", "unit1", "/unit_api/do", max_attempts=2)

    assert unit == "unit1"
    assert result == {"ok": True, "unit": "unit1", "value": {"ok": True}}
    assert responses == []
    assert events == ["get", "get", "sleep", "get"]


def test_get_from_unit_uses_timeout_for_delayed_task_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    timeouts: list[float] = []
    pending = _response(202, {"task_id": "abc", "result_url_path": "/unit_api/task_results/abc"})

    def poll(*args: Any, timeout: float, **kwargs: Any) -> Response:
        timeouts.append(timeout)
        clock[0] += min(0.75, timeout)
        return pending

    def advance(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(tasks, "monotonic", lambda: clock[0])
    monkeypatch.setattr(tasks, "sleep", advance)
    monkeypatch.setattr(tasks, "get_from_unit", poll)

    _, result = tasks._process_delayed_json_response(
        "unit1", "unit.local", pending, max_attempts=None, timeout=1
    )

    assert timeouts == pytest.approx([1, 0.2])
    assert clock[0] == 1
    assert result["error"]["kind"] == "task_timeout"
    assert result["operation"]["task_id"] == "abc"


@pytest.mark.parametrize("status", [None, 502, 503, 504])
def test_transient_poll_failure_retries_only_result_get(
    monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    path = "/unit_api/task_results/abc"
    requests: list[tuple[str, str]] = []

    def request(method: str, url: str, **kwargs: Any) -> Response:
        requests.append((method, urlparse(url).path))
        if len(requests) == 1:
            return _response(202, {"result_url_path": path})
        if len(requests) == 2:
            if status is None:
                raise HTTPException("connection reset")
            return _response(status, {})
        return _response(200, {"task_id": "abc", "status": "succeeded", "result": "done"})

    monkeypatch.setattr("pioreactor.mureq.request", request)
    _, result = tasks._request_unit("POST", "unit1", "/unit_api/do")
    assert result["value"] == "done"
    assert requests == [("POST", "/unit_api/do"), ("GET", path), ("GET", path)]


@pytest.mark.parametrize("cause", [socket.gaierror(), TimeoutError()])
def test_local_connection_message(monkeypatch: pytest.MonkeyPatch, cause: OSError) -> None:
    def fail(*args: Any, **kwargs: Any) -> Response:
        raise HTTPException("connection failed") from cause

    monkeypatch.setattr(tasks, "_send_to_unit", fail)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "unit1.local")
    _, result = tasks._request_unit("GET", "unit1", "/unit_api/health")
    message = result["error"]["message"]
    assert "unit1.local" in message and "[cluster.addresses]" in message
    assert ("could not resolve" in message) == isinstance(cause, socket.gaierror)


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
@pytest.mark.parametrize("poll_failure", ["pending", "connection", "http", "missing", "decode"])
def test_interrupted_polling_preserves_operation_without_resubmission(
    monkeypatch: pytest.MonkeyPatch, method: str, poll_failure: str
) -> None:
    requests: list[tuple[str, str]] = []
    operation = {"task_id": "abc", "result_url_path": "/unit_api/task_results/abc"}

    def fake_request(request_method: str, url: str, **_kwargs: Any) -> Response:
        path = urlparse(url).path
        requests.append((request_method, path))
        if path == "/unit_api/do":
            return _response(202, operation)
        if poll_failure == "connection":
            raise HTTPException("Lost polling response")
        if poll_failure == "http":
            return _response(503, {"error": "Unavailable", "status": 503})
        if poll_failure == "missing":
            return _response(404, {})
        if poll_failure == "decode":
            return Response(url, 200, HTTPMessage(), b"not json")
        # Older responses may omit task_id; retain it from acceptance.
        return _response(202, {"result_url_path": operation["result_url_path"]})

    monkeypatch.setattr("pioreactor.mureq.request", fake_request)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "unit.local")
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    unit, result = tasks._request_unit(
        method, "unit1", "/unit_api/do", max_attempts=1 if poll_failure == "pending" else None
    )

    assert unit == "unit1"
    assert result["ok"] is False
    assert result["retryable"] is False
    assert result["outcome"] == "unknown"
    assert result["recovery_action"] == "poll_task"
    assert result["operation"] == {"unit": "unit1", **operation}
    assert "do not resubmit" in result["error"]["remediation"]
    polls = 2 if poll_failure in ("connection", "http") else 1
    assert requests == [(method, "/unit_api/do")] + [("GET", operation["result_url_path"])] * polls

    # The aggregate must retain the handle and recovery advice for clients.
    assert tasks._reduce_multicast_results([unit], False, [(unit, result)])[unit] == result


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
@pytest.mark.parametrize("failure", ["connection", "http", "decode"])
def test_ambiguous_initial_response_does_not_invite_repeating_mutations(
    monkeypatch: pytest.MonkeyPatch, method: str, failure: str
) -> None:
    requests: list[str] = []

    def fake_request(request_method: str, url: str, **_kwargs: Any) -> Response:
        requests.append(request_method)
        if failure == "connection":
            raise HTTPException("Response lost after acceptance")
        if failure == "http":
            return _response(500, {"error": "Internal error", "status": 500})
        return Response(url, 200, HTTPMessage(), b"not json")

    monkeypatch.setattr("pioreactor.mureq.request", fake_request)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "unit.local")

    _, result = tasks._request_unit(method, "unit1", "/unit_api/do")

    assert result["retryable"] is (method == "GET" and failure != "decode")
    if method != "GET":
        assert result["outcome"] == "unknown"
        assert result["recovery_action"] == "check_state"
        assert "operation" not in result
        assert "do not resubmit" in result["error"]["remediation"]
    assert requests == [method]


def test_incomplete_task_response_does_not_invite_resubmission() -> None:
    payload = {"task_id": "abc", "status": "running", "result_url_path": "/unit_api/task_results/abc"}
    _, result = tasks._process_json_response("unit1", _response(200, payload), payload)
    assert result["retryable"] is False
    assert result["outcome"] == "unknown"
    assert result["recovery_action"] == "poll_task"
    assert result["operation"]["task_id"] == "abc"


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_request_unit_follows_delayed_result_for_every_mutation(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    requests: list[tuple[str, str]] = []
    responses = {
        "/unit_api/do": _response(202, {"result_url_path": "/unit_api/task_results/abc"}),
        "/unit_api/task_results/abc": _response(
            200, {"task_id": "abc", "status": "succeeded", "result": {"done": True}}
        ),
    }

    def fake_request(request_method: str, url: str, **_kwargs: Any) -> Response:
        path = urlparse(url).path
        requests.append((request_method, path))
        return responses[path]

    monkeypatch.setattr("pioreactor.mureq.request", fake_request)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "unit.local")
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    unit, result = tasks._request_unit(method, "unit1", "/unit_api/do")

    assert result == {"ok": True, "unit": "unit1", "value": {"done": True}}
    assert requests == [(method, "/unit_api/do"), ("GET", "/unit_api/task_results/abc")]


def test_request_unit_treats_an_empty_body_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.mureq.request",
        lambda *_args, **_kwargs: Response("http://unit.local", 204, HTTPMessage(), b""),
    )
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "unit.local")

    assert tasks._request_unit("POST", "unit1", "/unit_api/do") == (
        "unit1",
        {"ok": True, "unit": "unit1", "value": None},
    )


def test_get_from_unit_returns_failed_task_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [
        _response(202, {"result_url_path": "/unit_api/task_results/abc"}),
        _response(
            200,
            {
                "task_id": "abc",
                "status": "failed",
                "error": "No such command.",
                "cause": "Huey task failed with an exception.",
            },
        ),
    ]

    def fake_get_from(
        address: str, endpoint: str, json: dict | None = None, timeout: float = 5.0, **_kwargs: Any
    ) -> Response:
        return responses.pop(0)

    monkeypatch.setattr(pubsub, "get_from", fake_get_from)
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "http://unit.local")
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    unit, result = tasks._request_unit("GET", "unit1", "/unit_api/do", max_attempts=2)

    assert unit == "unit1"
    assert result == {
        "ok": False,
        "unit": "unit1",
        "error": {
            "kind": "task_failed",
            "message": "No such command.",
            "cause": "Huey task failed with an exception.",
        },
        "status_code": 200,
        "retryable": False,
    }


def test_fanout_success_strips_generic_success_status() -> None:
    assert tasks.fanout_success(
        "unit1",
        {"status": "success", "clock_time": "2026-05-30T02:44:50.585Z"},
    ) == {
        "ok": True,
        "unit": "unit1",
        "value": {"clock_time": "2026-05-30T02:44:50.585Z"},
    }
    assert tasks.fanout_success("unit1", {"status": "success"}) == {
        "ok": True,
        "unit": "unit1",
        "value": {},
    }


def test_check_model_hardware_skips_non_v1_hat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hardware, "hardware_version_info", (2, 0))
    monkeypatch.setattr(
        hardware,
        "get_adc_addresses_for_model",
        lambda *_args: (_ for _ in ()).throw(AssertionError("should not inspect ADCs")),
    )

    assert tasks.check_model_hardware.call_local("pioreactor_20ml", "1.5") == {
        "status": "skipped",
        "reason": "hardware check only applies to HAT v1.x",
    }


def test_repair_system_repairs_permissions_then_checks_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rate_limit("repair-system")
    calls: list[list[str]] = []

    class DummyResult:
        def __init__(self, stdout: str) -> None:
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_run(command: list[str], **_kwargs: object) -> DummyResult:
        calls.append(command)
        if command == [tasks.PIO_EXECUTABLE, "status", "--json"]:
            return DummyResult('{"status":"WARN","checks":[]}')
        return DummyResult("ok")

    monkeypatch.setattr(tasks, "run", fake_run)

    result = tasks.repair_system.call_local()

    assert calls == [
        [tasks.PIO_EXECUTABLE, "repair"],
        [tasks.PIO_EXECUTABLE, "status", "--json"],
    ]
    assert result["success"] is True
    assert result["repair"]["stdout"] == "ok"
    assert result["status"]["stdout"] == '{"status":"WARN","checks":[]}'
    assert result["status"]["payload"] == {"status": "WARN", "checks": []}


def test_repair_system_logs_failed_repair_command(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rate_limit("repair-system")
    warnings: list[tuple[str, tuple[object, ...]]] = []

    class DummyLogger:
        def debug(self, *_args: object, **_kwargs: object) -> None:
            pass

        def warning(self, message: str, *args: object, **_kwargs: object) -> None:
            warnings.append((message, args))

    class DummyResult:
        def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(command: list[str], **_kwargs: object) -> DummyResult:
        if command == [tasks.PIO_EXECUTABLE, "repair"]:
            return DummyResult(1, "fixed one thing", "permission denied")
        return DummyResult(0, '{"status":"OK","checks":[]}', "")

    monkeypatch.setattr(tasks, "logger", DummyLogger())
    monkeypatch.setattr(tasks, "run", fake_run)

    result = tasks.repair_system.call_local()

    assert result["success"] is False
    assert warnings == [
        (
            "System repair command failed with return code %s. stdout: %s stderr: %s",
            (1, "fixed one thing", "permission denied"),
        )
    ]


class _RC:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode


def test_update_clock_sets_date_then_persists_fake_hwclock(monkeypatch: pytest.MonkeyPatch) -> None:
    """On success, update_clock sets the date and immediately persists it."""
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> _RC:
        calls.append(command)
        return _RC(0)

    monkeypatch.setattr(tasks, "run", fake_run)

    assert tasks.update_clock.call_local("2025-01-31T12:34:56Z") is True
    assert calls == [
        ["sudo", "date", "-s", "2025-01-31T12:34:56Z"],
        ["sudo", "systemctl", "start", "fake-hwclock-save.service"],
    ]


def test_update_clock_reports_date_failure_without_persisting(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> _RC:
        calls.append(command)
        return _RC(1)

    monkeypatch.setattr(tasks, "run", fake_run)

    queued = client.post("/unit_api/system/utc_clock", json={"utc_clock_time": "2025-01-31T12:34:56Z"})
    assert queued.status_code == 202
    result = client.get(queued.get_json()["result_url_path"]).get_json()
    assert result["status"] == "failed"
    assert "system clock" in result["error"]
    assert calls == [["sudo", "date", "-s", "2025-01-31T12:34:56Z"]]


def test_update_clock_persist_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing fake-hwclock save (e.g. unit absent) must not fail the clock update."""
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)

    def fake_run(command: list[str], **_kwargs: object) -> _RC:
        return _RC(0 if command[:2] == ["sudo", "date"] else 1)

    monkeypatch.setattr(tasks, "run", fake_run)

    assert tasks.update_clock.call_local("2025-01-31T12:34:56Z") is True


def test_worker_clock_sync_reports_chronyd_error_and_restarts_service(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)
    monkeypatch.setattr("pioreactor.web.unit_api.HOSTNAME", "worker")
    monkeypatch.setattr("pioreactor.web.unit_api.get_leader_hostname", lambda: "leader")
    calls: list[list[str]] = []

    def check_call(cmd: list[str]) -> None:
        calls.append(cmd)
        if "chronyd" in cmd:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(tasks, "check_call", check_call)
    queued = client.post("/unit_api/system/utc_clock")
    assert queued.status_code == 202
    result = client.get(queued.get_json()["result_url_path"]).get_json()
    assert result["status"] == "failed"
    assert "chronyd" in result["error"]
    assert calls[-1] == ["sudo", "systemctl", "start", "chrony"]


@pytest.mark.parametrize("date_exit_code, expected_http", [(1, 502), (0, 202)])
def test_cluster_clock_syncs_workers_only_after_leader_clock_is_set(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, date_exit_code: int, expected_http: int
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)
    monkeypatch.setattr("pioreactor.web.api.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr("pioreactor.web.api.get_all_workers", lambda: ["leader", "worker"])
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: unit)
    events: list[str] = []

    def run(cmd: list[str]) -> _RC:
        events.append(cmd[1])
        return _RC(date_exit_code if cmd[1] == "date" else 0)

    def request_clock(address: str, endpoint: str, **kwargs: Any) -> Response:
        events.append(address)
        return _response(202, {"result_url_path": "/unit_api/task_results/clock"})

    monkeypatch.setattr(tasks, "run", run)
    monkeypatch.setattr(pubsub, "post_into", request_clock)
    monkeypatch.setattr(
        pubsub,
        "get_from",
        lambda *args, **kwargs: _response(200, {"task_id": "clock", "status": "succeeded", "result": True}),
    )
    response = client.post("/api/system/utc_clock", json={"utc_clock_time": "2025-01-31T12:34:56Z"})
    assert response.status_code == expected_http
    if date_exit_code:
        assert events == ["date"]
        assert "leader clock" in response.get_json()["error"]
    else:
        payload = client.get(response.get_json()["result_url_path"]).get_json()
        assert payload["result"]["worker"]["ok"]
        assert events == ["date", "systemctl", "worker"]


def test_check_model_hardware_runs_for_v1_hat_regardless_of_model_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hardware, "hardware_version_info", (1, 2))
    monkeypatch.setattr(hardware, "get_adc_addresses_for_model", lambda *_args: {0x48})
    monkeypatch.setattr(hardware, "is_i2c_device_present", lambda address: address == 0x48)

    assert tasks.check_model_hardware.call_local("pioreactor_20ml", "1.1") == {"status": "ok"}


def test_reduce_multicast_results_handles_partial_failures() -> None:
    units = ["unit1", "unit2", "unit3"]
    ordered_results = [
        ("unit1", tasks.fanout_success("unit1", {"ok": True})),
        RuntimeError("boom"),
        None,
    ]

    output = tasks.reduce_multicast_results.call_local(units, False, ordered_results, child_task_ids=[])
    helper_output = tasks._reduce_multicast_results(units, False, ordered_results)

    assert output == {
        "unit1": {"ok": True, "unit": "unit1", "value": {"ok": True}},
        "unit2": {
            "ok": False,
            "unit": "unit2",
            "error": {
                "kind": "task_exception",
                "message": "boom",
                "remediation": "The operation may still complete. Check unit state before taking further action; do not resubmit it.",
            },
            "status_code": None,
            "retryable": False,
            "outcome": "unknown",
            "recovery_action": "check_state",
        },
        "unit3": {
            "ok": False,
            "unit": "unit3",
            "error": {
                "kind": "missing_result",
                "message": "No result returned for unit.",
                "remediation": "The operation may still complete. Check unit state before taking further action; do not resubmit it.",
            },
            "status_code": None,
            "retryable": False,
            "outcome": "unknown",
            "recovery_action": "check_state",
        },
    }
    assert helper_output == output


def test_reduce_multicast_results_sorts_when_requested() -> None:
    units = ["unit2", "unit1"]
    ordered_results = [
        ("unit2", tasks.fanout_success("unit2", {"value": 2})),
        ("unit1", tasks.fanout_success("unit1", {"value": 1})),
    ]

    output = tasks.reduce_multicast_results.call_local(units, True, ordered_results, child_task_ids=[])

    assert list(output.keys()) == ["unit1", "unit2"]


def test_multicast_chord_deletes_child_results_and_preserves_callback_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", False)
    monkeypatch.setattr(
        tasks.huey,
        "storage",
        SqliteStorage(tasks.huey.name, filename=tmp_path / "huey.db"),
    )
    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: f"http://{unit}.local")
    monkeypatch.setattr(
        pubsub,
        "get_from",
        lambda address, endpoint, json=None, timeout=5.0, **_kwargs: _response(
            200, {"address": address, "endpoint": endpoint}
        ),
    )

    chord_result = tasks.multicast("GET", "/unit_api/test", ["unit1", "unit2"])
    child_task_ids = [child_result.id for child_result in chord_result.results]

    for _ in child_task_ids:
        child_task = tasks.huey.dequeue()
        assert child_task is not None
        tasks.huey.execute(child_task)

    assert all(tasks.huey.storage.has_data_for_key(task_id) for task_id in child_task_ids)

    callback_task = tasks.huey.dequeue()
    assert callback_task is not None
    tasks.huey.execute(callback_task)

    assert tasks.huey.dequeue() is None
    assert all(not tasks.huey.storage.has_data_for_key(task_id) for task_id in child_task_ids)
    assert tasks.huey.storage.has_data_for_key(chord_result.callback.id)

    expected = {
        "unit1": {
            "ok": True,
            "unit": "unit1",
            "value": {"address": "http://unit1.local", "endpoint": "/unit_api/test"},
        },
        "unit2": {
            "ok": True,
            "unit": "unit2",
            "value": {"address": "http://unit2.local", "endpoint": "/unit_api/test"},
        },
    }
    assert chord_result.get(preserve=True) == expected
    chord_result.reset()
    assert chord_result.get(preserve=True) == expected


@pytest.mark.parametrize("skipped", [False, True])
def test_multicast_chord_reports_failed_and_skipped_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skipped: bool,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", False)
    monkeypatch.setattr(tasks.huey, "storage", SqliteStorage(tasks.huey.name, filename=tmp_path / "huey.db"))

    def request_unit(method: str, unit: str, *args: Any, **kwargs: Any) -> tuple[str, Any]:
        if unit == "unit2":
            raise RuntimeError("boom")
        return unit, tasks.fanout_success(unit, {"value": 1})

    monkeypatch.setattr(tasks, "_request_unit", request_unit)
    result = tasks.multicast("GET", "/unit_api/test", ["unit1", "unit2"])
    if skipped:
        tasks.huey.revoke_by_id(list(result.results)[1].id)

    for _ in result.results:
        child_task = tasks.huey.dequeue()
        assert child_task is not None
        tasks.huey.execute(child_task)

    callback_task = tasks.huey.dequeue()
    assert callback_task is not None
    tasks.huey.execute(callback_task)

    output = result.get()
    assert output["unit1"] == tasks.fanout_success("unit1", {"value": 1})
    assert output["unit2"]["retryable"] is False
    assert output["unit2"]["error"]["kind"] == ("task_skipped" if skipped else "task_exception")
    if not skipped:
        assert output["unit2"]["outcome"] == "unknown"
        assert output["unit2"]["recovery_action"] == "check_state"


def test_multicast_get_uncached_allows_headroom_for_aggregate_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class DummyResult:
        def get(self, blocking: bool, timeout: float, max_delay: float) -> dict[str, Any]:
            captured["blocking"] = blocking
            captured["timeout"] = timeout
            return {
                "unit1": {
                    "ok": False,
                    "unit": "unit1",
                    "error": {"kind": "missing_result", "message": "No result returned for unit."},
                    "status_code": None,
                    "retryable": True,
                }
            }

    monkeypatch.setattr(tasks, "_enqueue_multicast_chord", lambda *args, **kwargs: DummyResult())

    output = tasks._multicast_get_uncached("/unit_api/calibration_protocols", ["unit1"], timeout=5.0)

    assert output == {
        "unit1": {
            "ok": False,
            "unit": "unit1",
            "error": {"kind": "missing_result", "message": "No result returned for unit."},
            "status_code": None,
            "retryable": True,
        }
    }
    assert captured == {"blocking": True, "timeout": 6.0}


def test_multicast_get_uncached_falls_back_to_child_results_when_callback_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ReadyChildResult:
        def __init__(self, value: Any) -> None:
            self.value = value

        def get(self, blocking: bool = False, preserve: bool = False) -> Any:
            return self.value

    class PendingChildResult:
        def get(self, blocking: bool = False, preserve: bool = False) -> Any:
            return None

    class DummyResult:
        def __init__(self) -> None:
            self.results = [
                ReadyChildResult(("unit1", tasks.fanout_success("unit1", {"ok": True}))),
                PendingChildResult(),
            ]

        def get(self, blocking: bool, timeout: float, max_delay: float) -> dict[str, Any]:
            raise tasks.ResultTimeout("timed out waiting for result.")

    monkeypatch.setattr(tasks, "_enqueue_multicast_chord", lambda *args, **kwargs: DummyResult())

    output = tasks._multicast_get_uncached("/unit_api/calibration_protocols", ["unit1", "unit2"])

    assert output == {
        "unit1": {"ok": True, "unit": "unit1", "value": {"ok": True}},
        "unit2": {
            "ok": False,
            "unit": "unit2",
            "error": {
                "kind": "missing_result",
                "message": "No result returned for unit.",
                "remediation": "The operation may still complete. Check unit state before taking further action; do not resubmit it.",
            },
            "status_code": None,
            "retryable": False,
            "outcome": "unknown",
            "recovery_action": "check_state",
        },
    }


def test_export_experiment_data_task_cleans_partial_artifacts_and_returns_filename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_path = tmp_path / "export.zip"
    stale_csv = tmp_path / "old.csv"
    stale_tmp = tmp_path / ".old.zip.tmp"
    stale_csv.write_text("old", encoding="utf-8")
    stale_tmp.write_text("old", encoding="utf-8")

    def fake_export_experiment_data(
        experiment: str,
        dataset_names: list[str],
        output: str,
        start_time: str | None = None,
        end_time: str | None = None,
        partition_by_unit: bool = False,
    ) -> None:
        assert experiment == "exp1"
        output_path.write_text("zip", encoding="utf-8")

    monkeypatch.setattr(
        "pioreactor.actions.leader.export_experiment_data.export_experiment_data",
        fake_export_experiment_data,
    )

    result = tasks.export_experiment_data_task.call_local(
        "exp1",
        ["od_readings"],
        output_path.as_posix(),
    )

    assert result == {"result": True, "filename": "export.zip", "msg": "Finished"}
    assert not stale_csv.exists()
    assert not stale_tmp.exists()
    assert output_path.exists()


def test_export_experiment_data_task_logs_export_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_path = tmp_path / "export.zip"
    logged_errors: list[tuple[str, bool]] = []

    class FakeLogger:
        def debug(self, *_args: object, **_kwargs: object) -> None:
            pass

        def error(self, message: str, *args: object, **kwargs: object) -> None:
            logged_errors.append((message, bool(kwargs.get("exc_info"))))

    def fake_export_experiment_data(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(tasks, "logger", FakeLogger())
    monkeypatch.setattr(
        "pioreactor.actions.leader.export_experiment_data.export_experiment_data",
        fake_export_experiment_data,
    )

    with pytest.raises(RuntimeError, match="database is locked"):
        tasks.export_experiment_data_task.call_local(
            "exp1",
            ["od_readings"],
            output_path.as_posix(),
        )

    assert logged_errors == [("Exporting experiment data failed: database is locked", True)]


def test_mount_usb_task_mounts_selected_partition(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    partition = tasks.usb_utils.UsbPartition(
        device="/dev/sda1",
        parent_device="/dev/sda",
        label="PIOREACTOR",
        uuid="7A2B-91FE",
        fstype="exfat",
        size_bytes=1000,
        mountpoints=(),
        removable=True,
    )
    mountpoint = tmp_path / "usb-7A2B-91FE"

    monkeypatch.setattr(tasks.usb_utils, "choose_usb_partition", lambda device=None: partition)
    monkeypatch.setattr(tasks.usb_utils, "mount_usb_partition", lambda _partition: mountpoint)
    monkeypatch.setattr(tasks.whoami, "is_testing_env", lambda: False)

    result = tasks.mount_usb_task.call_local("/dev/sda1")

    assert result == {
        "result": True,
        "device": "/dev/sda1",
        "display_name": "PIOREACTOR",
        "mountpoint": mountpoint.as_posix(),
        "msg": "Mounted",
    }


def test_export_experiment_data_to_usb_task_writes_final_output_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    export_dir = tmp_path / "pioreactor" / "exports"

    def fake_export_experiment_data(
        experiment: str,
        dataset_names: list[str],
        output: str,
        start_time: str | None = None,
        end_time: str | None = None,
        partition_by_unit: bool = False,
    ) -> None:
        assert experiment == "exp1"
        assert output == (export_dir / "export.zip").as_posix()
        Path(output).write_text("zip", encoding="utf-8")

    monkeypatch.setattr(tasks.usb_utils, "get_usb_export_directory", lambda: export_dir)
    monkeypatch.setattr(
        "pioreactor.actions.leader.export_experiment_data.export_experiment_data",
        fake_export_experiment_data,
    )

    result = tasks.export_experiment_data_to_usb_task.call_local(
        "exp1",
        ["od_readings"],
        "export.zip",
    )

    assert result == {
        "result": True,
        "filename": "export.zip",
        "path": (export_dir / "export.zip").as_posix(),
        "msg": "Finished",
    }
    assert (export_dir / "export.zip").read_text(encoding="utf-8") == "zip"
    assert not (export_dir / ".export.zip.tmp.zip").exists()


def test_install_plugin_from_usb_task_installs_resolved_wheel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_rate_limit("plugins")
    installed: dict[str, str | None] = {}
    wheel = tmp_path / "pioreactor_demo-1.2.3-py3-none-any.whl"
    wheel.write_text("wheel", encoding="utf-8")

    def fake_install_plugin(name: str, source: str | None = None) -> None:
        installed["name"] = name
        installed["source"] = source

    monkeypatch.setattr(tasks.usb_utils, "resolve_usb_plugin_artifact", lambda _filepath: wheel)
    monkeypatch.setattr("pioreactor.plugin_management.install_plugin.install_plugin", fake_install_plugin)

    assert tasks.install_plugin_from_usb_task.call_local(wheel.as_posix()) is True
    assert installed == {"name": "pioreactor-demo", "source": wheel.as_posix()}
    _clear_rate_limit("plugins")


def test_install_plugin_from_usb_task_copies_resolved_python_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_rate_limit("plugins")
    source = tmp_path / "dropin_plugin.py"
    source.write_text("__plugin_name__ = 'Drop In'\n", encoding="utf-8")
    dot_pioreactor = tmp_path / "dot_pioreactor"
    monkeypatch.setenv("DOT_PIOREACTOR", dot_pioreactor.as_posix())
    monkeypatch.setattr(tasks.usb_utils, "resolve_usb_plugin_artifact", lambda _filepath: source)

    assert tasks.install_plugin_from_usb_task.call_local(source.as_posix()) is True
    assert (dot_pioreactor / "plugins" / "dropin_plugin.py").read_text(
        encoding="utf-8"
    ) == "__plugin_name__ = 'Drop In'\n"
    _clear_rate_limit("plugins")


def test_install_plugin_from_leader_usb_on_worker_copies_python_file_to_tmp_then_posts_filename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "dropin_plugin.py"
    source.write_text("plugin", encoding="utf-8")
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"task": "installed"}

    def fake_cp_file_across_cluster(unit: str, localpath: str, remotepath: str, timeout: int) -> None:
        captured["copy"] = (unit, localpath, remotepath, timeout)

    def fake_post_into(
        address: str, endpoint: str, json: dict[str, str], timeout: int, headers: dict[str, str], body: None
    ) -> FakeResponse:
        captured["post"] = (address, endpoint, json, timeout)
        captured["headers"] = headers
        return FakeResponse()

    monkeypatch.setattr(tasks.usb_utils, "resolve_usb_plugin_artifact", lambda _filepath: source)
    monkeypatch.setattr(tasks, "cp_file_across_cluster", fake_cp_file_across_cluster)
    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(pubsub, "post_into", fake_post_into)

    result = tasks._install_plugin_from_leader_usb_on_worker("worker1", source.as_posix())

    assert captured["copy"] == ("worker1", source.as_posix(), "/tmp/dropin_plugin.py", 60)
    assert captured["headers"] == {"X-Pioreactor-Target": "worker1"}
    assert captured["post"] == (
        "worker1.local",
        "/unit_api/plugins/install-python-file-from-leader-copy",
        {"filename": "dropin_plugin.py"},
        60,
    )
    assert result == {
        "success": True,
        "unit": "worker1",
        "plugin": "dropin_plugin",
        "source": "/tmp/dropin_plugin.py",
        "install_response": {"task": "installed"},
    }


def test_install_plugin_from_leader_usb_across_units_runs_units_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_lock("plugins-lock")
    _clear_lock("usb-lock")
    calls: list[tuple[str, str]] = []

    def fake_install_plugin_from_usb(filepath: str) -> bool:
        calls.append(("leader", filepath))
        return True

    def fake_install_plugin_from_leader_usb_on_worker(unit: str, filepath: str) -> dict[str, str | bool]:
        calls.append((unit, filepath))
        return {
            "success": True,
            "unit": unit,
            "plugin": "pioreactor-demo",
            "source": "/tmp/pioreactor_demo-1.2.3-py3-none-any.whl",
        }

    monkeypatch.setattr(tasks, "_install_plugin_from_usb", fake_install_plugin_from_usb)
    monkeypatch.setattr(
        tasks,
        "_install_plugin_from_leader_usb_on_worker",
        fake_install_plugin_from_leader_usb_on_worker,
    )

    result = tasks.install_plugin_from_leader_usb_across_units_task.call_local(
        ["leader", "worker1", "worker2"],
        "/run/pioreactor/usb/usb-1/pioreactor_demo-1.2.3-py3-none-any.whl",
        "leader",
    )

    assert calls == [
        ("leader", "/run/pioreactor/usb/usb-1/pioreactor_demo-1.2.3-py3-none-any.whl"),
        ("worker1", "/run/pioreactor/usb/usb-1/pioreactor_demo-1.2.3-py3-none-any.whl"),
        ("worker2", "/run/pioreactor/usb/usb-1/pioreactor_demo-1.2.3-py3-none-any.whl"),
    ]
    assert result == {
        "leader": {"ok": True, "unit": "leader", "value": True},
        "worker1": {
            "ok": True,
            "unit": "worker1",
            "value": {
                "success": True,
                "unit": "worker1",
                "plugin": "pioreactor-demo",
                "source": "/tmp/pioreactor_demo-1.2.3-py3-none-any.whl",
            },
        },
        "worker2": {
            "ok": True,
            "unit": "worker2",
            "value": {
                "success": True,
                "unit": "worker2",
                "plugin": "pioreactor-demo",
                "source": "/tmp/pioreactor_demo-1.2.3-py3-none-any.whl",
            },
        },
    }
    _clear_lock("plugins-lock")
    _clear_lock("usb-lock")


def test_export_disk_space_preflight_rejects_low_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Usage:
        free = 1

    monkeypatch.setattr(tasks.shutil, "disk_usage", lambda _path: Usage())

    with pytest.raises(OSError, match="Not enough free space to export datasets"):
        tasks.require_export_disk_space(tmp_path)


def test_export_disk_space_preflight_allows_minimum_working_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Usage:
        free = tasks.MINIMUM_EXPORT_FREE_BYTES

    monkeypatch.setattr(tasks.shutil, "disk_usage", lambda _path: Usage())

    tasks.require_export_disk_space(tmp_path)


def test_power_actions_share_rate_limit_bucket() -> None:
    _clear_rate_limit("power-actions")

    assert tasks.reboot.call_local() is True

    with pytest.raises(RateLimitExceeded):
        tasks.shutdown.call_local()

    _clear_rate_limit("power-actions")


def test_write_config_and_sync_is_rate_limited(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _clear_rate_limit("config-sync")

    class FakeCompletedProcess:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(tasks, "run", lambda *args, **kwargs: FakeCompletedProcess())

    config_path = tmp_path / "config.ini"

    assert tasks.write_config_and_sync.call_local(str(config_path), "[ui]\n", "unit1") == (True, "")

    with pytest.raises(RateLimitExceeded):
        tasks.write_config_and_sync.call_local(str(config_path), "[ui]\n", "unit1")

    _clear_rate_limit("config-sync")


def test_pio_run_returns_structured_success_when_process_stays_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeProc:
        returncode: int | None = None

        def wait(self, timeout: float) -> None:
            raise TimeoutExpired(cmd="pio run stirring", timeout=timeout)

    monkeypatch.setattr(tasks, "Popen", lambda *args, **kwargs: FakeProc())

    result = tasks.pio_run.call_local("stirring", env={"EXPERIMENT": "exp1"})

    assert result == {"ok": True}


def test_pio_run_returns_success_when_process_exits_zero_during_grace_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeProc:
        returncode = 0

        def wait(self, timeout: float) -> None:
            return None

    monkeypatch.setattr(tasks, "Popen", lambda *args, **kwargs: FakeProc())

    result = tasks.pio_run.call_local("led_intensity", "--A", "50", env={"EXPERIMENT": "exp1"})

    assert result == {"ok": True}


def test_pio_run_fast_fail_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProc:
        returncode = 2

        def wait(self, timeout: float) -> None:
            return None

    monkeypatch.setattr(tasks, "Popen", lambda *args, **kwargs: FakeProc())

    with pytest.raises(RuntimeError, match="Command exited during startup grace window. Exit code 2."):
        tasks.pio_run.call_local("add_alt_media", "--duration", "bad", env={"EXPERIMENT": "exp1"})


def test_update_app_across_cluster_excludes_leader_from_worker_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    monkeypatch.setattr(tasks, "get_workers_in_inventory", lambda: ("leader", "worker1", "worker2"))
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: check_calls.append(cmd))

    class FakeCompletedProcess:
        returncode = 0

    monkeypatch.setattr(tasks, "run", lambda cmd: run_calls.append(cmd) or FakeCompletedProcess())
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    assert tasks.update_app_across_cluster.call_local() is True
    assert check_calls == [
        [tasks.PIO_EXECUTABLE, "update", "app", "--defer-web-restart"],
        ["sudo", "systemctl", "restart", "pioreactor-web.target"],
    ]
    assert run_calls == [
        [tasks.PIOS_EXECUTABLE, "update", "app", "-y", "--units", "worker1", "--units", "worker2"]
    ]


def test_update_app_from_release_archive_across_cluster_skips_worker_phase_without_non_leader_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    check_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    monkeypatch.setattr(tasks, "get_workers_in_inventory", lambda: ("leader",))
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: check_calls.append(cmd))

    class FakeCompletedProcess:
        returncode = 0

    monkeypatch.setattr(tasks, "run", lambda cmd: run_calls.append(cmd) or FakeCompletedProcess())
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    result = tasks.queue_archive_update("/tmp/release_26.4.2.zip", "$broadcast")
    assert result.get()["archive_update"]["units"] == {"leader": "installed"}
    assert check_calls == [
        [
            tasks.PIO_EXECUTABLE,
            "update",
            "app",
            "--source",
            "/tmp/release_26.4.2.zip",
            "--defer-web-restart",
        ],
        ["sudo", "systemctl", "restart", "pioreactor-web.target"],
    ]
    assert run_calls == []


def test_update_app_from_release_archive_across_cluster_updates_only_non_leader_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    check_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    monkeypatch.setattr(tasks, "get_workers_in_inventory", lambda: ("leader", "worker1", "worker2"))
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: check_calls.append(cmd))

    class FakeCompletedProcess:
        returncode = 0

    monkeypatch.setattr(tasks, "run", lambda cmd: run_calls.append(cmd) or FakeCompletedProcess())
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    result = tasks.queue_archive_update("/tmp/release_26.4.2.zip", "$broadcast")
    assert result.get()["archive_update"]["units"] == {
        "leader": "installed",
        "worker1": "submitted",
        "worker2": "submitted",
    }
    assert check_calls == [
        [
            tasks.PIO_EXECUTABLE,
            "update",
            "app",
            "--source",
            "/tmp/release_26.4.2.zip",
            "--defer-web-restart",
        ],
        ["sudo", "systemctl", "restart", "pioreactor-web.target"],
    ]
    # Workers are copied to and updated concurrently, so only each worker's own order is fixed.
    for worker in ("worker1", "worker2"):
        assert [cmd for cmd in run_calls if cmd[-1] == worker] == [
            [
                tasks.PIOS_EXECUTABLE,
                "cp",
                "/tmp/release_26.4.2.zip",
                "/tmp/release_26.4.2.zip",
                "-y",
                "--units",
                worker,
            ],
            [
                tasks.PIOS_EXECUTABLE,
                "update",
                "app",
                "--source",
                "/tmp/release_26.4.2.zip",
                "-y",
                "--units",
                worker,
            ],
        ]
    assert len(run_calls) == 4


@pytest.mark.parametrize(
    "target, failed_commands, expected, terminal_status",
    [
        (
            "$broadcast",
            {("worker1", "cp"), ("worker2", "update")},
            {
                "leader": "installed",
                "worker1": "copy_failed",
                "worker2": "submission_failed",
                "worker3": "submitted",
            },
            "failed",
        ),
        ("worker1", {("worker1", "cp")}, {"worker1": "copy_failed"}, "failed"),
        ("worker2", set(), {"worker2": "submitted"}, "succeeded"),
    ],
)
def test_archive_update_reports_each_target_outcome(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target: str,
    failed_commands: set[tuple[str, str]],
    expected: dict[str, str],
    terminal_status: str,
) -> None:
    from pioreactor.release_archive import ReleaseArchiveManifest

    monkeypatch.setattr(tasks.huey, "_immediate", True)
    archive = tmp_path / "release_26.4.2.zip"
    archive.write_bytes(b"release")
    manifest = ReleaseArchiveManifest(format=1, product="pioreactor", version="26.4.2", files={})
    monkeypatch.setattr("pioreactor.web.api.verify_release_archive", lambda _: manifest)
    monkeypatch.setattr("pioreactor.web.api.tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        tasks, "get_workers_in_inventory", lambda: ("leader", "worker1", "worker2", "worker3")
    )
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: None)
    monkeypatch.setattr(tasks, "sleep", lambda _: None)
    attempted: list[tuple[str, str]] = []

    def run(cmd: list[str]) -> subprocess.CompletedProcess:
        attempt = (cmd[-1], cmd[1])
        attempted.append(attempt)
        return subprocess.CompletedProcess(cmd, 1 if attempt in failed_commands else 0)

    monkeypatch.setattr(tasks, "run", run)
    queued = client.post(
        "/api/system/update_from_archive", json={"release_archive_location": str(archive), "units": target}
    )
    assert queued.status_code == 202
    result = client.get(queued.get_json()["result_url_path"]).get_json()
    assert result["status"] == terminal_status
    assert result["result"] is (terminal_status == "succeeded")
    assert result["units"] == expected
    for unit, outcome in expected.items():
        if outcome == "installed":
            continue
        assert [command for worker, command in attempted if worker == unit] == (
            ["cp"] if outcome == "copy_failed" else ["cp", "update"]
        )
    for unit, _ in failed_commands:
        assert unit in result["error"]


def test_archive_update_result_is_persisted_before_restarting_huey(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", False)
    monkeypatch.setattr(tasks.huey, "storage", SqliteStorage(tasks.huey.name, filename=tmp_path / "huey.db"))
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "get_workers_in_inventory", lambda: ("leader", "worker"))
    monkeypatch.setattr(tasks, "run", lambda cmd: subprocess.CompletedProcess(cmd, 1))
    monkeypatch.setattr(tasks, "sleep", lambda _: None)
    statuses_before_restart: list[dict] = []

    def check_call(cmd: list[str]) -> None:
        if cmd[1:] == ["systemctl", "restart", "pioreactor-web.target"]:
            statuses_before_restart.append(client.get(f"/unit_api/task_results/{result.id}").get_json())

    monkeypatch.setattr(tasks, "check_call", check_call)
    result = tasks.queue_archive_update("/tmp/release.zip", "$broadcast")
    tasks.huey.execute(tasks.huey.dequeue())
    assert statuses_before_restart == []
    tasks.huey.execute(tasks.huey.dequeue())
    (terminal,) = statuses_before_restart
    assert terminal["status"] == "failed"
    assert terminal["units"] == {"leader": "installed", "worker": "copy_failed"}
    assert client.get(f"/unit_api/task_results/{result.id}").get_json() == terminal


def test_update_app_from_usb_release_archive_stages_archive_on_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    check_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    monkeypatch.setattr(tasks, "get_workers_in_inventory", lambda: ("leader", "worker1"))
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: check_calls.append(cmd))

    class FakeCompletedProcess:
        returncode = 0

    monkeypatch.setattr(tasks, "run", lambda cmd: run_calls.append(cmd) or FakeCompletedProcess())
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    result = tasks.queue_archive_update("/run/pioreactor/usb/usb-1/release_26.4.2.zip", "$broadcast")
    assert result.get()["archive_update"]["units"] == {"leader": "installed", "worker1": "submitted"}
    assert check_calls == [
        [
            tasks.PIO_EXECUTABLE,
            "update",
            "app",
            "--source",
            "/run/pioreactor/usb/usb-1/release_26.4.2.zip",
            "--defer-web-restart",
        ],
        ["sudo", "systemctl", "restart", "pioreactor-web.target"],
    ]
    assert run_calls == [
        [
            tasks.PIOS_EXECUTABLE,
            "cp",
            "/run/pioreactor/usb/usb-1/release_26.4.2.zip",
            "/tmp/release_26.4.2.zip",
            "-y",
            "--units",
            "worker1",
        ],
        [
            tasks.PIOS_EXECUTABLE,
            "update",
            "app",
            "--source",
            "/tmp/release_26.4.2.zip",
            "-y",
            "--units",
            "worker1",
        ],
    ]


def test_update_app_from_release_archive_removes_staged_archive_even_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    staged_archive = tmp_path / "pioreactor_update_archive_abc_release_26.11.0.zip"
    staged_archive.write_bytes(b"zip")

    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")

    def failing_check_call(_cmd: list[str]) -> None:
        raise subprocess.CalledProcessError(1, "pio")

    monkeypatch.setattr(tasks, "check_call", failing_check_call)

    with pytest.raises(subprocess.CalledProcessError):
        tasks.update_app_from_release_archive_across_cluster.call_local(str(staged_archive), "leader")

    assert not staged_archive.exists()


def test_update_app_from_release_archive_updates_leader_when_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks.huey, "_immediate", True)
    check_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(tasks, "check_call", lambda cmd: check_calls.append(cmd))

    class FakeCompletedProcess:
        returncode = 0

    monkeypatch.setattr(tasks, "run", lambda cmd: run_calls.append(cmd) or FakeCompletedProcess())
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    result = tasks.queue_archive_update("/run/pioreactor/usb/usb-1/release_26.4.2.zip", "leader")
    assert result.get()["archive_update"]["units"] == {"leader": "installed"}
    assert check_calls == [
        [
            tasks.PIO_EXECUTABLE,
            "update",
            "app",
            "--source",
            "/run/pioreactor/usb/usb-1/release_26.4.2.zip",
            "--defer-web-restart",
        ],
        ["sudo", "systemctl", "restart", "pioreactor-web.target"],
    ]
    assert run_calls == []


def test_add_new_pioreactor_raises_the_commands_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="Adding new pioreactor unit1\nError: Unable to configure unit1: boom\n",
        )

    monkeypatch.setattr(tasks, "run", fake_run)

    with pytest.raises(RuntimeError, match="^Unable to configure unit1: boom$"):
        tasks.add_new_pioreactor.call_local("unit1", "1.5", "pioreactor_40ml")


@pytest.mark.parametrize(
    "stderr, expected_error",
    [
        ("Traceback (most recent call last):\nValueError: boom\n", "^ValueError: boom$"),
        ("", "^`pio workers add` exited with code 1.$"),
    ],
)
def test_add_new_pioreactor_without_an_error_line(
    monkeypatch: pytest.MonkeyPatch, stderr: str, expected_error: str
) -> None:
    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(tasks, "run", fake_run)

    with pytest.raises(RuntimeError, match=expected_error):
        tasks.add_new_pioreactor.call_local("unit1", "1.5", "pioreactor_40ml")
