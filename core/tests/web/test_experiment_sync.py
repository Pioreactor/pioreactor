# -*- coding: utf-8 -*-
import csv
import json
import sqlite3
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import g
from flask.testing import FlaskClient
from msgspec.json import decode
from pioreactor import camera
from pioreactor import cluster_membership
from pioreactor import whoami
from pioreactor.actions.leader import export_experiment_data as exporter
from pioreactor.bioreactor import get_bioreactor_value
from pioreactor.bioreactor import get_default_bioreactor_value
from pioreactor.bioreactor import set_bioreactor_value
from pioreactor.config import config
from pioreactor.config import temporary_config_changes
from pioreactor.exc import NotAssignedAnExperimentError
from pioreactor.experiment_assignments import apply_history
from pioreactor.experiment_assignments import local_experiment
from pioreactor.experiment_assignments import WorkerHistory
from pioreactor.mureq import HTTPException
from pioreactor.utils import local_persistent_storage
from pioreactor.web import api
from pioreactor.web import tasks
from pioreactor.web import unit_api
from pioreactor.web.db import delete_experiment_records

from .conftest import SHARED_ASSETS_DIR


@pytest.fixture
def worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: FlaskClient
) -> Iterator[sqlite3.Connection]:
    database = tmp_path / "worker.sqlite"
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("RUN_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(tmp_path / "config.ini"))
    (tmp_path / "config.ini").write_text(
        f"[cluster.topology]\nleader_hostname={api.HOSTNAME}\n", encoding="utf-8"
    )
    cluster_membership.standalone_config_path().touch()
    monkeypatch.setattr(tasks, "get_unit_name", lambda: "unit2")
    monkeypatch.setattr(tasks, "get_leader_hostname", lambda: api.HOSTNAME)
    monkeypatch.setattr(tasks, "uses_local_mqtt_bridge", lambda: True)
    with temporary_config_changes(
        config,
        [
            ("storage", "database", str(database)),
            ("storage", "persistent_cache", str(tmp_path / "cache.sqlite")),
        ],
    ), closing(sqlite3.connect(database, autocommit=True)) as db:
        for script in ("create_tables.sql", "create_triggers.sql"):
            db.executescript((SHARED_ASSETS_DIR / "sql" / script).read_text(encoding="utf-8"))
        db.execute("INSERT INTO workers (pioreactor_unit, added_at) VALUES ('unit2','2023-01-01')")
        g._app_database.execute(
            """INSERT INTO experiment_worker_assignments_history
               (experiment, pioreactor_unit, assigned_at, software_version)
               SELECT experiment, pioreactor_unit, assigned_at, '26.12' FROM experiment_worker_assignments"""
        )
        yield db


def test_worker_refresh_and_offline_export(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = "/api/workers/unit2/experiment_history"
    assert client.get("/api/workers/missing/experiment_history").status_code == 404
    response = client.get(path)
    snapshot = decode(response.data, type=WorkerHistory)
    assert [r.experiment for r in snapshot.assignments] == ["exp1"]
    monkeypatch.setattr(tasks, "get_from_leader", Mock(return_value=Mock(content=response.data)))
    monkeypatch.setattr(whoami, "am_I_leader", lambda: False)
    monkeypatch.setattr(unit_api, "get_leader_hostname", lambda: api.HOSTNAME)
    endpoint = "/unit_api/cluster/sync_experiments"
    assert client.post(endpoint, json={"leader": "old"}).status_code == 409
    monkeypatch.setattr(tasks.huey, "immediate", True)
    accepted = client.post(endpoint, json={"leader": api.HOSTNAME})
    assert accepted.status_code == 202
    assert client.get(accepted.get_json()["result_url_path"]).get_json()["result"] is True
    assert apply_history(snapshot) == set()
    assert worker.execute("SELECT count(*) FROM experiment_worker_assignments_history").fetchone() == (1,)
    monkeypatch.setattr(tasks, "get_from_leader", Mock(side_effect=HTTPException("offline")))
    assert tasks.sync_experiments.call_local() is False

    with monkeypatch.context() as m:
        m.delenv("EXPERIMENT", raising=False)
        m.setattr(whoami, "is_testing_env", lambda: False)
        m.setattr(whoami, "get_unit_name", lambda: "unit2")
        m.setattr("pioreactor.config.uses_local_mqtt_bridge", lambda: True)
        m.setattr(whoami, "get_assigned_experiment_name_from_leader", lambda unit: "remote")
        assert whoami.get_assigned_experiment_name("unit2") == "exp1"
        assert whoami.get_assigned_experiment_name("unit1") == "remote"

    worker.execute(
        "INSERT INTO temperature_readings (experiment, pioreactor_unit, timestamp, temperature_c) "
        "VALUES ('exp1', 'unit2', '2023-10-01T14:00:00Z', 25)"
    )
    monkeypatch.setattr(exporter, "get_dot_pioreactor_path", lambda: SHARED_ASSETS_DIR / "pioreactor")
    output = tmp_path / "external.zip"
    exporter.export_experiment_data("exp1", ["temperature_readings"], str(output))
    with zipfile.ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["workers_at_first_assignment"]["unit2"]["software_version"] == "26.12"
        csv_name = next(name for name in archive.namelist() if name.endswith(".csv"))
        [row] = csv.DictReader(archive.read(csv_name).decode().splitlines())
        assert float(row["hours_since_experiment_started"]) == 2


def test_delete_and_reuse_experiment_name(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks, "prune_retained_messages", Mock())
    stop = Mock()
    monkeypatch.setattr(tasks.kill_jobs_task, "call_local", stop)
    path = "/api/workers/unit2/experiment_history"
    snapshot = decode(client.get(path).data, type=WorkerHistory)
    assert apply_history(snapshot) == set()
    set_bioreactor_value("exp1", "current_volume_ml", 4.0)
    set_bioreactor_value("exp1", "cumulative_media_added_ml", 123.0)
    worker.execute(
        "INSERT INTO temperature_readings (experiment, pioreactor_unit, timestamp, temperature_c) "
        "VALUES ('exp1', 'unit2', '2023-10-01T14:00:00Z', 25)"
    )
    monkeypatch.setattr(whoami, "am_I_leader", lambda: False)
    monkeypatch.setattr(unit_api, "get_leader_hostname", lambda: api.HOSTNAME)
    monkeypatch.setattr(tasks.huey, "immediate", True)
    endpoint = "/unit_api/cluster/experiments/exp1"
    assignment = snapshot.assignments[0]
    deletion = {"leader": api.HOSTNAME, "created_at": assignment.created_at}
    assert client.delete(endpoint, json={**deletion, "leader": "old"}).status_code == 409
    stop.assert_not_called()
    assert local_experiment("unit2") == "exp1"

    def delete_original() -> bool:
        accepted = client.delete(endpoint, json=deletion)
        assert accepted.status_code == 202
        return client.get(accepted.get_json()["result_url_path"]).get_json()["result"]

    leader = g._app_database
    leader.commit()
    leader.execute("PRAGMA foreign_keys = ON")
    with leader:
        assert delete_experiment_records(leader, "exp1", assignment.created_at)
    assert delete_original() is True
    stop.assert_called_once_with(experiment="exp1")
    stop.reset_mock()
    with pytest.raises(NotAssignedAnExperimentError):
        local_experiment("unit2")
    assert worker.execute("SELECT * FROM temperature_readings").fetchall() == []
    assert worker.execute("SELECT * FROM experiment_worker_assignments_history").fetchall() == []

    # The leader reuses the name. Even a delayed copy of the original delete is harmless.
    monkeypatch.setattr(api, "publish_to_experiment_log", Mock())
    monkeypatch.setattr(api, "publish_worker_experiment_assignment", Mock(return_value=True))
    assert client.post("/api/experiments", json={"experiment": "exp1"}).status_code == 201
    assert client.put("/api/experiments/exp1/workers", json={"pioreactor_unit": "unit2"}).status_code == 200
    recreated = decode(client.get(path).data, type=WorkerHistory)
    [new_assignment] = recreated.assignments
    assert new_assignment.created_at != assignment.created_at
    assert apply_history(recreated) == set()
    for variable in ("current_volume_ml", "cumulative_media_added_ml"):
        assert get_bioreactor_value("exp1", variable) == get_default_bioreactor_value(variable)
    set_bioreactor_value("exp1", "current_volume_ml", 9.0)
    assert delete_original() is False
    stop.assert_not_called()
    assert get_bioreactor_value("exp1", "current_volume_ml") == 9.0
    assert local_experiment("unit2") == "exp1"
    assert worker.execute("SELECT created_at FROM experiments").fetchall() == [(new_assignment.created_at,)]
    assert worker.execute("SELECT assigned_at FROM experiment_worker_assignments_history").fetchall() == [
        (new_assignment.assigned_at,)
    ]


@pytest.mark.parametrize("bridged", [True, False])
def test_worker_without_replication_only_stops_jobs_for_current_leader(
    worker: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, bridged: bool
) -> None:
    monkeypatch.setattr(tasks, "uses_local_mqtt_bridge", lambda: bridged)
    if bridged:
        cluster_membership.standalone_config_path().unlink()
    stop = Mock()
    monkeypatch.setattr(tasks.kill_jobs_task, "call_local", stop)
    monkeypatch.setattr(tasks, "open_app_database_connection", Mock(side_effect=AssertionError))

    tasks.delete_experiment_replica.call_local("exp1", "2023", "former-leader")
    stop.assert_not_called()
    tasks.delete_experiment_replica.call_local("exp1", "2023", api.HOSTNAME)
    stop.assert_called_once_with(experiment="exp1")


def test_worker_cleanup_requires_matching_experiment(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prune = Mock()
    monkeypatch.setattr(tasks, "prune_retained_messages", prune)
    snapshot = decode(client.get("/api/workers/unit2/experiment_history").data, type=WorkerHistory)
    assert apply_history(snapshot) == set()
    source = tmp_path / "capture.jpg"
    source.write_bytes(b"test image")
    still = camera.store_camera_still(source, "unit2", experiment="exp1", image_id="local")
    image = camera.camera_still_image_path(still)
    caches = ("od_blank", "od_normalization_mean", "ir_led_reference_normalization")
    for name in caches:
        with local_persistent_storage(name) as cache:
            cache["exp1"] = 1
            cache["other"] = 2
    assert tasks.delete_experiment_replica.call_local("exp1", "2022", api.HOSTNAME) is False
    assert image.exists()
    assert camera.load_camera_still_metadata("unit2", "exp1", "local") == still
    prune.assert_not_called()
    for name in caches:
        with local_persistent_storage(name) as cache:
            assert cache["exp1"] == 1

    created_at = snapshot.assignments[0].created_at
    assert tasks.delete_experiment_replica.call_local("exp1", created_at, api.HOSTNAME) is True
    assert not image.exists()
    assert camera.load_camera_still_metadata("unit2", "exp1", "local") is None
    prune.assert_called_once_with(["pioreactor/unit2/exp1/#"])
    for name in caches:
        with local_persistent_storage(name) as cache:
            assert "exp1" not in cache
            assert cache["other"] == 2


def test_reconcile_missed_assignment_and_unassignment(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reconcile() -> None:
        data = client.get("/api/workers/unit2/experiment_history").data
        monkeypatch.setattr(tasks, "get_from_leader", Mock(return_value=Mock(content=data)))
        tasks.reconcile_experiments.call_local()

    reconcile()
    db = g._app_database
    db.execute(
        "UPDATE experiment_worker_assignments_history SET unassigned_at='2023-10-02' WHERE pioreactor_unit='unit2'"
    )
    db.execute(
        "INSERT INTO experiment_worker_assignments_history (pioreactor_unit,experiment,assigned_at,unassigned_at) VALUES ('unit2','exp2','2023-10-02T16:00:00Z','2023-10-03')"
    )
    db.execute(
        "UPDATE experiment_worker_assignments SET experiment='exp3', assigned_at='2023-10-04' WHERE pioreactor_unit='unit2'"
    )
    reconcile()
    assert local_experiment("unit2") == "exp3"
    assert worker.execute(
        "SELECT experiment, unassigned_at FROM experiment_worker_assignments_history ORDER BY assigned_at"
    ).fetchall() == [("exp1", "2023-10-02"), ("exp2", "2023-10-03"), ("exp3", None)]
    db.execute("DELETE FROM experiment_worker_assignments WHERE pioreactor_unit='unit2'")
    reconcile()
    with pytest.raises(NotAssignedAnExperimentError):
        local_experiment("unit2")
    assert worker.execute(
        "SELECT count(*) FROM experiment_worker_assignments_history WHERE unassigned_at IS NULL"
    ).fetchone() == (0,)


def test_replay_after_rejoin_and_stale_notification(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = decode(client.get("/api/workers/unit2/experiment_history").data, type=WorkerHistory)
    apply_history(snapshot)
    worker.execute("DELETE FROM experiment_worker_assignments")
    apply_history(snapshot)
    assert worker.execute("SELECT unassigned_at FROM experiment_worker_assignments_history").fetchall() == [
        (None,)
    ]
    monkeypatch.setattr(tasks, "configured_leader", lambda: "unit2")
    fetch = Mock()
    monkeypatch.setattr(tasks, "get_from_leader", fetch)
    assert tasks.sync_experiments.call_local() is False
    fetch.assert_not_called()
    assert local_experiment("unit2") == "exp1"


def test_refresh_updates_metadata_only_when_changed(worker: sqlite3.Connection, client: FlaskClient) -> None:
    path = "/api/workers/unit2/experiment_history"
    apply_history(decode(client.get(path).data, type=WorkerHistory))
    edits = {"started_at": "2023-10-01T13:00:00.000Z", "description": "Edited on leader"}
    assert client.patch("/api/experiments/exp1", json=edits).status_code == 200
    snapshot = decode(client.get(path).data, type=WorkerHistory)
    assert apply_history(snapshot) == set()
    assert worker.execute("SELECT started_at, description FROM experiments").fetchone() == (
        edits["started_at"],
        edits["description"],
    )
    worker.execute(
        "CREATE TRIGGER fail_repeat BEFORE UPDATE ON experiments BEGIN SELECT RAISE(ABORT, 'unchanged'); END"
    )
    assert apply_history(snapshot) == set()


def test_collision_preserves_metadata_and_keeps_assignment(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = client.get("/api/workers/unit2/experiment_history").data
    worker.execute(
        "CREATE TRIGGER fail_write BEFORE INSERT ON experiment_worker_assignments BEGIN SELECT RAISE(ABORT, 'failed'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        apply_history(decode(data, type=WorkerHistory))
    assert worker.execute("SELECT count(*) FROM experiments").fetchone() == (0,)
    worker.execute("DROP TRIGGER fail_write")
    worker.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('exp1','2022','2022')"
    )
    monkeypatch.setattr(tasks, "get_from_leader", Mock(return_value=Mock(content=data)))
    warning = Mock()
    monkeypatch.setattr(tasks.logger, "warning", warning)
    assert tasks.sync_experiments.call_local() is False
    warning.assert_called_once()
    debug = Mock()
    monkeypatch.setattr(tasks.logger, "debug", debug)
    tasks.reconcile_experiments.call_local()
    warning.assert_called_once()
    debug.assert_called_once_with(*warning.call_args.args)
    assert worker.execute("SELECT created_at, started_at FROM experiments").fetchall() == [("2022", "2022")]
    assert local_experiment("unit2") == "exp1"
    assert worker.execute("SELECT count(*) FROM experiment_worker_assignments_history").fetchone() == (1,)


def test_departure_preserves_assignment_and_rejects_late_refresh(
    worker: sqlite3.Connection, client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unittest.mock import MagicMock

    history = decode(client.get("/api/workers/unit2/experiment_history").data, type=WorkerHistory)
    apply_history(history)
    monkeypatch.setattr(cluster_membership, "get_unit_name", lambda: "unit2")
    monkeypatch.setattr(cluster_membership, "JobManager", MagicMock())
    monkeypatch.setattr(cluster_membership, "activities_are_running", lambda: False)
    monkeypatch.setattr(cluster_membership, "_sudo", Mock())
    monkeypatch.setenv("LOCAL_CONFIG", str(tmp_path / "unit_config.ini"))
    cluster_membership.standalone_config_path().write_text(
        "[cluster.topology]\nleader_hostname=unit2\nleader_address=unit2.local\n[mqtt]\nbroker_address=unit2.local\n",
        encoding="utf-8",
    )
    assert cluster_membership.leave_cluster()
    assert cluster_membership.configured_leader() == "unit2"
    stop = Mock()
    monkeypatch.setattr(tasks.kill_jobs_task, "call_local", stop)
    assert (
        tasks.delete_experiment_replica.call_local("exp1", history.assignments[0].created_at, api.HOSTNAME)
        is False
    )
    stop.assert_not_called()
    fetch = Mock()
    monkeypatch.setattr(tasks, "get_from_leader", fetch)
    assert tasks.sync_experiments.call_local() is False
    fetch.assert_not_called()
    assert local_experiment("unit2") == "exp1"


def test_history_excludes_removed_experiments_and_previous_memberships(
    worker: sqlite3.Connection, client: FlaskClient
) -> None:
    db = g._app_database
    db.execute("DELETE FROM experiment_worker_assignments WHERE pioreactor_unit='unit2'")
    db.execute("UPDATE experiment_worker_assignments_history SET unassigned_at='2023-10-04'")
    db.execute("DELETE FROM experiments WHERE experiment='exp1'")
    db.execute(
        "INSERT INTO experiment_worker_assignments_history (pioreactor_unit,experiment,assigned_at,unassigned_at)"
        " VALUES ('unit2','exp0','2023-09-02','2023-09-03')"
    )
    response = client.get("/api/workers/unit2/experiment_history")
    assert response.status_code == 200
    assert response.get_json()["assignments"] == []
