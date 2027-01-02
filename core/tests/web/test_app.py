# -*- coding: utf-8 -*-
import gzip
import json
import sqlite3
import zipfile
from contextlib import nullcontext
from datetime import datetime
from datetime import UTC
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask
from flask import g
from flask.testing import FlaskClient
from msgspec.yaml import encode as yaml_encode
from pioreactor import structs
from pioreactor.config import config
from pioreactor.web.app import HOSTNAME
from pioreactor.web.config import huey
from pioreactor.web.utils import decode_ui_descriptor
from pytest import MonkeyPatch
from tests.utils import FakeMQTTClient

from .conftest import capture_requests
from .test_unit_api import _build_valid_calibration_yaml
from .test_unit_api import FakeTaskResult

huey.immediate = True


@pytest.fixture(autouse=True)
def noop_retained_assignment_publish(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr("pioreactor.web.api.publish", lambda *_args, **_kwargs: None)


@pytest.fixture
def assignment_sync(monkeypatch: MonkeyPatch) -> Mock:
    from pioreactor.web import tasks

    # Preserve the Huey signatures used by multicast for stopping jobs.
    sync = Mock(s=tasks.request_unit_task.s)
    monkeypatch.setattr(tasks, "request_unit_task", sync)
    return sync


@pytest.mark.parametrize(
    "path", ["system/ipv4", "system/disk_space", "system/memory", "long_running_jobs/running"]
)
def test_inventory_reads_target_one_registered_unit(
    client: FlaskClient, monkeypatch: MonkeyPatch, path: str
) -> None:
    multicast = Mock(return_value=Mock(id="task-id"))
    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", multicast)

    assert client.get(f"/api/units/unit1/{path}").status_code == 202
    assert client.get(f"/api/units/$broadcast/{path}").status_code == 400
    assert client.get(f"/api/units/unknown/{path}").status_code == 400
    multicast.assert_called_once_with("GET", f"/unit_api/{path}", ["unit1"])


def test_process_delayed_json_response_accepts_created_status() -> None:
    import pioreactor.web.tasks as mod

    class DummyResponse:
        status_code = 201

        def json(self) -> dict[str, str]:
            return {"msg": "Calibration created successfully."}

    assert mod._process_delayed_json_response(
        "unit1", "http://unit.local", DummyResponse(), max_attempts=1, timeout=5.0
    ) == (
        "unit1",
        {"ok": True, "unit": "unit1", "value": {"msg": "Calibration created successfully."}},
    )


def test_canonical_http_methods_keep_compatibility_aliases(app: Flask) -> None:
    methods_by_route: dict[str, set[str]] = {}
    for rule in app.url_map.iter_rules():
        methods_by_route.setdefault(rule.rule, set()).update(rule.methods or set())

    command_routes_with_patch_compatibility = (
        "/api/workers/<pioreactor_unit>/jobs/stop/experiments/<experiment>",
        "/api/units/<pioreactor_unit>/jobs/stop/experiments/<experiment>",
        "/api/workers/<pioreactor_unit>/jobs/stop/job_name/<job_name>/experiments/<experiment>",
        "/api/units/<pioreactor_unit>/jobs/stop/job_name/<job_name>/experiments/<experiment>",
        "/api/workers/<pioreactor_unit>/jobs/run/job_name/<job_name>/experiments/<experiment>",
        "/api/units/<pioreactor_unit>/jobs/run/job_name/<job_name>/experiments/<experiment>",
        "/api/units/<pioreactor_unit>/plugins/install",
        "/api/units/<pioreactor_unit>/plugins/install-from-leader-usb",
        "/api/units/<pioreactor_unit>/plugins/uninstall",
        "/unit_api/hardware/check",
        "/unit_api/system/update/<target>",
        "/unit_api/system/update",
        "/unit_api/system/reboot",
        "/unit_api/system/shutdown",
        "/unit_api/system/web_server/restart",
        "/unit_api/system/repair",
        "/unit_api/system/remove_file",
        "/unit_api/system/utc_clock",
        "/unit_api/jobs/run/job_name/<job_name>",
        "/unit_api/jobs/stop/all",
        "/unit_api/jobs/stop",
        "/unit_api/plugins/install",
        "/unit_api/plugins/install-from-usb",
        "/unit_api/plugins/install-python-file-from-leader-copy",
        "/unit_api/plugins/uninstall",
    )
    for route in command_routes_with_patch_compatibility:
        assert {"POST", "PATCH"} <= methods_by_route[route]

    assert {"PUT", "PATCH"} <= methods_by_route["/api/config/shared"]
    assert {"PUT", "PATCH"} <= methods_by_route["/api/config/units/<pioreactor_unit>/specific"]
    assert {"PUT", "POST", "PATCH"} <= methods_by_route["/unit_api/config/specific"]

    assert "PATCH" in methods_by_route["/unit_api/camera/settings"]
    assert "POST" not in methods_by_route["/unit_api/camera/settings"]
    assert "DELETE" in methods_by_route["/unit_api/calibrations/<device>/<calibration_name>"]
    assert "POST" not in methods_by_route["/unit_api/calibrations/<device>/<calibration_name>"]


def test_latest_experiment_endpoint(client) -> None:
    response = client.get("/api/experiments/latest")

    assert response.status_code == 200
    data = response.get_json()
    assert data["experiment"] == "exp3"
    assert data["description"] == "Third experiment"
    assert data["delta_hours"] > 0
    assert data["worker_count"] == 1
    assert data["tags"] == ["media: Rich media", "organism: Bacteria", "archive", "fermentation", "priority"]


def test_get_workers(client) -> None:
    response = client.get("/api/workers")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 4  # We have 4 workers in the sample data
    units = [worker["pioreactor_unit"] for worker in data]
    assert "unit1" in units
    assert "unit2" in units
    assert "unit3" in units
    assert "unit4" in units


def test_get_workers_includes_literal_ipv4_addresses(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text(
        "[cluster.addresses]\nunit1=192.168.1.10\nunit2=unit2.local\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    response = client.get("/api/workers")

    assert response.status_code == 200
    data = {worker["pioreactor_unit"]: worker for worker in response.get_json()}
    assert data["unit1"]["ipv4_address"] == "192.168.1.10"
    assert data["unit2"]["ipv4_address"] is None


def test_delete_worker_asks_it_to_leave_and_forgets_its_address(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor.web.app import HOSTNAME

    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    shared_config = dot_pioreactor / "config.ini"
    shared_config.write_text("[cluster.addresses]\n# keep\nunit1=10.0.0.5\nunit2=10.0.0.6\n")
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    with capture_requests() as requests:
        response = client.delete("/api/workers/unit1")

    assert response.status_code == 202
    assert client.get("/api/workers/unit1").status_code == 404
    assert [(request.method, request.path) for request in requests] == [("POST", "/unit_api/cluster/leave")]
    assert requests[0].headers["X-Pioreactor-Target"] == "unit1"
    assert requests[0].json == {"stop_activities": True, "leader": HOSTNAME}
    assert shared_config.read_text() == "[cluster.addresses]\n# keep\nunit2=10.0.0.6\n"


@pytest.mark.parametrize("worker, exists", [("new-worker", False), ("unit2", True)])
def test_failed_worker_setup_rolls_back_only_its_own_registration(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path, worker: str, exists: bool
) -> None:
    from urllib.parse import urlsplit

    import click
    from click.testing import CliRunner
    from pioreactor import cluster_management
    from pioreactor.mureq import Response

    monkeypatch.setenv("RUN_PIOREACTOR", str(tmp_path))
    identity = Mock(wraps=cluster_management.whoami)
    identity.is_testing_env.return_value = False
    monkeypatch.setattr(cluster_management, "whoami", identity)
    monkeypatch.setattr(
        cluster_management.networking, "discover_workers_on_network", lambda terminate: iter(())
    )
    monkeypatch.setattr(cluster_management, "_find_reachable_worker_add_address", lambda *_: "10.0.0.5")
    monkeypatch.setattr(cluster_management, "_set_up_ssh_to_worker", Mock())
    reboot = Mock()
    monkeypatch.setattr(cluster_management.networking, "ssh", reboot)
    worker_requests: list[str] = []

    def request(method: str, url: str, **kwargs: object) -> Response:
        path = urlsplit(url).path
        if path.startswith("/unit_api/"):
            worker_requests.append(path)
            return Response(url, 200, Message(), b"{}")
        reply = client.open(path, method=method, json=kwargs.get("json"))
        return Response(url, reply.status_code, Message(), reply.data)

    monkeypatch.setattr("pioreactor.mureq.request", request)
    joins: list[str] = []

    def reject_join(*args: object) -> None:
        if not joins:
            joins.append(worker)
            competing = CliRunner().invoke(cluster_management.add_worker, [worker])
            assert competing.exit_code != 0
            assert "already in progress" in competing.output
        raise click.ClickException("Stop activities before joining a cluster.")

    monkeypatch.setattr(cluster_management, "_join_worker_to_cluster", reject_join)
    before = client.get(f"/api/workers/{worker}")
    result = CliRunner().invoke(cluster_management.add_worker, [worker])
    assert result.exit_code == 1
    assert "Stop activities before joining" in result.output
    after = client.get(f"/api/workers/{worker}")
    assert before.status_code == after.status_code == (200 if exists else 404)
    assert before.get_json() == after.get_json()
    assert worker_requests == []
    reboot.assert_not_called()


def test_stale_setup_rollback_preserves_replacement_registration(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    clock = Mock()
    clock.now.side_effect = [
        datetime(2026, 11, 30, 10, 30, 0, microsecond, UTC) for microsecond in (150100, 150200)
    ]
    monkeypatch.setattr("pioreactor.web.api.datetime", clock)
    worker = {"pioreactor_unit": "new-worker"}
    created = client.put("/api/workers", json=worker)
    receipt = created.get_json()["added_at"]
    rollback_url = f"/api/workers/new-worker/registration/{receipt}"
    assert client.delete(rollback_url).status_code == 204
    replacement = client.put("/api/workers", json=worker)

    assert client.delete(rollback_url).status_code == 204
    assert client.get("/api/workers/new-worker").get_json()["added_at"] == replacement.get_json()["added_at"]


@pytest.mark.usefixtures("assignment_sync")
def test_setup_rollback_keeps_a_worker_that_was_assigned_during_setup(client: FlaskClient) -> None:
    worker = "new-worker"
    receipt = client.put("/api/workers", json={"pioreactor_unit": worker}).get_json()["added_at"]
    assigned = client.put("/api/experiments/exp1/workers", json={"pioreactor_unit": worker})
    assert assigned.status_code == 200

    assert client.delete(f"/api/workers/{worker}/registration/{receipt}").status_code == 204
    assert client.get(f"/api/workers/{worker}").status_code == 200
    assert client.get(f"/api/workers/{worker}/experiment").get_json()["experiment"] == "exp1"


@pytest.mark.parametrize("pioreactor_unit", ["203.0.113.10", "unknown-worker"])
@pytest.mark.parametrize("action", ["reboot", "shutdown"])
def test_system_fanout_rejects_unregistered_unit_targets(
    client: FlaskClient, monkeypatch: MonkeyPatch, pioreactor_unit: str, action: str
) -> None:
    def fail_multicast_post(*_args, **_kwargs) -> None:
        raise AssertionError("invalid unit target should not enqueue multicast work")

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fail_multicast_post)

    response = client.post(f"/api/units/{pioreactor_unit}/system/{action}")

    assert response.status_code == 400


def test_system_fanout_allows_registered_unit_target(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    class FakeHueyTask:
        id = "fake-task-id"

    captured: dict[str, object] = {}

    def fake_multicast_post(method: str, endpoint: str, units: list[str], **_kwargs) -> FakeHueyTask:
        assert method == "POST"
        captured["endpoint"] = endpoint
        captured["units"] = units
        return FakeHueyTask()

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fake_multicast_post)

    response = client.post("/api/units/unit1/system/reboot")

    assert response.status_code == 202
    assert captured["endpoint"] == "/unit_api/system/reboot"
    assert captured["units"] == ["unit1"]


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "calibrations/od90"),
        ("DELETE", "calibrations/od90"),
        ("PATCH", "active_calibrations/od90"),
        ("GET", "estimators/od_fused"),
        ("DELETE", "estimators/od_fused"),
        ("PATCH", "active_estimators/od_fused"),
    ],
)
def test_artifact_names_stay_encoded_when_forwarded_to_the_worker(
    client: FlaskClient, monkeypatch: MonkeyPatch, method: str, path: str
) -> None:
    # Names may contain #, ? and %, which would cut or corrupt the worker URL if sent unencoded.
    class FakeHueyTask:
        id = "fake-task-id"

    captured: dict[str, object] = {}

    def fake_multicast(method_: str, endpoint: str, units: list[str], **_kwargs) -> FakeHueyTask:
        captured["endpoint"] = endpoint
        return FakeHueyTask()

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fake_multicast)

    response = client.open(f"/api/workers/unit1/{path}/OD600%20%232%3F%25", method=method)

    assert response.status_code == 202
    assert captured["endpoint"] == f"/unit_api/{path}/OD600%20%232%3F%25"


def test_experiment_names_stay_encoded_when_forwarded_to_the_worker(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    class FakeHueyTask:
        id = "fake-task-id"

    captured: dict[str, object] = {}

    def fake_multicast(method: str, endpoint: str, units: list[str], **_kwargs) -> FakeHueyTask:
        captured["endpoint"] = endpoint
        return FakeHueyTask()

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fake_multicast)

    response = client.patch(
        "/api/workers/unit1/bioreactor/update/experiments/batch%201%C2%B0C",
        json={"values": {"current_volume_ml": 12.5}},
    )

    assert response.status_code == 202
    assert captured["endpoint"] == "/unit_api/bioreactor/experiments/batch%201%C2%B0C"


def test_system_fanout_task_result_returns_unit_envelope(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.tasks as tasks

    class DummyUnitResponse:
        status_code = 200
        content = b'{"success": true}'
        body = content

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, bool]:
            return {"success": True}

    monkeypatch.setattr(tasks, "resolve_to_address", lambda unit: "http://unit.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", lambda *_args, **_kwargs: DummyUnitResponse())

    response = client.post("/api/units/unit1/system/reboot")

    assert response.status_code == 202
    task_payload = client.get(response.get_json()["result_url_path"]).get_json()
    assert task_payload["status"] == "succeeded"
    assert task_payload["result"] == {
        "unit1": {
            "ok": True,
            "unit": "unit1",
            "value": {"success": True},
        }
    }


def test_config_proxy_rejects_unregistered_unit_target(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    def fail_get_from(*_args, **_kwargs) -> None:
        raise AssertionError("invalid unit target should not be proxied")

    monkeypatch.setattr("pioreactor.pubsub.get_from", fail_get_from)

    response = client.get("/api/config/units/203.0.113.10/specific")

    assert response.status_code == 400


def test_calibration_session_proxy_rejects_unregistered_worker_target(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    def fail_post_into(*_args, **_kwargs) -> None:
        raise AssertionError("invalid worker target should not be proxied")

    monkeypatch.setattr("pioreactor.pubsub.post_into", fail_post_into)

    response = client.post(
        "/api/workers/203.0.113.10/calibrations/sessions",
        json={"target_device": "stirring", "protocol_name": "dc_based"},
    )

    assert response.status_code == 400


@pytest.mark.parametrize("pioreactor_unit", ["203.0.113.10", "localhost", "unit1.local"])
def test_add_worker_rejects_address_like_names(client: FlaskClient, pioreactor_unit: str) -> None:
    response = client.put("/api/workers", json={"pioreactor_unit": pioreactor_unit})

    assert response.status_code == 400


def test_add_existing_worker_is_idempotent(client: FlaskClient) -> None:
    db = g._app_database
    db.execute("PRAGMA foreign_keys = ON")

    worker_before = db.execute(
        "SELECT * FROM workers WHERE pioreactor_unit = ?",
        ("unit4",),
    ).fetchone()
    assignment_before = db.execute(
        "SELECT * FROM experiment_worker_assignments WHERE pioreactor_unit = ?",
        ("unit4",),
    ).fetchone()

    response = client.put(
        "/api/workers",
        json={
            "pioreactor_unit": "unit4",
            "model_name": "pioreactor_40ml",
            "model_version": "1.0",
        },
    )

    worker_after = db.execute(
        "SELECT * FROM workers WHERE pioreactor_unit = ?",
        ("unit4",),
    ).fetchone()
    assignment_after = db.execute(
        "SELECT * FROM experiment_worker_assignments WHERE pioreactor_unit = ?",
        ("unit4",),
    ).fetchone()

    assert worker_after == worker_before
    assert assignment_after == assignment_before
    assert response.status_code == 200


def test_assign_worker_to_experiment_rejects_unregistered_worker(client: FlaskClient) -> None:
    response = client.put("/api/experiments/exp1/workers", json={"pioreactor_unit": "203.0.113.10"})

    assert response.status_code == 400


@pytest.mark.parametrize("foreign_keys", [True, False])
def test_missing_experiment_preserves_current_assignment(
    client: FlaskClient, monkeypatch: MonkeyPatch, foreign_keys: bool
) -> None:
    g._app_database.execute("PRAGMA foreign_keys = ON" if foreign_keys else "PRAGMA foreign_keys = OFF")
    publish = Mock()
    stop_jobs = Mock()
    monkeypatch.setattr("pioreactor.web.api.publish_worker_experiment_assignment", publish)
    monkeypatch.setattr("pioreactor.web.api.multicast_to_worker", stop_jobs)
    query = "SELECT * FROM experiment_worker_assignments WHERE pioreactor_unit = 'unit2'"
    before = g._app_database.execute(query).fetchone()
    assert before["experiment"] == "exp1"

    response = client.put("/api/experiments/deleted/workers", json={"pioreactor_unit": "unit2"})

    assert response.status_code == 404
    assert g._app_database.execute(query).fetchone() == before
    publish.assert_not_called()
    stop_jobs.assert_not_called()


def test_discover_workers_skips_units_in_a_cluster(client, monkeypatch) -> None:
    from pioreactor.mureq import HTTPException
    from pioreactor.mureq import Response
    from pioreactor.utils.networking import DiscoveredWorker
    from pioreactor.web.app import HOSTNAME

    health: dict[str, dict[str, object] | None] = {
        "standalone": {"leader_hostname": "standalone", "has_workers": False},
        "other_leader": {"leader_hostname": "other_leader", "has_workers": True},
        "other_worker": {"leader_hostname": "other_leader", "has_workers": False},
        "missing_from_inventory": {"leader_hostname": HOSTNAME, "has_workers": False},
        "no_leader": {"leader_hostname": "", "has_workers": False},
        "older_software": {},
        "offline": None,
    }

    def fake_get_from(address: str, endpoint: str, timeout: float) -> Response:
        assert endpoint == "/unit_api/health"
        fields = health[address]  # "unit1" is already in the inventory, so it's never asked.
        if fields is None:
            raise HTTPException("offline")
        return Response(address, 200, {}, json.dumps({"pioreactor_unit": address, **fields}).encode())

    monkeypatch.setattr("pioreactor.web.api.get_from", fake_get_from)
    monkeypatch.setattr(
        "pioreactor.utils.networking.discover_workers_on_network",
        lambda terminate: (DiscoveredWorker(hostname=u, ipv4_address=u) for u in ["unit1", *health]),
    )

    response = client.get("/api/workers/discover")

    assert response.status_code == 200
    assert [worker["pioreactor_unit"] for worker in response.get_json()] == [
        "standalone",
        "missing_from_inventory",
        "no_leader",
        "older_software",
        "offline",
    ]


def test_setup_worker_returns_a_task_to_poll(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    from types import SimpleNamespace

    captured: dict[str, object] = {}

    def fake_add_new_pioreactor(
        name: str, version: str, model: str, address: str | None = None
    ) -> SimpleNamespace:
        captured["address"] = address
        return SimpleNamespace(id="setup-task")

    monkeypatch.setattr("pioreactor.web.api.tasks.add_new_pioreactor", fake_add_new_pioreactor)

    response = client.post(
        "/api/workers/setup",
        json={
            "name": "new-unit",
            "version": "1.5",
            "model": "pioreactor_40ml",
            "ipv4_address": "192.168.1.22",
        },
    )

    assert response.status_code == 202
    assert response.get_json()["result_url_path"] == "/unit_api/task_results/setup-task"
    assert captured["address"] == "192.168.1.22"


@pytest.mark.parametrize("ipv4_address", ["999.1.1.1", "not-an-ip", "2001:db8::1"])
def test_setup_worker_rejects_invalid_ipv4_address(
    client: FlaskClient, monkeypatch: MonkeyPatch, ipv4_address: str
) -> None:
    def fail_add_new_pioreactor(*_args, **_kwargs) -> None:
        raise AssertionError("invalid IPv4 should not enqueue add worker task")

    monkeypatch.setattr("pioreactor.web.api.tasks.add_new_pioreactor", fail_add_new_pioreactor)

    response = client.post(
        "/api/workers/setup",
        json={
            "name": "new-unit",
            "version": "1.5",
            "model": "pioreactor_40ml",
            "ipv4_address": ipv4_address,
        },
    )

    assert response.status_code == 400


def test_get_worker(client) -> None:
    response = client.get("/api/workers/unit1")
    assert response.status_code == 200
    data = response.get_json()
    assert data["pioreactor_unit"] == "unit1"
    assert data["is_active"] == 1
    assert data["added_at"] == "2023-10-01T10:00:00Z"
    assert data["experiment"] == "exp1"


def test_get_worker_reports_unassigned_and_unknown_workers(client) -> None:
    with capture_requests():
        assert client.delete("/api/experiments/exp1/workers/unit2").status_code == 200

    response = client.get("/api/workers/unit2")
    assert response.status_code == 200
    assert response.get_json()["experiment"] is None

    assert client.get("/api/workers/not-a-unit").status_code == 404


def test_get_experiment_assignment_for_worker(client) -> None:
    response = client.get("/api/workers/unit1/experiment")
    assert response.status_code == 200
    data = response.get_json()
    assert data["experiment"] == "exp1"


def test_get_workers_for_experiment(client) -> None:
    response = client.get("/api/experiments/exp1/workers")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 2  # exp1 has two workers assigned
    units = [worker["pioreactor_unit"] for worker in data]
    assert "unit1" in units
    assert "unit2" in units


def test_add_worker_to_experiment(client) -> None:
    # Add unit4 to exp1
    with capture_requests():
        response = client.put("/api/experiments/exp1/workers", json={"pioreactor_unit": "unit4"})
    assert response.status_code == 200

    # Verify unit4 is now assigned to exp1
    response = client.get("/api/experiments/exp1/workers")
    data = response.get_json()
    units = [worker["pioreactor_unit"] for worker in data]
    assert "unit4" in units


def test_add_worker_to_experiment_publishes_retained_assignment(
    client: FlaskClient, monkeypatch: MonkeyPatch, assignment_sync: Mock
) -> None:
    published: list[tuple[str, dict[str, object], dict[str, object]]] = []

    def capture_publish(topic: str, payload: bytes, **kwargs: object) -> None:
        published.append((topic, json.loads(payload), kwargs))

    monkeypatch.setattr("pioreactor.web.api.publish", capture_publish)

    with capture_requests():
        response = client.put("/api/experiments/exp1/workers", json={"pioreactor_unit": "unit4"})

    assert response.status_code == 200
    assert len(published) == 1
    topic, payload, kwargs = published[0]
    assignment_sync.assert_called_once_with(
        "POST", "unit4", "/unit_api/cluster/sync_experiments", json={"leader": HOSTNAME}, timeout=10
    )
    assert topic == "pioreactor/unit4/$experiment/assignment"
    assert kwargs["retain"] is True
    assert kwargs["qos"] == 1
    assert payload["pioreactor_unit"] == "unit4"
    assert payload["experiment"] == "exp1"
    assert isinstance(payload["assigned_at"], str)
    assert isinstance(payload["updated_at"], str)


@pytest.mark.usefixtures("assignment_sync")
def test_assignment_retry_republishes_after_broker_failure_without_repeating_reassignment(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    db = g._app_database
    db.execute("PRAGMA recursive_triggers = ON")
    triggers_path = Path(__file__).parents[3] / "packaging" / "shared-assets" / "sql" / "create_triggers.sql"
    db.executescript(triggers_path.read_text(encoding="utf-8"))
    db.execute(
        """
        INSERT INTO experiment_worker_assignments_history (pioreactor_unit, experiment, assigned_at)
        SELECT pioreactor_unit, experiment, assigned_at FROM experiment_worker_assignments
        WHERE pioreactor_unit = 'unit2'
        """
    )
    db.commit()
    publish = Mock(side_effect=[ConnectionRefusedError("MQTT unavailable"), None])
    stop = Mock()
    log = Mock()
    monkeypatch.setattr("pioreactor.web.api.publish", publish)
    monkeypatch.setattr("pioreactor.web.api.multicast_to_worker", stop)
    monkeypatch.setattr("pioreactor.web.api.publish_to_experiment_log", log)

    def history() -> list[dict]:
        return db.execute(
            "SELECT * FROM experiment_worker_assignments_history WHERE pioreactor_unit = 'unit2' ORDER BY assigned_at"
        ).fetchall()

    endpoint = "/api/experiments/exp2/workers"
    body = {"pioreactor_unit": "unit2"}
    first = client.put(endpoint, json=body)
    assert first.status_code == 503
    assignment = db.execute(
        "SELECT * FROM experiment_worker_assignments WHERE pioreactor_unit = 'unit2'"
    ).fetchone()
    assert assignment["experiment"] == "exp2"
    history_after_change = history()
    assert [row["experiment"] for row in history_after_change] == ["exp1", "exp2"]

    assert client.put(endpoint, json=body).status_code == 200
    assert history() == history_after_change
    assert publish.call_count == 2
    topic, payload = publish.call_args.args
    assert topic == "pioreactor/unit2/$experiment/assignment"
    assert publish.call_args.kwargs["retain"] is True
    assert publish.call_args.kwargs["qos"] == 1
    assert json.loads(payload)["experiment"] == "exp2"
    assert json.loads(payload)["assigned_at"] == assignment["assigned_at"]
    stop.assert_called_once_with("POST", "unit2", "/unit_api/jobs/stop", json={"experiment": "exp1"})
    log.assert_called_once()


@pytest.mark.usefixtures("assignment_sync")
def test_concurrent_reassignment_publishes_the_committed_assignments_in_order(
    fresh_app: Flask, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from flask import request

    database = tmp_path / "assignments.sqlite"
    with sqlite3.connect(database) as connection:
        g._app_database.backup(connection)
    monkeypatch.setattr("pioreactor.web.db.get_app_database_path", lambda: database)
    monkeypatch.setenv("RUN_PIOREACTOR", str(tmp_path))
    first_publish = Event()
    second_request = Event()
    second_publish = Event()
    retained: list[str] = []
    stop = Mock()
    monkeypatch.setattr("pioreactor.web.api.multicast_to_worker", stop)

    @fresh_app.before_request
    def observe_second_request() -> None:
        if request.path == "/api/experiments/exp3/workers":
            second_request.set()

    def publish(topic: str, payload: bytes, **kwargs: object) -> None:
        experiment = json.loads(payload)["experiment"]
        if experiment == "exp2":
            first_publish.set()
            assert second_request.wait(3)
            second_publish.wait(0.2)
        else:
            second_publish.set()
        retained.append(experiment)

    monkeypatch.setattr("pioreactor.web.api.publish", publish)

    def assign(experiment: str) -> int:
        with fresh_app.test_client() as client:
            return client.put(
                f"/api/experiments/{experiment}/workers", json={"pioreactor_unit": "unit2"}
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(assign, "exp2")
        assert first_publish.wait(3)
        second = executor.submit(assign, "exp3")
        assert first.result() == second.result() == 200
    assert retained == ["exp2", "exp3"]
    assert [call.kwargs["json"]["experiment"] for call in stop.call_args_list] == ["exp1", "exp2"]


@pytest.mark.usefixtures("assignment_sync")
def test_deleting_experiment_cannot_clear_the_next_retained_assignment(
    fresh_app: Flask, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from pioreactor.web import tasks

    database = tmp_path / "handoff.sqlite"
    with sqlite3.connect(database) as connection:
        g._app_database.backup(connection)
    monkeypatch.setattr("pioreactor.web.db.get_app_database_path", lambda: database)
    monkeypatch.setenv("RUN_PIOREACTOR", str(tmp_path))
    monkeypatch.setattr(tasks, "stop_experiment_jobs", Mock())
    monkeypatch.setattr(tasks, "clear_experiment_caches", Mock())
    monkeypatch.setattr(tasks, "delete_camera_stills_for_experiment", Mock())
    cleanup = Event()
    request_started = Event()
    published = Event()
    actions: list[str] = []

    @fresh_app.before_request
    def observe_assignment() -> None:
        request_started.set()

    def prune(topics: list[str]) -> None:
        assert "pioreactor/unit2/$experiment/assignment" in topics
        cleanup.set()
        assert request_started.wait(3)
        published.wait(0.2)
        actions.append("pruned exp1")

    def publish(topic: str, payload: bytes, **kwargs: object) -> None:
        assert topic == "pioreactor/unit2/$experiment/assignment"
        actions.append("published " + json.loads(payload)["experiment"])
        published.set()

    monkeypatch.setattr(tasks, "prune_retained_messages", prune)
    monkeypatch.setattr("pioreactor.web.api.publish", publish)
    monkeypatch.setattr("pioreactor.web.api.multicast_to_worker", Mock())

    def assign() -> int:
        with fresh_app.test_client() as client:
            return client.put("/api/experiments/exp2/workers", json={"pioreactor_unit": "unit2"}).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        deletion = executor.submit(
            tasks.delete_experiment_task.call_local, "exp1", "2023-10-01T12:00:00Z", []
        )
        assert cleanup.wait(3)
        assert executor.submit(assign).result(timeout=5) == 200
        assert deletion.result()["result"] is True
    assert actions == ["pruned exp1", "published exp2"]


@pytest.mark.usefixtures("assignment_sync")
def test_reassign_worker_to_experiment_stops_jobs_from_previous_experiment(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_multicast_post(
        method: str,
        endpoint: str,
        units: list[str],
        json: dict[str, object] | list[dict[str, object] | None] | None = None,
        **_kwargs,
    ) -> dict[str, object]:
        captured["endpoint"] = endpoint
        captured["units"] = units
        captured["json"] = json
        return {}

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fake_multicast_post)

    response = client.put("/api/experiments/exp2/workers", json={"pioreactor_unit": "unit2"})
    assert response.status_code == 200

    assert captured["endpoint"] == "/unit_api/jobs/stop"
    assert captured["units"] == ["unit2"]
    assert captured["json"] == {"experiment": "exp1"}

    response = client.get("/api/workers/unit2/experiment")
    assert response.status_code == 200
    data = response.get_json()
    assert data["experiment"] == "exp2"


def test_remove_worker_from_experiment(client) -> None:
    # Remove unit2 from exp1
    with capture_requests():
        response = client.delete("/api/experiments/exp1/workers/unit2")
    assert response.status_code == 200

    # Verify unit2 is no longer assigned to exp1
    response = client.get("/api/experiments/exp1/workers")
    data = response.get_json()
    units = [worker["pioreactor_unit"] for worker in data]
    assert "unit2" not in units


def test_open_worker_history_after_offline_leave_is_not_a_current_assignment(client: FlaskClient) -> None:
    from pioreactor.web.app import modify_app_db

    modify_app_db(
        "INSERT INTO experiment_worker_assignments_history (pioreactor_unit, experiment, assigned_at) "
        "VALUES (?, ?, ?)",
        ("unit4", "exp1", "2026-12-01T00:00:00Z"),
    )
    rows = client.get("/api/experiments/exp1/historical_worker_assignments").get_json()
    assert (
        next(row for row in rows if row["pioreactor_unit"] == "unit4")["is_currently_assigned_to_experiment"]
        == 0
    )


def test_all_existing_workers_ever_assigned_to_experiment_includes_unassigned_workers(client) -> None:
    from pioreactor.web.app import get_all_existing_workers_ever_assigned_to_experiment
    from pioreactor.web.app import modify_app_db

    assert set(get_all_existing_workers_ever_assigned_to_experiment("exp1")) == {"unit1", "unit2"}

    with capture_requests():
        response = client.delete("/api/experiments/exp1/workers/unit2")

    assert response.status_code == 200
    modify_app_db(
        """
        INSERT OR IGNORE INTO experiment_worker_assignments_history
            (pioreactor_unit, experiment, assigned_at, unassigned_at)
        VALUES (?, ?, ?, ?)
        """,
        ("unit2", "exp1", "2026-06-01T00:00:00Z", "2026-06-01T01:00:00Z"),
    )
    assert set(get_all_existing_workers_ever_assigned_to_experiment("exp1")) == {"unit1", "unit2"}
    assert set(get_all_existing_workers_ever_assigned_to_experiment("$experiment")) >= {"unit1", "unit2"}

    modify_app_db("DELETE FROM workers WHERE pioreactor_unit = ?", ("unit2",))

    assert get_all_existing_workers_ever_assigned_to_experiment("exp1") == ["unit1"]
    assert "unit2" not in get_all_existing_workers_ever_assigned_to_experiment("$experiment")


def test_remove_worker_from_experiment_publishes_retained_unassignment(
    client: FlaskClient, monkeypatch: MonkeyPatch, assignment_sync: Mock
) -> None:
    published: list[tuple[str, dict[str, object], dict[str, object]]] = []

    def capture_publish(topic: str, payload: bytes, **kwargs: object) -> None:
        published.append((topic, json.loads(payload), kwargs))

    monkeypatch.setattr("pioreactor.web.api.publish", capture_publish)

    with capture_requests():
        response = client.delete("/api/experiments/exp1/workers/unit2")

    assert response.status_code == 200
    assignment_sync.assert_called_once_with(
        "POST", "unit2", "/unit_api/cluster/sync_experiments", json={"leader": HOSTNAME}, timeout=10
    )
    assert len(published) == 1
    topic, payload, kwargs = published[0]
    assert topic == "pioreactor/unit2/$experiment/assignment"
    assert kwargs["retain"] is True
    assert kwargs["qos"] == 1
    assert payload["pioreactor_unit"] == "unit2"
    assert payload["experiment"] is None
    assert payload["assigned_at"] is None
    assert isinstance(payload["updated_at"], str)


def test_remove_worker_from_experiment_it_doesnt_belong_to(client) -> None:
    # Try to remove unit2 from an experiment it's not assigned to.
    response = client.delete("/api/experiments/exp99/workers/unit2")
    assert response.status_code == 404


def test_get_assignment_count(client) -> None:
    response = client.get("/api/experiments/assignment_count")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 3  # We have 3 experiments
    exp1 = next((item for item in data if item["experiment"] == "exp1"))
    exp2 = next((item for item in data if item["experiment"] == "exp2"))
    exp3 = next((item for item in data if item["experiment"] == "exp3"))
    assert exp1["worker_count"] == 2
    assert exp2["worker_count"] == 1
    assert exp3["worker_count"] == 1


def test_change_worker_status(client) -> None:
    # Deactivate unit3
    with capture_requests():
        response = client.put("/api/workers/unit3/is_active", json={"is_active": 0})
    assert response.status_code == 200

    # Verify the status change
    response = client.get("/api/workers/unit3")
    data = response.get_json()
    assert data["is_active"] == 0


def test_get_unit_labels(client) -> None:
    response = client.get("/api/experiments/exp1/unit_labels")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 2  # exp1 has labels for unit1 and unit2
    assert data["unit1"] == "Reactor 1"
    assert data["unit2"] == "Reactor 2"


def test_upsert_unit_labels(client) -> None:
    # Update label for unit1 in exp1
    response = client.patch(
        "/api/experiments/exp1/unit_labels",
        json={"unit": "unit1", "label": "Updated Reactor 1"},
    )
    assert response.status_code == 201

    # Verify the label update
    response = client.get("/api/experiments/exp1/unit_labels")
    data = response.get_json()
    assert data["unit1"] == "Updated Reactor 1"


def test_upsert_unit_labels_rejects_label_used_by_another_unit(client) -> None:
    response = client.put(
        "/api/experiments/exp1/unit_labels",
        json={"unit": "unit1", "label": "Reactor 2"},
    )
    assert response.status_code == 409
    assert "unit2" in response.get_json()["error"]

    response = client.get("/api/experiments/exp1/unit_labels")
    assert response.get_json()["unit1"] == "Reactor 1"


def test_get_logs_for_unit_and_experiment(client) -> None:
    from pioreactor.web.app import modify_app_db

    # Experiment logs are visible only during the unit's assignment window.
    modify_app_db(
        "INSERT INTO experiment_worker_assignments_history "
        "(experiment, pioreactor_unit, assigned_at, unassigned_at) VALUES (?, ?, ?, ?)",
        ("exp1", "unit1", "2023-10-01T12:00:00Z", "2023-10-01T13:00:00Z"),
    )
    response = client.get("/api/workers/unit1/experiments/exp1/logs")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 1  # Only one log entry for unit1 in exp1
    log = data[0]
    assert log["message"] == "Started mixing"
    assert log["level"] == "INFO"
    assert log["task"] == "stirring"
    assert log["pioreactor_unit"] == "unit1"
    assert log["experiment"] == "exp1"


def test_get_growth_rates(client, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2023, 10, 1, 14, tzinfo=UTC),
    )
    response = client.get("/api/experiments/exp1/time_series/growth_rates")
    assert response.status_code == 200
    data = response.get_json()
    assert data["series"] == ["unit1", "unit2"]
    assert [[point["y"] for point in series] for series in data["data"]] == [
        [0.01, 0.02],
        [0.0, 0.0],
    ]


def test_get_system_logs_filters_universal_experiment(client) -> None:
    from pioreactor.web.app import modify_app_db
    from pioreactor.whoami import UNIVERSAL_EXPERIMENT

    modify_app_db(
        "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            UNIVERSAL_EXPERIMENT,
            "unit1",
            "2023-10-04T12:00:00Z",
            "System event logged",
            "system",
            "INFO",
            "system",
        ),
    )

    response = client.get("/api/units/unit1/system_logs")
    assert response.status_code == 200
    data = response.get_json()
    assert any(row["message"] == "System event logged" for row in data)
    assert all(row["experiment"] == UNIVERSAL_EXPERIMENT for row in data)


def test_system_logs_query_can_use_new_image_index(client: FlaskClient) -> None:
    # INDEXED BY makes SQLite reject the endpoint's query if it cannot use the partial index.
    g._app_database.execute(
        "CREATE TEMP VIEW logs AS SELECT * FROM main.logs INDEXED BY logs_system_unit_level_timestamp_ix"
    )
    assert client.get("/api/units/unit1/system_logs").status_code == 200


def test_get_recent_logs_excludes_universal_experiment(client) -> None:
    from pioreactor.web.app import modify_app_db
    from pioreactor.whoami import UNIVERSAL_EXPERIMENT

    now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    modify_app_db(
        "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "exp1",
            "unit1",
            now,
            "Experiment-only event",
            "app",
            "INFO",
            "app",
        ),
    )
    modify_app_db(
        "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            UNIVERSAL_EXPERIMENT,
            "unit1",
            now,
            "Universal event",
            "app",
            "INFO",
            "app",
        ),
    )

    response = client.get("/api/experiments/exp1/recent_logs")
    assert response.status_code == 200
    data = response.get_json()

    assert any(row["message"] == "Experiment-only event" for row in data)
    assert all(row["message"] != "Universal event" for row in data)
    assert all(row["experiment"] == "exp1" for row in data)


@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/lines-test/recent_logs?lines=2",
        "/api/workers/unit1/experiments/lines-test/recent_logs?lines=2",
    ],
)
def test_get_recent_logs_honors_lines(client: FlaskClient, path: str) -> None:
    from pioreactor.web.app import modify_app_db

    now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for index in range(3):
        modify_app_db(
            "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "lines-test",
                "unit1",
                now,
                f"Event {index}",
                "app",
                "INFO",
                "app",
            ),
        )

    response = client.get(path)

    assert response.status_code == 200
    assert len(response.get_json()) == 2


@pytest.mark.parametrize(
    ("path", "parameter"),
    [
        ("/api/logs?skip=not-an-int", "skip"),
        ("/api/logs?skip=-1", "skip"),
        ("/api/experiments/exp1/recent_logs?lines=0", "lines"),
        ("/api/experiments/exp1/recent_logs?lines=101", "lines"),
        ("/api/experiments/exp1/recent_logs?lines=not-an-int", "lines"),
        ("/api/experiments/exp1/logs?min_level=verbose", "min_level"),
    ],
)
def test_log_query_parameter_validation_returns_structured_400(
    client: FlaskClient, path: str, parameter: str
) -> None:
    response = client.get(path)

    assert response.status_code == 400
    payload = response.get_json()
    assert parameter in payload["error"]
    assert payload["cause"]
    assert payload["remediation"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/api/experiments/exp1/logs?min_level=NOTICE", ["Error event", "Warning event", "Notice event"]),
        ("/api/logs?min_level=NOTICE&skip=1", ["Other experiment", "Warning event", "Notice event"]),
        ("/api/logs?min_level=ERROR", ["Error event"]),
    ],
)
def test_paginated_logs_filter_and_order(client: FlaskClient, path: str, expected: list[str]) -> None:
    from pioreactor.web.app import modify_app_db

    logs = [
        ("exp1", "2023-10-04T12:00:00Z", "Info event", "INFO"),
        ("exp1", "2023-10-04T12:01:00Z", "Notice event", "NOTICE"),
        ("exp1", "2023-10-04T12:02:00Z", "Warning event", "WARNING"),
        ("exp2", "2023-10-04T12:02:30Z", "Other experiment", "WARNING"),
        ("exp1", "2023-10-04T12:03:00Z", "Error event", "ERROR"),
    ]
    for experiment, timestamp, message, level in logs:
        modify_app_db(
            "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (experiment, "unit1", timestamp, message, "app", level, "app"),
        )

    response = client.get(path)

    assert response.status_code == 200
    assert [row["message"] for row in response.get_json()] == expected


def test_unit_logs_filter_levels_and_use_ordered_index_ranges(client: FlaskClient) -> None:
    db = g._app_database
    db.execute(
        "INSERT INTO experiment_worker_assignments_history (experiment, pioreactor_unit, assigned_at, unassigned_at)"
        " VALUES ('unit-logs', 'unit9', '2023-10-04T12:00:00Z', '2023-10-04T13:00:00Z')"
    )
    db.executemany(
        "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level) VALUES ('unit-logs', ?, ?, ?, 'app', ?)",
        [
            ("unit9", "2023-10-04T11:00:00Z", "Before assignment", "ERROR"),
            ("unit9", "2023-10-04T12:01:00Z", "Older error", "ERROR"),
            ("unit9", "2023-10-04T12:02:00Z", "Info", "INFO"),
            ("unit9", "2023-10-04T12:03:00Z", "Newer warning", "WARNING"),
            ("unit8", "2023-10-04T12:04:00Z", "Other unit", "ERROR"),
            ("unit9", "2023-10-04T14:00:00Z", "After unassignment", "ERROR"),
        ],
    )
    db.commit()
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    response = client.get("/api/workers/unit9/experiments/unit-logs/logs?min_level=WARNING")
    db.set_trace_callback(None)

    assert [row["message"] for row in response.get_json()] == ["Newer warning", "Older error"]

    query = next(statement for statement in statements if "FROM logs" in statement)
    details = "\n".join(row["detail"] for row in db.execute("EXPLAIN QUERY PLAN " + query))
    assert details.count("logs_exp_level_timestamp_ix (experiment=? AND level=?)") == 2
    assert "TEMP B-TREE" not in details


def test_manual_logs_reject_naive_timestamps(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    mqtt = FakeMQTTClient()
    monkeypatch.setattr("pioreactor.web.api.create_client", lambda: mqtt)
    response = client.post(
        "/api/workers/unit1/experiments/exp1/logs",
        json={"level": "INFO", "source": "ui", "timestamp": "2026-01-01T09:00:00", "message": "note"},
    )
    assert response.status_code == 400
    assert mqtt.published == []


@pytest.mark.parametrize(
    ("unit", "experiment", "targets"),
    [("unit1", "$experiment", ["unit1"]), ("$broadcast", "exp1", ["unit1", "unit2"])],
)
def test_manual_logs_publish_utc_timestamps(
    client: FlaskClient, monkeypatch: MonkeyPatch, unit: str, experiment: str, targets: list[str]
) -> None:
    mqtt = FakeMQTTClient()
    monkeypatch.setattr("pioreactor.web.api.create_client", lambda: mqtt)
    response = client.post(
        f"/api/workers/{unit}/experiments/{experiment}/logs",
        json={
            "level": "INFO",
            "source": "ui",
            "timestamp": "2026-01-01T09:00:00.777-05:00",
            "message": "note",
        },
    )
    assert response.status_code == 202
    assert sorted(t for t, _, _ in mqtt.published) == [
        f"pioreactor/{u}/{experiment}/logs/ui/info" for u in targets
    ]
    for _, payload, _ in mqtt.published:
        event = json.loads(payload)
        assert event["timestamp"] == "2026-01-01T14:00:00.777Z"


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("PUMP", ["Pump 2 stalled", "Added 1.0 mL with the media pump"]),
        ("dosing automation", ["Pump 2 stalled"]),
        ("dosing_automation", ["Pump 2 stalled"]),
        ("50%", ["Duty cycle 50%"]),
        ("a_b", []),
        ("  ", ["Pump 2 stalled", "Duty cycle 50%", "Added 1.0 mL with the media pump"]),
    ],
)
@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/search-exp/logs",
        "/api/logs",
        "/api/workers/unit9/experiments/search-exp/logs",
        "/api/units/unit9/logs",
        "/api/units/unit9/system_logs",
    ],
)
def test_paginated_logs_search(client: FlaskClient, path: str, q: str, expected: list[str]) -> None:
    from pioreactor.web.app import modify_app_db
    from pioreactor.whoami import UNIVERSAL_EXPERIMENT

    experiment = UNIVERSAL_EXPERIMENT if path.endswith("system_logs") else "search-exp"
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at) VALUES (?, ?)",
        ("search-exp", "2023-10-05T00:00:00Z"),
    )
    modify_app_db(
        "INSERT INTO experiment_worker_assignments_history "
        "(experiment, pioreactor_unit, assigned_at, unassigned_at) VALUES (?, ?, ?, ?)",
        ("search-exp", "unit9", "2023-10-05T00:00:00Z", None),
    )
    logs = [
        ("2023-10-05T12:00:00Z", "Added 1.0 mL with the media pump", "add_media"),
        ("2023-10-05T12:01:00Z", "Duty cycle 50%", "stirring"),
        ("2023-10-05T12:02:00Z", "Pump 2 stalled", "dosing_automation"),
    ]
    for timestamp, message, task in logs:
        modify_app_db(
            "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (experiment, "unit9", timestamp, message, "app", "INFO", task),
        )

    response = client.get(path, query_string={"q": q})

    assert response.status_code == 200
    assert [row["message"] for row in response.get_json() if row["pioreactor_unit"] == "unit9"] == expected


@pytest.mark.parametrize("search", ["", "pump"])
@pytest.mark.parametrize(
    ("experiment", "index"),
    [(None, "idx_logs_level_timestamp_desc"), ("exp1", "logs_exp_level_timestamp_ix")],
)
def test_paginated_logs_use_ordered_index_ranges(
    client: FlaskClient, monkeypatch: MonkeyPatch, experiment: str | None, index: str, search: str
) -> None:
    from pioreactor.web.api import get_levels_for_min_level

    levels = get_levels_for_min_level("DEBUG")
    query_app_db = Mock(return_value=[])
    monkeypatch.setattr("pioreactor.web.api.query_app_db", query_app_db)
    path = f"/api/experiments/{experiment}/logs" if experiment else "/api/logs"
    assert client.get(path, query_string={"min_level": "DEBUG", "q": search}).status_code == 200
    query, params = query_app_db.call_args.args
    plan = g._app_database.execute("EXPLAIN QUERY PLAN " + query, params)
    details = "\n".join(row["detail"] for row in plan)
    assert details.count(index) == len(levels)
    assert "TEMP B-TREE" not in details


@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/exp1/time_series/temperature_readings",
        "/api/workers/unit1/experiments/exp1/time_series/temperature_readings",
    ],
)
def test_time_series_target_points_validation_returns_400(client, path: str) -> None:
    response = client.get(f"{path}?target_points=0")
    assert response.status_code == 400


@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/exp1/time_series/liquid-_volumes/liquid_volume",
        "/api/experiments/exp1/time_series/liquid_volumes/liquid-_volume",
        "/api/workers/unit1/experiments/exp1/time_series/liquid-_volumes/liquid_volume",
        "/api/workers/unit1/experiments/exp1/time_series/liquid_volumes/liquid-_volume",
    ],
)
def test_fallback_time_series_rejects_invalid_sql_identifiers(client: FlaskClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 400
    assert response.get_json()["error"].startswith("Invalid SQLite identifier")


@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/exp1/time_series/stirring_rates/measured_rpm",
        "/api/workers/unit1/experiments/exp1/time_series/stirring_rates/measured_rpm",
    ],
)
def test_fallback_time_series_accepts_valid_sql_identifiers(client: FlaskClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 200


@pytest.mark.parametrize(
    ("query", "parameter"),
    [
        ("lookback=-1", "lookback"),
        ("lookback=nan", "lookback"),
        ("lookback=not-a-number", "lookback"),
        ("target_points=1000001", "target_points"),
        ("target_points=not-an-int", "target_points"),
    ],
)
def test_time_series_query_parameter_validation_returns_structured_400(
    client: FlaskClient, query: str, parameter: str
) -> None:
    response = client.get(f"/api/experiments/exp1/time_series/growth_rates?{query}")

    assert response.status_code == 400
    payload = response.get_json()
    assert parameter in payload["error"]
    assert payload["cause"]
    assert payload["remediation"]


def test_time_series_accepts_frontend_raw_point_limit(client: FlaskClient) -> None:
    response = client.get(
        "/api/experiments/no-data/time_series/growth_rates?lookback=4&target_points=1000000"
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/experiments/exp1/time_series/growth_rates",
        "/api/workers/unit1/experiments/exp1/time_series/growth_rates/rate",
    ],
)
def test_time_series_negotiates_gzip(client: FlaskClient, path: str) -> None:
    g._app_database.executemany(
        "INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate) VALUES ('exp1', 'unit1', ?, ?)",
        [(f"2023-10-01T14:{minute:02d}:00Z", 0.1) for minute in range(60)],
    )
    path += "?lookback=1000000"
    plain = client.get(path)
    compressed = client.get(path, headers={"Accept-Encoding": "br, gzip"})
    assert compressed.status_code == plain.status_code == 200
    assert "Content-Encoding" not in plain.headers
    assert compressed.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(compressed.data) == plain.data
    assert compressed.content_length == len(compressed.data) < len(plain.data)
    assert compressed.headers["Cache-Control"] == plain.headers["Cache-Control"]
    for response in (plain, compressed):
        assert response.mimetype == "application/json"
        assert "Accept-Encoding" in response.vary

    for encoding in ("br", "gzip;q=0, *;q=1", "gzip;q=0.5, identity;q=1"):
        response = client.get(path, headers={"Accept-Encoding": encoding})
        assert "Content-Encoding" not in response.headers
        assert response.data == plain.data


def test_small_time_series_uses_identity_when_acceptable(client: FlaskClient) -> None:
    path = "/api/experiments/no-data/time_series/growth_rates"
    plain = client.get(path, headers={"Accept-Encoding": "gzip"})
    assert plain.get_json() == {"series": [], "data": []}
    assert "Content-Encoding" not in plain.headers

    compressed = client.get(path, headers={"Accept-Encoding": "gzip, identity;q=0"})
    assert gzip.decompress(compressed.data) == plain.data
    assert client.get(path, headers={"Accept-Encoding": "*;q=0"}).status_code == 406


@pytest.mark.parametrize(
    "started_at, expected_media_rate",
    [("2025-12-31T22:00:00.000Z", 2.0), ("2025-12-31T20:00:00.000Z", 12.0)],
)
def test_media_rates_respect_experiment_start_and_three_hour_window(
    client: FlaskClient, monkeypatch: MonkeyPatch, started_at: str, expected_media_rate: float
) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr("pioreactor.web.api.current_utc_datetime", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    experiment = "media-rate-cutoff-test"
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES (?, '2025-12-30T00:00:00.000Z', ?)",
        (experiment, started_at),
    )
    for timestamp, event, volume in [
        ("2025-12-31T20:30:00.000Z", "add_media", 300.0),
        ("2025-12-31T21:30:00.000Z", "add_media", 30.0),
        ("2025-12-31T22:30:00.000Z", "add_media", 6.0),
        ("2025-12-31T23:00:00.000Z", "add_alt_media", 3.0),
    ]:
        modify_app_db(
            "INSERT INTO dosing_events (experiment, pioreactor_unit, timestamp, event, volume_change_ml) "
            "VALUES (?, ?, ?, ?, ?)",
            (experiment, "unit-a", timestamp, event, volume),
        )

    response = client.get(f"/api/experiments/{experiment}/media_rates")
    assert response.status_code == 200
    expected = {"mediaRate": expected_media_rate, "altMediaRate": 1.0}
    assert response.get_json() == {"unit-a": expected, "all": expected}


def test_time_series_accepts_zero_lookback(client: FlaskClient) -> None:
    response = client.get("/api/experiments/no-data/time_series/growth_rates?lookback=0")

    assert response.status_code == 200


@pytest.mark.parametrize("prefix", ["/api", "/api/workers/unit-a"])
@pytest.mark.parametrize("source", ["growth_rates", "growth_rates/rate"])
@pytest.mark.parametrize("target_points", [1, 3, 10])
@pytest.mark.parametrize("lookback", [1, 4])
def test_time_series_excludes_readings_at_or_before_experiment_start(
    client: FlaskClient,
    monkeypatch: MonkeyPatch,
    prefix: str,
    source: str,
    target_points: int,
    lookback: int,
) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    experiment = "creation-cutoff-test"
    started_at = "2025-12-31T22:00:00.000Z"
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES (?, '2025-12-30T00:00:00.000Z', ?)",
        (experiment, started_at),
    )
    timestamps = [
        "2025-12-31T21:00:00.000Z",
        started_at,
        "2025-12-31T22:30:00.000Z",
        "2025-12-31T23:00:00.000Z",
        "2025-12-31T23:15:00.000Z",
        "2025-12-31T23:30:00.000Z",
        "2025-12-31T23:45:00.000Z",
    ]
    for timestamp in timestamps:
        modify_app_db(
            "INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate) VALUES (?, ?, ?, ?)",
            (experiment, "unit-a", timestamp, 0.1),
        )

    response = client.get(
        f"{prefix}/experiments/{experiment}/time_series/{source}"
        f"?lookback={lookback}&target_points={target_points}"
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["series"] == ["unit-a"]
    points = payload["data"][0]
    cutoff = "2025-12-31T23:00:00.000Z" if lookback == 1 else started_at
    assert 0 < len(points) <= target_points
    assert all(point["x"] > cutoff for point in points)
    if target_points == 10:
        assert [point["x"] for point in points] == [ts for ts in timestamps if ts > cutoff]


def test_time_series_uses_canonical_timestamp_bounds(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?1, ?2, ?2, ?3)",
        ("time-series-bounds-test", "2025-12-31T22:00:00.000Z", ""),
    )

    for timestamp in (
        "2025-12-31T22:00:00.000Z",
        "2025-12-31T23:00:00.000Z",
        "2026-01-01T00:00:00.000Z",
    ):
        modify_app_db(
            """
            INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate)
            VALUES (?, ?, ?, ?)
            """,
            ("time-series-bounds-test", "unit-a", timestamp, 0.1),
        )

    response = client.get(
        "/api/experiments/time-series-bounds-test/time_series/growth_rates" "?lookback=2&target_points=10"
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "series": ["unit-a"],
        "data": [
            [
                {"x": "2025-12-31T23:00:00.000Z", "y": 0.1},
                {"x": "2026-01-01T00:00:00.000Z", "y": 0.1},
            ]
        ],
    }


@pytest.mark.parametrize("target_points", [30, 60])
def test_time_series_does_not_materialize_each_point_in_python(
    client: FlaskClient, monkeypatch: MonkeyPatch, target_points: int
) -> None:
    db = g._app_database
    db.executemany(
        "INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate) "
        "VALUES ('exp1', 'unit-a', ?, ?)",
        [(f"2023-10-01T14:{minute:02d}:00.000Z", minute / 100) for minute in range(60)],
    )
    row_factory = Mock(wraps=db.row_factory)
    monkeypatch.setattr(db, "row_factory", row_factory)

    response = client.get(
        "/api/workers/unit-a/experiments/exp1/time_series/growth_rates",
        query_string={"lookback": 1_000_000, "target_points": target_points},
    )

    assert response.status_code == 200
    assert len(response.get_json()["data"][0]) == target_points
    assert row_factory.call_count < target_points


@pytest.mark.parametrize(
    ("target_points", "expected"),
    [
        (4, [None, 0.0000001, 123456789.1234567, None]),
        (3, [None, 123456789.1234567, None]),
        (1, [None]),
    ],
)
def test_time_series_preserves_numeric_precision_and_encodes_infinities_as_null(
    client: FlaskClient, target_points: int, expected: list[float | None]
) -> None:
    g._app_database.executemany(
        "INSERT INTO od_readings_filtered (experiment, pioreactor_unit, timestamp, normalized_od_reading) "
        "VALUES ('exp1', 'unit-a', ?, ?)",
        [
            ("2023-10-01T14:00:00.000Z", float("inf")),
            ("2023-10-01T14:01:00.000Z", 0.00000012),
            ("2023-10-01T14:02:00.000Z", 123456789.1234567),
            ("2023-10-01T14:03:00.000Z", float("-inf")),
        ],
    )

    response = client.get(
        "/api/workers/unit-a/experiments/exp1/time_series/od_readings_filtered",
        query_string={"lookback": 1_000_000, "target_points": target_points},
    )

    assert response.status_code == 200
    assert [point["y"] for point in response.get_json()["data"][0]] == expected


def test_time_series_returns_all_rows_at_target_points_and_downsamples_above(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?1, ?2, ?2, ?3)",
        ("time-series-boundary", "2025-12-31T12:00:00.000Z", ""),
    )

    # channel 1 has exactly target_points rows; channel 2 has one more.
    for channel, n_rows in ((1, 4), (2, 5)):
        for minute in range(n_rows):
            modify_app_db(
                """
                INSERT INTO od_readings (experiment, pioreactor_unit, timestamp, od_reading, angle, channel)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "time-series-boundary",
                    "unit-a",
                    f"2025-12-31T23:{minute * 10:02}:00.000Z",
                    minute + 0.123456789,
                    90,
                    channel,
                ),
            )

    response = client.get(
        "/api/experiments/time-series-boundary/time_series/od_readings?lookback=2&target_points=4"
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["series"] == ["unit-a-1", "unit-a-2"]
    assert data["data"][0] == [
        {"x": f"2025-12-31T23:{minute * 10:02}:00.000Z", "y": round(minute + 0.123456789, 7)}
        for minute in range(4)
    ]
    downsampled = data["data"][1]
    assert len(downsampled) == 4
    assert downsampled[0] == {"x": "2025-12-31T23:00:00.000Z", "y": 0.1234568}
    assert downsampled[-1] == {"x": "2025-12-31T23:40:00.000Z", "y": 4.1234568}


def test_time_series_uses_actual_data_duration_and_requested_point_ceiling(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?1, ?2, ?2, ?3)",
        ("time-series-test", "2025-12-31T11:00:00.000Z", ""),
    )

    for hour in range(12, 23):
        modify_app_db(
            """
            INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate)
            VALUES (?, ?, ?, ?)
            """,
            ("time-series-test", "unit-a", f"2025-12-31T{hour:02}:00:00.000Z", hour / 100),
        )

    for hour in (18, 20, 22):
        modify_app_db(
            """
            INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate)
            VALUES (?, ?, ?, ?)
            """,
            ("time-series-test", "unit-b", f"2025-12-31T{hour:02}:00:00.000Z", hour / 100),
        )

    for timestamp in (
        "2025-12-31T12:00:00.000Z",
        "2025-12-31T12:01:00.000Z",
        "2025-12-31T12:02:00.000Z",
        "2025-12-31T22:00:00.000Z",
        "2025-12-31T22:01:00.000Z",
        "2025-12-31T22:02:00.000Z",
    ):
        modify_app_db(
            """
            INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate)
            VALUES (?, ?, ?, ?)
            """,
            ("time-series-test", "unit-c", timestamp, 0.1),
        )

    response = client.get(
        "/api/experiments/time-series-test/time_series/growth_rates?lookback=20&target_points=4"
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["series"] == ["unit-a", "unit-b", "unit-c"]
    assert [[point["x"] for point in series] for series in data["data"]] == [
        [
            "2025-12-31T12:00:00.000Z",
            "2025-12-31T16:00:00.000Z",
            "2025-12-31T19:00:00.000Z",
            "2025-12-31T22:00:00.000Z",
        ],
        [
            "2025-12-31T18:00:00.000Z",
            "2025-12-31T20:00:00.000Z",
            "2025-12-31T22:00:00.000Z",
        ],
        [
            "2025-12-31T12:00:00.000Z",
            "2025-12-31T22:00:00.000Z",
            "2025-12-31T22:02:00.000Z",
        ],
    ]

    short_lookback_response = client.get(
        "/api/workers/unit-a/experiments/time-series-test/time_series/growth_rates"
        "?lookback=2.5&target_points=4"
    )

    assert short_lookback_response.status_code == 200
    assert short_lookback_response.get_json() == {
        "series": ["unit-a"],
        "data": [[{"x": "2025-12-31T22:00:00.000Z", "y": 0.22}]],
    }

    latest_response = client.get(
        "/api/experiments/time-series-test/time_series/growth_rates?lookback=20&target_points=1"
    )

    assert latest_response.status_code == 200
    assert [[point["x"] for point in series] for series in latest_response.get_json()["data"]] == [
        ["2025-12-31T22:00:00.000Z"],
        ["2025-12-31T22:00:00.000Z"],
        ["2025-12-31T22:02:00.000Z"],
    ]


def test_time_series_downsampling_orders_late_readings_and_picks_each_row_once(client: FlaskClient) -> None:
    g._app_database.executemany(
        "INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate) "
        "VALUES ('exp1', 'unit-a', ?, ?)",
        [
            ("2023-10-01T14:10:00.000Z", 0.3),
            ("2023-10-01T14:00:00.000Z", 0.1),
            ("2023-10-01T14:09:00.000Z", 0.2),
            ("2023-10-01T14:09:00.000Z", 0.9),
            ("2023-10-01T14:10:00.000Z", 0.4),
        ],
    )

    response = client.get(
        "/api/workers/unit-a/experiments/exp1/time_series/growth_rates",
        query_string={"lookback": 1_000_000, "target_points": 4},
    )

    # Both interior targets select the first reading at 14:09.
    assert response.status_code == 200
    assert response.get_json()["data"][0] == [
        {"x": "2023-10-01T14:00:00.000Z", "y": 0.1},
        {"x": "2023-10-01T14:09:00.000Z", "y": 0.2},
        {"x": "2023-10-01T14:10:00.000Z", "y": 0.3},
    ]


def test_time_series_partitions_channel_sources(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?1, ?2, ?2, ?3)",
        ("time-series-od-test", "2025-12-31T11:00:00.000Z", ""),
    )

    for channel in (1, 2):
        for hour in range(12, 17):
            modify_app_db(
                """
                INSERT INTO od_readings (
                    experiment, pioreactor_unit, timestamp, od_reading, angle, channel
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "time-series-od-test",
                    "unit-a",
                    f"2025-12-31T{hour:02}:00:00.000Z",
                    channel + hour / 100,
                    90,
                    channel,
                ),
            )

    response = client.get(
        "/api/experiments/time-series-od-test/time_series/od_readings" "?lookback=20&target_points=3"
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "series": ["unit-a-1", "unit-a-2"],
        "data": [
            [
                {"x": "2025-12-31T12:00:00.000Z", "y": 1.12},
                {"x": "2025-12-31T14:00:00.000Z", "y": 1.14},
                {"x": "2025-12-31T16:00:00.000Z", "y": 1.16},
            ],
            [
                {"x": "2025-12-31T12:00:00.000Z", "y": 2.12},
                {"x": "2025-12-31T14:00:00.000Z", "y": 2.14},
                {"x": "2025-12-31T16:00:00.000Z", "y": 2.16},
            ],
        ],
    }


@pytest.mark.parametrize(
    ("route", "insert_statement", "insert_args", "expected_series", "expected_y"),
    [
        (
            "growth_rates",
            """
            INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate)
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.1234567),
            "unit-a",
            0.12346,
        ),
        (
            "temperature_readings",
            """
            INSERT INTO temperature_readings (
                experiment, pioreactor_unit, timestamp, temperature_c
            )
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 20.126),
            "unit-a",
            20.13,
        ),
        (
            "od_readings_filtered",
            """
            INSERT INTO od_readings_filtered (
                experiment, pioreactor_unit, timestamp, normalized_od_reading
            )
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.123456789),
            "unit-a",
            0.1234568,
        ),
        (
            "od_readings",
            """
            INSERT INTO od_readings (
                experiment, pioreactor_unit, timestamp, od_reading, angle, channel
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.123456789, 90, 1),
            "unit-a-1",
            0.1234568,
        ),
        (
            "od_readings_fused",
            """
            INSERT INTO od_readings_fused (experiment, pioreactor_unit, timestamp, od_reading)
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.123456789),
            "unit-a",
            0.1234568,
        ),
        (
            "raw_od_readings",
            """
            INSERT INTO raw_od_readings (
                experiment, pioreactor_unit, timestamp, od_reading, channel
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.123456789, 1),
            "unit-a-1",
            0.1234568,
        ),
        (
            "liquid_volumes/liquid_volume",
            """
            INSERT INTO liquid_volumes (experiment, pioreactor_unit, timestamp, liquid_volume)
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 14.1234),
            "unit-a",
            14.1234,
        ),
        (
            "alt_media_fractions/alt_media_fraction",
            """
            INSERT INTO alt_media_fractions (experiment, pioreactor_unit, timestamp, alt_media_fraction)
            VALUES (?, ?, ?, ?)
            """,
            ("source-test", "unit-a", "2025-12-31T22:00:00.000Z", 0.1234),
            "unit-a",
            0.1234,
        ),
    ],
)
def test_built_in_time_series_source_configuration(
    client: FlaskClient,
    monkeypatch: MonkeyPatch,
    route: str,
    insert_statement: str,
    insert_args: tuple[object, ...],
    expected_series: str,
    expected_y: float,
) -> None:
    from pioreactor.web.app import modify_app_db

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    modify_app_db(
        "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?1, ?2, ?2, ?3)",
        ("source-test", "2025-12-31T12:00:00.000Z", ""),
    )
    modify_app_db(insert_statement, insert_args)

    response = client.get(f"/api/experiments/source-test/time_series/{route}?lookback=20&target_points=3")

    assert response.status_code == 200
    assert response.get_json() == {
        "series": [expected_series],
        "data": [[{"x": "2025-12-31T22:00:00.000Z", "y": expected_y}]],
    }


def test_create_experiment(client) -> None:
    # Create a new experiment
    response = client.post(
        "/api/experiments",
        json={
            "experiment": "exp4",
            "created_at": "2023-10-04T12:00:00Z",
            "description": "Fourth experiment",
            "tags": ["seed", "project-x", "seed"],
            "delta_hours": 0,
            "worker_count": 0,
        },
    )
    assert response.status_code == 201  # Created
    data = response.get_json()
    assert data["tags"] == ["seed", "project-x"]
    assert data["started_at"] == data["created_at"]

    # Verify the experiment exists
    response = client.get("/api/experiments/exp4")
    assert response.status_code == 200
    data = response.get_json()
    assert data["experiment"] == "exp4"
    assert data["description"] == "Fourth experiment"
    assert data["tags"] == ["seed", "project-x"]
    assert data["worker_count"] == 0


@pytest.mark.parametrize("description_payload", [None, "omitted"])
def test_create_experiment_normalizes_missing_description_to_empty_string(
    client, description_payload: str | None
) -> None:
    payload: dict[str, object] = {"experiment": f"exp-with-{description_payload}-description"}
    if description_payload != "omitted":
        payload["description"] = description_payload

    response = client.post("/api/experiments", json=payload)

    assert response.status_code == 201
    assert response.get_json()["description"] == ""


def test_create_duplicate_experiment(client) -> None:
    # Try to create an experiment with a duplicate name 'exp1'
    response = client.post(
        "/api/experiments",
        json={
            "experiment": "exp1",
            "description": "Duplicate experiment",
        },
    )
    assert response.status_code == 409


def test_delete_experiment_endpoint_schedules_task(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as api

    class DummyTask:
        id = "delete-experiment-task"

    captured: dict[str, object] = {}

    def fake_delete_experiment_task(experiment: str, created_at: str, units: list[str]) -> DummyTask:
        captured["experiment"] = experiment
        captured["created_at"] = created_at
        captured["units"] = units
        return DummyTask()

    monkeypatch.setattr(api.tasks, "delete_experiment_task", fake_delete_experiment_task)
    monkeypatch.setattr(api, "HOSTNAME", "leader")
    # unit2 was unassigned, unit3 left and rejoined, unit4 knew a prior run of exp1.
    db = g._app_database
    db.execute("DELETE FROM experiment_worker_assignments WHERE pioreactor_unit='unit2'")
    db.execute("UPDATE workers SET added_at='2023-11-01' WHERE pioreactor_unit='unit3'")
    db.execute("UPDATE workers SET added_at='2023-08-01' WHERE pioreactor_unit='unit4'")
    db.executescript(
        """INSERT INTO experiment_worker_assignments_history
           (pioreactor_unit, experiment, assigned_at, unassigned_at) VALUES
           ('unit2', 'exp1', '2023-10-02', '2023-10-03'),
           ('unit2', 'exp1', '2023-10-04', '2023-10-05'),
           ('unit3', 'exp1', '2023-10-06', '2023-10-07'),
           ('unit4', 'exp1', '2023-09-01', '2023-09-02');"""
    )

    response = client.delete("/api/experiments/exp1")

    assert response.status_code == 202
    assert response.get_json()["task_id"] == "delete-experiment-task"
    assert captured == {
        "experiment": "exp1",
        "created_at": "2023-10-01T12:00:00Z",
        "units": ["leader", "unit1", "unit2"],
    }
    assert client.delete("/api/experiments/exp0").status_code == 202
    assert captured["units"] == ["leader"]


def test_delete_experiment_endpoint_returns_404_without_scheduling_task(
    client, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as api

    def fail_delete_experiment_task(experiment: str, created_at: str, units: list[str]) -> None:
        raise AssertionError("delete task should not be scheduled")

    monkeypatch.setattr(api.tasks, "delete_experiment_task", fail_delete_experiment_task)

    response = client.delete("/api/experiments/not-real")

    assert response.status_code == 404


def test_update_experiment(client) -> None:
    # Update an existing experiment
    response = client.patch(
        "/api/experiments/exp2",
        json={
            "description": "Updated second experiment",
            "tags": ["project-beta", "  follow-up ", "PROJECT-BETA", ""],
        },
    )
    assert response.status_code == 200  # OK
    data = response.get_json()
    assert data["tags"] == ["project-beta", "follow-up"]

    # Verify the updates
    response = client.get("/api/experiments/exp2")
    data = response.get_json()
    assert data["description"] == "Updated second experiment"
    assert data["tags"] == ["project-beta", "follow-up"]


def test_update_start_time_preserves_creation_order_and_normalizes_timezone(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    log = Mock()
    monkeypatch.setattr("pioreactor.web.api.publish_to_experiment_log", log)
    original = client.get("/api/experiments/exp1").get_json()
    order = [row["experiment"] for row in client.get("/api/experiments").get_json()]
    response = client.patch("/api/experiments/exp1", json={"started_at": "2026-10-31T09:30:00-04:00"})
    assert response.status_code == 200
    updated = response.get_json()
    assert updated["started_at"] == "2026-10-31T13:30:00.000Z"
    assert updated["created_at"] == original["created_at"]
    assert updated["description"] == original["description"]
    assert updated["tags"] == original["tags"]
    assert updated["delta_hours"] != original["delta_hours"]
    assert client.get("/api/experiments/exp1").get_json() == updated
    assert [row["experiment"] for row in client.get("/api/experiments").get_json()] == order
    assert client.get("/api/experiments/latest").get_json()["experiment"] == "exp3"
    log.assert_called_once()
    assert original["started_at"] in log.call_args.args[0]
    # Moving the start backward restores access to earlier readings without rewriting creation.
    response = client.patch("/api/experiments/exp1", json={"started_at": original["started_at"]})
    assert response.status_code == 200
    assert response.get_json()["created_at"] == original["created_at"]


@pytest.mark.parametrize("started_at", [None, "", "not-a-date", "2026-10-31T09:30:00"])
def test_update_experiment_rejects_invalid_start_time(client: FlaskClient, started_at: str | None) -> None:
    original = client.get("/api/experiments/exp1").get_json()
    response = client.patch(
        "/api/experiments/exp1", json={"started_at": started_at, "description": "must not be saved"}
    )
    assert response.status_code == 400
    assert client.get("/api/experiments/exp1").get_json() == original


def test_get_experiments_includes_tags_and_worker_count(client) -> None:
    response = client.get("/api/experiments")

    assert response.status_code == 200
    data = response.get_json()
    exp3 = next(item for item in data if item["experiment"] == "exp3")
    exp0 = next(item for item in data if item["experiment"] == "exp0")
    assert exp3["worker_count"] == 1
    assert exp3["tags"] == ["media: Rich media", "organism: Bacteria", "archive", "fermentation", "priority"]
    assert exp0["worker_count"] == 0
    assert exp0["tags"] == []


def test_update_experiment_tags_only(client) -> None:
    response = client.patch(
        "/api/experiments/exp1",
        json={
            "tags": ["RNA", "screening", "rna", "scale-up"],
        },
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["description"] == "First experiment"
    assert data["tags"] == ["RNA", "screening", "scale-up"]


def test_update_nonexistent_experiment(client) -> None:
    # Try to update an experiment that doesn't exist
    response = client.patch(
        "/api/experiments/nonexistent_exp",
        json={
            "description": "This should fail",
        },
    )
    assert response.status_code == 404  # Not Found


def test_update_experiment_with_invalid_tags_payload(client) -> None:
    response = client.patch(
        "/api/experiments/exp1",
        json={
            "tags": "project-a",
        },
    )

    assert response.status_code == 400


def test_update_experiment_can_clear_description(client) -> None:
    response = client.patch(
        "/api/experiments/exp1",
        json={"description": None},
    )

    assert response.status_code == 200
    assert response.get_json()["description"] == ""


def test_update_experiment_requires_a_supported_field(client) -> None:
    response = client.patch("/api/experiments/exp1", json={})

    assert response.status_code == 400
    assert response.get_json()["error"] == "Missing description, tags or started_at"


def test_experiment_chart_preferences_default_to_config(client) -> None:
    response = client.get("/api/experiments/exp1/chart_preferences")

    assert response.status_code == 200
    assert response.get_json() == {
        "overview_chart_keys": None,
        "pioreactor_chart_keys": None,
        "overview_unit_colors": {},
    }


def test_update_experiment_chart_preferences(client, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.web.api.load_chart_descriptors",
        lambda: [
            structs.ChartDescriptor(
                chart_key="optical_density",
                data_source="od_readings",
                title="Optical density",
                source="app",
                y_axis_label="Reading",
                fixed_decimals=3,
            ),
            structs.ChartDescriptor(
                chart_key="temperature",
                data_source="temperature_readings",
                title="Temperature",
                source="app",
                y_axis_label="Temperature",
                fixed_decimals=1,
            ),
        ],
    )

    response = client.patch(
        "/api/experiments/exp1/chart_preferences",
        json={
            "overview_chart_keys": ["optical_density", "temperature"],
            "pioreactor_chart_keys": [],
        },
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "overview_chart_keys": ["optical_density", "temperature"],
        "pioreactor_chart_keys": [],
        "overview_unit_colors": {},
    }
    assert client.get("/api/experiments/exp1/chart_preferences").get_json() == response.get_json()


def test_reset_experiment_chart_preferences_to_config(client, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.web.api.load_chart_descriptors",
        lambda: [
            structs.ChartDescriptor(
                chart_key="temperature",
                data_source="temperature_readings",
                title="Temperature",
                source="app",
                y_axis_label="Temperature",
                fixed_decimals=1,
            )
        ],
    )
    client.patch(
        "/api/experiments/exp1/chart_preferences",
        json={"overview_chart_keys": ["temperature"]},
    )

    response = client.patch(
        "/api/experiments/exp1/chart_preferences",
        json={"overview_chart_keys": None},
    )

    assert response.status_code == 200
    assert response.get_json()["overview_chart_keys"] is None


def test_overview_unit_colors_replace_previous_choices(client) -> None:
    response = client.patch(
        "/api/experiments/exp1/chart_preferences",
        json={"overview_unit_colors": {"unit1": "#58502F", "unit2": "#CC3311"}},
    )
    assert response.status_code == 200
    assert response.get_json()["overview_unit_colors"] == {"unit1": "#58502F", "unit2": "#CC3311"}

    response = client.patch(
        "/api/experiments/exp1/chart_preferences",
        json={"overview_unit_colors": {"unit2": "#0077BB"}},
    )
    assert response.get_json()["overview_unit_colors"] == {"unit2": "#0077BB"}
    assert response.get_json()["overview_chart_keys"] is None
    assert client.get("/api/experiments/exp1/chart_preferences").get_json() == response.get_json()


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({}, "Missing chart preferences"),
        (
            {"overview_chart_keys": ["temperature", "temperature"]},
            "Chart selections contain duplicates",
        ),
        (
            {"overview_chart_keys": ["not-a-chart"]},
            "Chart selection contains unavailable charts",
        ),
        ({"overview_unit_colors": {"unit1": "red"}}, "Line colors must be hex colors"),
    ],
)
def test_reject_invalid_experiment_chart_preferences(
    client,
    monkeypatch: MonkeyPatch,
    payload: dict[str, object],
    expected_error: str,
) -> None:
    monkeypatch.setattr(
        "pioreactor.web.api.load_chart_descriptors",
        lambda: [
            structs.ChartDescriptor(
                chart_key="temperature",
                data_source="temperature_readings",
                title="Temperature",
                source="app",
                y_axis_label="Temperature",
                fixed_decimals=1,
            )
        ],
    )

    response = client.patch("/api/experiments/exp1/chart_preferences", json=payload)

    assert response.status_code == 400
    assert response.get_json()["error"] == expected_error


def test_create_experiment_missing_fields(client) -> None:
    # Try to create an experiment without required fields
    response = client.post(
        "/api/experiments",
        json={
            # Missing 'experiment' name
            "description": "No name experiment",
        },
    )
    assert response.status_code == 400  # Bad Request


@pytest.mark.parametrize(
    ("experiment_name", "expected_error"),
    [
        ("current", "Experiment name cannot be 'current'"),
        ("latest", "Experiment name cannot be 'latest'"),
        ("Latest", "Experiment name cannot be 'latest'"),
        ("_testing_exp", "Experiment name cannot start with '_testing'"),
        (
            "bad/name",
            "Experiment name cannot contain special characters (#, $, %, +, /, ?, \\)",
        ),
        (
            "bad?name",
            "Experiment name cannot contain special characters (#, $, %, +, /, ?, \\)",
        ),
        (["exp4"], "Invalid request body."),
    ],
)
def test_create_experiment_rejects_invalid_names(
    client: FlaskClient, experiment_name: object, expected_error: str
) -> None:
    response = client.post("/api/experiments", json={"experiment": experiment_name})

    assert response.status_code == 400
    assert response.get_json()["error"] == expected_error


@pytest.mark.parametrize("experiment_name", ["condition A&B", "condition=A"])
def test_experiment_names_keep_non_delimiting_url_characters(experiment_name: str) -> None:
    import pioreactor.web.api as mod

    assert mod._validate_experiment_name(experiment_name) == experiment_name


def test_404_for_unknown_api(client) -> None:
    response = client.get("/api/this-doesnt-exist")
    assert response.status_code == 404

    response = client.get("/unit_api/this-doesnt-exist")
    assert response.status_code == 404

    response = client.get("/this-doesnt-exist")
    assert response.status_code == 404


def test_removed_config_files_api_returns_404(client) -> None:
    response = client.get("/api/config/files/not-a-config.txt")
    assert response.status_code == 404


def test_get_config_for_broadcast_uses_worker_merged_config(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor.web.app import HOSTNAME

    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text(
        "[cluster.topology]\nleader_hostname=leader\nleader_address=leader.local\n[mqtt]\nbroker_address=leader.local\n[shared]\nvalue=global\n",
        encoding="utf-8",
    )
    (dot_pioreactor / "unit_config.ini").write_text("[shared]\nvalue=leader\n", encoding="utf-8")

    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    monkeypatch.setattr("pioreactor.web.api.get_all_units", lambda: [HOSTNAME, "unit1", "unit2"])
    monkeypatch.setattr(
        "pioreactor.web.cache.multicast_get_with_leader_cache",
        lambda *_args, **_kwargs: {
            "unit1": {"ok": True, "unit": "unit1", "value": {"shared": {"value": "unit1"}}},
            "unit2": {
                "ok": False,
                "unit": "unit2",
                "error": {
                    "kind": "connection_error",
                    "message": "Could not reach unit2.",
                    "remediation": "Check that unit2 is online and retry.",
                },
                "status_code": None,
                "retryable": True,
            },
        },
    )
    response = client.get("/api/config/units/$broadcast")
    assert response.status_code == 200

    data = response.get_json()
    assert data["configs"][HOSTNAME]["shared"]["value"] == "leader"
    assert data["configs"]["unit1"]["shared"]["value"] == "unit1"
    assert data["errors"]["unit2"] == {
        "ok": False,
        "unit": "unit2",
        "error": {
            "kind": "connection_error",
            "message": "Could not reach unit2.",
            "remediation": "Check that unit2 is online and retry.",
        },
        "status_code": None,
        "retryable": True,
    }


def test_get_config_for_broadcast_limits_fanout_to_requested_registered_units(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    captured_units: list[str] = []

    monkeypatch.setattr(
        "pioreactor.web.api.get_all_units",
        lambda: ["unit1", "unit2", "offline-unassigned-unit"],
    )

    def fake_multicast_get_with_leader_cache(
        _cache_namespace: str,
        _endpoint: str,
        units: list[str],
        *,
        timeout: float,
    ) -> dict[str, dict[str, object]]:
        captured_units.extend(units)
        return {unit: {"ok": True, "unit": unit, "value": {"shared": {"value": unit}}} for unit in units}

    monkeypatch.setattr(
        "pioreactor.web.cache.multicast_get_with_leader_cache",
        fake_multicast_get_with_leader_cache,
    )

    response = client.get("/api/config/units/$broadcast?unit=unit1&unit=unit2")

    assert response.status_code == 200
    assert captured_units == ["unit1", "unit2"]
    assert set(response.get_json()["configs"]) == {"unit1", "unit2"}


def test_get_config_for_broadcast_rejects_unregistered_requested_unit(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr("pioreactor.web.api.get_all_units", lambda: ["unit1", "unit2"])

    def fail_multicast_get(*_args, **_kwargs) -> None:
        raise AssertionError("an invalid subset must not start config fanout")

    monkeypatch.setattr(
        "pioreactor.web.cache.multicast_get_with_leader_cache",
        fail_multicast_get,
    )

    response = client.get("/api/config/units/$broadcast?unit=unit1&unit=unknown-unit")

    assert response.status_code == 400
    assert response.get_json()["error"] == "Unknown Pioreactor unit: unknown-unit"


def test_get_config_for_worker_unwraps_merged_config(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.web.cache.multicast_get_with_leader_cache",
        lambda *_args, **_kwargs: {
            "unit1": {"ok": True, "unit": "unit1", "value": {"shared": {"value": "unit1"}}},
        },
    )

    response = client.get("/api/config/units/unit1")

    assert response.status_code == 200
    assert response.get_json() == {
        "configs": {"unit1": {"shared": {"value": "unit1"}}},
        "errors": {},
    }


@pytest.mark.parametrize(
    ("worker_status_code", "expected_status_code"), [(None, 502), (200, 502), (400, 400)]
)
def test_get_config_for_worker_surfaces_merged_config_failure(
    client: FlaskClient, monkeypatch: MonkeyPatch, worker_status_code: int | None, expected_status_code: int
) -> None:
    monkeypatch.setattr(
        "pioreactor.web.cache.multicast_get_with_leader_cache",
        lambda *_args, **_kwargs: {
            "unit1": {
                "ok": False,
                "unit": "unit1",
                "error": {
                    "kind": "connection_error",
                    "message": "Could not reach unit1.",
                    "remediation": "Check that unit1 is online and retry.",
                },
                "status_code": worker_status_code,
                "retryable": True,
            },
        },
    )

    response = client.get("/api/config/units/unit1")

    assert response.status_code == expected_status_code
    assert response.get_json() == {
        "error": "Could not reach unit1.",
        "status": expected_status_code,
        "cause": "Could not reach unit1.",
        "remediation": "Check that unit1 is online and retry.",
    }


def test_unit_api_specific_config_round_trip(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(config["storage"], "persistent_cache", str(tmp_path / "persistent.sqlite"))
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text(
        "[cluster.topology]\nleader_hostname=leader\nleader_address=leader.local\n[mqtt]\nbroker_address=leader.local\n[shared]\nvalue=global\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    response = client.get("/unit_api/config/specific")
    assert response.status_code == 200
    assert response.data.decode("utf-8") == ""

    response = client.put("/unit_api/config/specific", json={"code": "[shared]\nvalue=unit-local\n"})
    assert response.status_code == 200

    response = client.get("/unit_api/config/specific")
    assert response.status_code == 200
    assert response.data.decode("utf-8") == "[shared]\nvalue=unit-local\n"

    response = client.get("/unit_api/config/merged")
    assert response.status_code == 200
    assert response.get_json()["shared"]["value"] == "unit-local"


@pytest.mark.parametrize(
    ("code", "missing_fields"),
    [
        (
            "[mqtt]\nbroker_address=leader.local\n",
            "[cluster.topology] leader_hostname, [cluster.topology] leader_address",
        ),
        (
            "[cluster.topology]\nleader_hostname=\nleader_address=leader.local\n[mqtt]\nbroker_address=leader.local\n",
            "[cluster.topology] leader_hostname",
        ),
        (
            "[cluster.topology]\nleader_hostname=leader\nleader_address=\n[mqtt]\nbroker_address=leader.local\n",
            "[cluster.topology] leader_address",
        ),
        (
            "[cluster.topology]\nleader_hostname=leader\nleader_address=leader.local\n[mqtt]\nbroker_address=\n",
            "[mqtt] broker_address",
        ),
    ],
)
def test_update_shared_config_reports_missing_fields(
    client: FlaskClient, monkeypatch: MonkeyPatch, code: str, missing_fields: str
) -> None:
    logged_messages: list[str] = []
    monkeypatch.setattr(
        "pioreactor.web.api.publish_to_error_log",
        lambda message, _task: logged_messages.append(message),
    )

    response = client.put("/api/config/shared", json={"code": code})

    expected = f"Missing required field(s): {missing_fields}"
    assert response.status_code == 400
    assert response.get_json()["error"] == expected
    assert logged_messages == [expected]


def test_update_shared_config_rejects_mismatched_leader_hostname(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.web.app import HOSTNAME

    write_config_and_sync = Mock()
    logged_messages: list[str] = []
    monkeypatch.setattr("pioreactor.web.api.tasks.write_config_and_sync", write_config_and_sync)
    monkeypatch.setattr(
        "pioreactor.web.api.publish_to_error_log",
        lambda message, _task: logged_messages.append(message),
    )
    code = (
        "[cluster.topology]\nleader_hostname=typo\nleader_address=leader.local\n"
        "[mqtt]\nbroker_address=leader.local\n"
    )

    response = client.put("/api/config/shared", json={"code": code})

    expected = f"[cluster.topology] leader_hostname must match this unit's hostname ({HOSTNAME}); got typo."
    assert response.status_code == 400
    assert response.get_json()["error"] == expected
    assert logged_messages == [expected]
    write_config_and_sync.assert_not_called()


def test_update_shared_config_accepts_matching_leader_hostname(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.web.app import HOSTNAME

    write_config_and_sync = Mock(return_value=Mock(return_value=(True, "")))
    monkeypatch.setattr("pioreactor.web.api.tasks.write_config_and_sync", write_config_and_sync)
    code = (
        f"[cluster.topology]\nleader_hostname={HOSTNAME}\nleader_address=leader.local\n"
        "[mqtt]\nbroker_address=leader.local\n"
    )

    response = client.put("/api/config/shared", json={"code": code})

    assert response.status_code == 200
    assert response.get_json() == {"status": "success"}
    write_config_and_sync.assert_called_once()


def test_update_specific_config_for_worker_saves_snapshot(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(
        "pioreactor.pubsub.put_into",
        lambda *_args, **_kwargs: MureqResponse(
            "http://unit1.local:4999/unit_api/config/specific",
            200,
            {"Content-Type": "application/json"},
            b'{"status":"success"}',
        ),
    )

    response = client.put("/api/config/units/unit1/specific", json={"code": "[section]\nvalue=1\n"})
    assert response.status_code == 200

    history_response = client.get("/api/config/units/unit1/specific/history")
    assert history_response.status_code == 200
    history = history_response.get_json()
    assert history[0]["filename"] == "unit_config.ini::unit1"
    assert history[0]["data"] == "[section]\nvalue=1\n"


def test_config_history_responses_require_revalidation(client: FlaskClient) -> None:
    for endpoint in ("/api/config/shared/history", "/api/config/units/unit1/specific/history"):
        response = client.get(endpoint)

        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "public, max-age=0"


def test_zipped_configs_contains_shared_and_all_reachable_unit_configs(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text("[shared]\nvalue=global\n", encoding="utf-8")
    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))

    class FakeTask:
        def get(self, blocking: bool, timeout: float) -> dict[str, object]:
            return {
                "unit1": {
                    "ok": True,
                    "unit": "unit1",
                    "value": b"[unit]\nvalue=one\n",
                },
                "unit2": {
                    "ok": True,
                    "unit": "unit2",
                    "value": None,
                },
                "unit3": {
                    "ok": False,
                    "unit": "unit3",
                    "error": {"kind": "connection_error", "message": "Could not reach unit3."},
                    "status_code": None,
                    "retryable": True,
                },
            }

    monkeypatch.setattr(
        "pioreactor.web.api.fanout.broadcast_across_cluster",
        lambda *args, **kwargs: FakeTask(),
    )
    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_timestamp",
        lambda: "2026-07-29T14:32:10.000Z",
    )

    response = client.get("/api/config/zipped")

    assert response.status_code == 200
    assert response.headers["Content-Disposition"] == "attachment; filename=configuration_inis.zip"
    with zipfile.ZipFile(BytesIO(response.data), "r") as zf:
        assert zf.namelist() == [
            "config.ini",
            "unit1/unit_config.ini",
            "unit2/unit_config.ini",
            "metadata.json",
        ]
        assert zf.read("config.ini") == b"[shared]\nvalue=global\n"
        assert zf.read("unit1/unit_config.ini") == b"[unit]\nvalue=one\n"
        assert zf.read("unit2/unit_config.ini") == b""
        assert json.loads(zf.read("metadata.json")) == {
            "metadata_version": 1,
            "downloaded_at_utc": "2026-07-29T14:32:10.000Z",
            "included_config_files": [
                "config.ini",
                "unit1/unit_config.ini",
                "unit2/unit_config.ini",
            ],
            "omitted_units": ["unit3"],
        }


def test_update_specific_config_for_worker_propagates_validation_error(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(
        "pioreactor.pubsub.put_into",
        lambda *_args, **_kwargs: MureqResponse(
            "http://unit1.local:4999/unit_api/config/specific",
            400,
            {"Content-Type": "application/json"},
            (
                b'{"error":"Incorrect syntax. Please fix and try again.",'
                b'"status":400,'
                b'"cause":"The INI text could not be parsed.",'
                b'"remediation":"Fix the INI syntax and retry."}'
            ),
        ),
    )

    response = client.put("/api/config/units/unit1/specific", json={"code": "[broken"})
    assert response.status_code == 400
    assert response.get_json() == {
        "error": "Incorrect syntax. Please fix and try again.",
        "status": 400,
        "cause": "The INI text could not be parsed.",
        "remediation": "Fix the INI syntax and retry.",
    }


def test_update_specific_config_for_worker_rejects_unstructured_worker_error(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(
        "pioreactor.pubsub.put_into",
        lambda *_args, **_kwargs: MureqResponse(
            "http://unit1.local:4999/unit_api/config/specific",
            400,
            {"Content-Type": "application/json"},
            b'{"error":"legacy worker error"}',
        ),
    )

    response = client.put("/api/config/units/unit1/specific", json={"code": "[broken"})

    assert response.status_code == 502
    assert response.get_json() == {
        "error": "Updating unit-specific config failed on unit1. (HTTP 400).",
        "status": 502,
        "cause": "The worker returned an invalid error response.",
        "remediation": "Check the worker logs and retry.",
    }


def test_create_experiment_profile_invalid_filename_returns_400(client) -> None:
    response = client.post(
        "/api/experiment_profiles",
        json={"body": 'version: "1.0"\nexperiment_profile_name: demo', "filename": "bad?name.yaml"},
    )
    assert response.status_code == 400


def test_update_experiment_profile_invalid_filename_returns_400(client) -> None:
    response = client.patch(
        "/api/experiment_profiles/bad:name.yaml",
        json={"body": 'version: "1.0"\nexperiment_profile_name: demo'},
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("post", "/api/experiment_profiles", {}),
        ("patch", "/api/experiment_profiles/demo.yaml", {}),
        ("put", "/api/config/shared", {}),
        ("post", "/api/datasets/exportable/export", {}),
        ("post", "/api/datasets/exportable/export-to-usb", {}),
        ("patch", "/api/workers/unit1/jobs/update/job_name/stirring/experiments/exp1", {}),
        ("patch", "/api/workers/unit1/bioreactor/update/experiments/exp1", {}),
        ("post", "/api/system/utc_clock", {}),
        ("post", "/api/workers/unit1/experiments/exp1/logs", {}),
        ("post", "/api/workers/unit1/calibrations/media_pump", {}),
        ("post", "/api/units/unit1/plugins/install-from-leader-usb", {}),
        ("post", "/api/system/update_from_archive", {}),
        ("post", "/api/workers/unit1/calibrations/sessions", {}),
        ("put", "/api/config/units/unit1/specific", {}),
        ("post", "/api/experiments", {}),
        ("put", "/api/experiments/exp1/unit_labels", {}),
        ("post", "/api/workers/setup", {}),
        ("put", "/api/workers", {}),
        ("put", "/api/workers/unit1/is_active", {}),
        ("put", "/api/workers/unit1/model", {}),
        ("put", "/api/experiments/exp1/workers", {}),
    ],
)
def test_mutation_routes_reject_missing_required_json_fields(
    client: FlaskClient, method: str, path: str, payload: dict[str, object]
) -> None:
    response = client.open(path, method=method, json=payload)

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."
    assert response.get_json()["status"] == 400


def test_export_datasets_rejects_malformed_json(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        data=b"{",
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_export_datasets_rejects_wrong_field_types(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": "od_readings",
            "experiment": "exp1",
            "partition_by_unit": True,
            "partition_by_experiment": False,
        },
    )

    assert response.status_code == 400
    assert response.get_json() == {
        "error": "Invalid request body.",
        "status": 400,
        "cause": "Expected `array`, got `str` - at `$.datasets`",
        "remediation": "Send a JSON object with the required fields: datasets, experiment, partition_by_unit.",
    }


def test_export_datasets_rejects_plural_experiments_field(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": ["od_readings"],
            "experiments": ["exp1"],
            "partition_by_unit": True,
            "partition_by_experiment": False,
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_export_datasets_rejects_empty_experiment(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": ["od_readings"],
            "experiment": "",
            "partition_by_unit": True,
            "partition_by_experiment": False,
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_create_experiment_profile_returns_diagnostics_for_semantic_validation_errors(client) -> None:
    response = client.post(
        "/api/experiment_profiles",
        json={
            "body": """
version: "1.0"
experiment_profile_name: demo
common:
  jobs:
    stirring:
      actions:
        - type: start
          hours_elapsed: 1.0
          t: 1h
""",
            "filename": "validator_semantic_error_test.yaml",
        },
    )

    assert response.status_code == 400
    payload = response.get_json()
    assert payload["error"] == "Validation error."
    assert payload["diagnostics"][0]["code"] == "action.time.conflict"
    assert payload["diagnostics"][0]["path"] == "common.jobs.stirring.actions[0]"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/api/experiment_profiles"),
        ("patch", "/api/experiment_profiles/validator_expression_error_test.yaml"),
    ],
)
def test_experiment_profile_mutations_reject_incomplete_expressions(
    client: FlaskClient, method: str, path: str
) -> None:
    payload = {
        "body": """
version: "1.0"
experiment_profile_name: demo
common:
  jobs:
    stirring:
      actions:
        - type: start
          t: 0s
          if: 1 +
"""
    }
    if method == "post":
        payload["filename"] = "validator_expression_error_test.yaml"

    response = client.open(
        path,
        method=method,
        json=payload,
    )

    assert response.status_code == 400
    payload = response.get_json()
    assert payload["error"] == "Validation error."
    assert payload["diagnostics"][0]["code"] == "expression.syntax"
    assert payload["diagnostics"][0]["path"] == "common.jobs.stirring.actions[0].if"


def test_create_experiment_profile_reports_save_failure(client, monkeypatch) -> None:
    monkeypatch.setattr("pioreactor.web.api.tasks.save_file", lambda *_args, **_kwargs: FakeTaskResult(False))

    response = client.post(
        "/api/experiment_profiles",
        json={
            "body": 'version: "1.0"\nexperiment_profile_name: save_failure_demo',
            "filename": "save_failure_demo.yaml",
        },
    )

    assert response.status_code == 500
    assert response.get_json()["error"] == "Failed to save experiment profile."


def test_update_experiment_profile_reports_save_failure(client, monkeypatch) -> None:
    monkeypatch.setattr("pioreactor.web.api.tasks.save_file", lambda *_args, **_kwargs: FakeTaskResult(False))

    response = client.patch(
        "/api/experiment_profiles/save_failure_demo.yaml",
        json={"body": 'version: "1.0"\nexperiment_profile_name: save_failure_demo'},
    )

    assert response.status_code == 500
    assert response.get_json()["error"] == "Failed to save experiment profile."


def test_delete_experiment_profile_reports_delete_failure(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    profiles_dir = tmp_path / "experiment_profiles"
    profiles_dir.mkdir()
    (profiles_dir / "delete_failure_demo.yaml").write_text(
        'version: "1.0"\nexperiment_profile_name: delete_failure_demo', encoding="utf-8"
    )
    monkeypatch.setenv("DOT_PIOREACTOR", tmp_path.as_posix())
    monkeypatch.setattr("pioreactor.web.api.tasks.rm", lambda *_args, **_kwargs: FakeTaskResult(False))

    response = client.delete("/api/experiment_profiles/delete_failure_demo.yaml")

    assert response.status_code == 500
    assert response.get_json()["error"] == "Failed to delete experiment profile."


@pytest.mark.parametrize(
    ("directory", "endpoint", "descriptor"),
    [
        (
            "charts",
            "/api/charts/descriptors",
            {
                "chart_key": "test",
                "title": "Test",
                "data_source": "test",
                "y_axis_label": "Y",
                "fixed_decimals": 2,
            },
        ),
        (
            "jobs",
            "/unit_api/jobs/descriptors",
            {"job_name": "test", "display_name": "Test", "display": True, "published_settings": []},
        ),
        (
            "automations/dosing",
            "/api/automations/descriptors/dosing",
            {"automation_name": "test", "display_name": "Test", "description": "Test"},
        ),
    ],
)
def test_descriptor_cache_tracks_plugin_file_changes(
    client: FlaskClient,
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
    directory: str,
    endpoint: str,
    descriptor: dict[str, object],
) -> None:
    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    plugin = tmp_path / "plugins" / "ui" / directory / "test.yaml"
    plugin.parent.mkdir(parents=True)
    assert client.get(endpoint).get_json() == []

    plugin.write_bytes(yaml_encode(descriptor | {"source": "first"}))
    assert client.get(endpoint).get_json()[0]["source"] == "first"
    hits = decode_ui_descriptor.cache_info().hits
    assert client.get(endpoint).get_json()[0]["source"] == "first"
    assert decode_ui_descriptor.cache_info().hits == hits + 1

    plugin.write_bytes(yaml_encode(descriptor | {"source": "other"}))
    assert client.get(endpoint).get_json()[0]["source"] == "other"
    plugin.unlink()
    assert client.get(endpoint).get_json() == []


def test_catalogs_skip_unreadable_files(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor.web.api import load_chart_descriptors

    profiles_dir = tmp_path / "experiment_profiles"
    profiles_dir.mkdir()
    (profiles_dir / "good.yaml").write_text('version: "1.0"\nexperiment_profile_name: good', encoding="utf-8")
    (profiles_dir / "broken.yaml").symlink_to(tmp_path / "missing.yaml")
    charts_dir = tmp_path / "ui" / "charts"
    charts_dir.mkdir(parents=True)
    (charts_dir / "broken.yaml").symlink_to(tmp_path / "missing.yaml")
    logged_messages: list[str] = []
    monkeypatch.setenv("DOT_PIOREACTOR", tmp_path.as_posix())
    monkeypatch.setattr(
        "pioreactor.web.api.publish_to_error_log",
        lambda message, _task: logged_messages.append(message),
    )

    response = client.get("/api/experiment_profiles")

    assert response.status_code == 200
    assert [profile["file"] for profile in response.get_json()] == ["good.yaml"]
    assert load_chart_descriptors() == []
    assert sum("broken.yaml" in message for message in logged_messages) == 2


def test_broadcasting(client) -> None:
    response = client.get("/api/workers")
    data = response.get_json()
    count_of_workers = len(data)

    with capture_requests() as bucket:
        response = client.get("/api/units/$broadcast/versions/app")

    assert len(bucket) == (count_of_workers + 1)  # leader is localhost, whos not a worker in this fixture


def test_broadcast_in_manage_all(client) -> None:
    # regression test
    with capture_requests() as bucket:
        client.post(
            "/api/workers/$broadcast/jobs/run/job_name/stirring/experiments/exp1",
            json={"options": {"target_rpm": 10}},
        )
    assert len(bucket) == 2
    assert bucket[0].path == "/unit_api/jobs/run/job_name/stirring"

    assert bucket[0].json == {
        "args": [],
        "options": {"target_rpm": 10},
        "config_overrides": [],
        "env": {
            "EXPERIMENT": "exp1",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
    }

    # Remove unit2 from exp1
    with capture_requests():
        client.delete("/api/experiments/exp1/workers/unit2")

    with capture_requests() as bucket:
        client.post("/api/workers/$broadcast/jobs/run/job_name/stirring/experiments/exp1", json={})
    assert len(bucket) == 1


def test_get_camera_statuses_for_experiment_uses_historical_experiment_assignments(
    client, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.mureq import _prepare_request
    from pioreactor.pubsub import create_webserver_path

    class FakeTaskResult:
        def get(self, blocking: bool, timeout: float) -> dict[str, dict]:
            return {
                "unit1": {
                    "ok": True,
                    "unit": "unit1",
                    "value": {"detection_status": "detected", "latest_still": None},
                },
                "unit2": {
                    "ok": True,
                    "unit": "unit2",
                    "value": {
                        "detection_status": "configured_camera_not_detected",
                        "latest_still": None,
                    },
                },
            }

    captured: dict[str, object] = {}

    def fake_broadcast_get_across_existing_workers_ever_assigned_to_experiment(
        method: str, endpoint: str, experiment: str, timeout: float
    ) -> FakeTaskResult:
        assert method == "GET"
        _, connection, path = _prepare_request("GET", create_webserver_path("unit1.local", endpoint))
        connection.close()
        captured["endpoint"] = endpoint
        captured["experiment"] = experiment
        captured["path"] = path
        captured["timeout"] = timeout
        return FakeTaskResult()

    monkeypatch.setattr(
        "pioreactor.web.api.fanout.broadcast_across_existing_workers_ever_assigned_to_experiment",
        fake_broadcast_get_across_existing_workers_ever_assigned_to_experiment,
    )

    response = client.get("/api/experiments/experiment%20a/cameras")

    assert response.status_code == 200
    assert captured == {
        "endpoint": "/unit_api/camera/experiments/experiment%20a/status",
        "experiment": "experiment a",
        "path": "/unit_api/camera/experiments/experiment%20a/status",
        "timeout": 5,
    }
    assert set(response.get_json()["cameras"]) == {"unit1", "unit2"}


def test_unscoped_camera_status_proxy_is_not_available(client) -> None:
    assert client.get("/api/workers/unit1/camera/status").status_code == 404


def test_update_camera_settings_proxy_forwards_to_one_worker(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod

    captured: dict[str, object] = {}

    class DummyTask:
        id = "camera-settings-task"

    def fake_multicast_patch_to_worker(method: str, unit: str, endpoint: str, **kwargs: object) -> DummyTask:
        assert method == "PATCH"
        captured["unit"] = unit
        captured["endpoint"] = endpoint
        captured.update(kwargs)
        return DummyTask()

    monkeypatch.setattr(mod, "multicast_to_worker", fake_multicast_patch_to_worker)

    response = client.patch(
        "/api/workers/unit1/camera/settings",
        json={"auto_capture_enabled": False},
    )

    assert response.status_code == 202
    assert response.get_json()["result_url_path"] == "/unit_api/task_results/camera-settings-task"
    assert captured == {
        "unit": "unit1",
        "endpoint": "/unit_api/camera/settings",
        "json": {"auto_capture_enabled": False},
    }


def test_experiment_camera_status_proxy_fetches_worker_experiment_status(
    client, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    captured: dict[str, str] = {}

    def fake_get_from(address: str, endpoint: str, **kwargs: object) -> MureqResponse:
        captured["address"] = address
        captured["endpoint"] = endpoint
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "application/json"},
            b'{"unit":"unit1","detection_status":"detected","latest_still":null}',
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    response = client.get("/api/workers/unit1/camera/experiments/experiment%20a/status")

    assert response.status_code == 200
    assert response.get_json()["unit"] == "unit1"
    assert captured == {
        "address": "unit1.local",
        "endpoint": "/unit_api/camera/experiments/experiment%20a/status",
    }


def test_unscoped_latest_camera_still_proxy_is_not_available(client) -> None:
    assert client.get("/api/workers/unit1/camera/latest.jpg").status_code == 404


def test_camera_focus_preview_proxy_preserves_image_content_type(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from http.client import HTTPMessage

    captured: dict[str, object] = {"context_closed": False, "read_sizes": []}

    class FakeStreamingResponse:
        url = "http://unit1.local/unit_api/camera/focus_sessions/session-a/preview.jpg"
        status = 200
        headers = HTTPMessage()
        chunks = iter((b"focus ", b"preview", b""))

        def read(self, size: int) -> bytes:
            captured["read_sizes"].append(size)
            return next(self.chunks)

    class FakeStreamingResponseContext:
        def __enter__(self) -> FakeStreamingResponse:
            return FakeStreamingResponse()

        def __exit__(self, *_args: object) -> None:
            captured["context_closed"] = True
            return None

    FakeStreamingResponse.headers["Content-Type"] = "image/jpeg"
    FakeStreamingResponse.headers["Content-Length"] = "13"

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(
        mod,
        "yield_response",
        lambda method, url, **kwargs: (
            captured.update({"method": method, "url": url, "timeout": kwargs["timeout"]})
            or FakeStreamingResponseContext()
        ),
    )

    response = client.get("/api/workers/unit1/camera/focus_sessions/session-a/preview.jpg?v=2")

    assert response.status_code == 200
    assert response.is_streamed
    assert response.data == b"focus preview"
    assert response.content_type == "image/jpeg"
    assert response.headers["Content-Length"] == "13"
    assert captured == {
        "context_closed": True,
        "method": "GET",
        "read_sizes": [64 * 1024, 64 * 1024, 64 * 1024],
        "timeout": 20,
        "url": "http://unit1.local:4999/unit_api/camera/focus_sessions/session-a/preview.jpg",
    }


def test_camera_stills_proxy_fetches_worker_experiment_stills(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import _prepare_request
    from pioreactor.mureq import Response as MureqResponse
    from pioreactor.pubsub import create_webserver_path

    captured: dict[str, str] = {}

    def fake_get_from(address: str, endpoint: str, **kwargs: object) -> MureqResponse:
        _, connection, path = _prepare_request("GET", create_webserver_path(address, endpoint))
        connection.close()
        captured["address"] = address
        captured["endpoint"] = endpoint
        captured["path"] = path
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "application/json"},
            b'{"unit":"unit1","experiment":"experiment a","stills":[]}',
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    response = client.get("/api/workers/unit1/camera/experiments/experiment%20a/stills")

    assert response.status_code == 200
    assert response.get_json() == {"unit": "unit1", "experiment": "experiment a", "stills": []}
    assert captured == {
        "address": "unit1.local",
        "endpoint": "/unit_api/camera/experiments/experiment%20a/stills",
        "path": "/unit_api/camera/experiments/experiment%20a/stills",
    }


def test_capture_camera_still_proxy_posts_to_worker_experiment_stills(
    client, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod

    captured: dict[str, str] = {}

    class DummyTask:
        id = "camera-capture-proxy-task"

    def fake_multicast_post_to_worker(method: str, unit: str, endpoint: str) -> DummyTask:
        assert method == "POST"
        captured["unit"] = unit
        captured["endpoint"] = endpoint
        return DummyTask()

    monkeypatch.setattr(mod, "multicast_to_worker", fake_multicast_post_to_worker)

    response = client.post("/api/workers/unit1/camera/experiments/experiment%20a/stills")

    assert response.status_code == 202
    assert response.get_json()["result_url_path"] == "/unit_api/task_results/camera-capture-proxy-task"
    assert captured == {
        "unit": "unit1",
        "endpoint": "/unit_api/camera/experiments/experiment%20a/stills",
    }


def test_camera_still_proxy_preserves_image_and_cache_headers(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import _prepare_request
    from pioreactor.mureq import Response as MureqResponse
    from pioreactor.pubsub import create_webserver_path

    captured: dict[str, str] = {}
    cache_headers = {
        "ETag": '"still-1"',
        "Last-Modified": "Mon, 30 Nov 2026 12:00:00 GMT",
        "Cache-Control": "no-cache",
    }

    def fake_get_from(
        address: str, endpoint: str, *, headers: dict[str, str], **kwargs: object
    ) -> MureqResponse:
        _, connection, path = _prepare_request("GET", create_webserver_path(address, endpoint))
        connection.close()
        captured["address"] = address
        captured["endpoint"] = endpoint
        captured["path"] = path
        if (
            headers.get("If-None-Match") == cache_headers["ETag"]
            and headers.get("If-Modified-Since") == cache_headers["Last-Modified"]
        ):
            return MureqResponse(f"http://{address}{endpoint}", 304, cache_headers, b"")
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "image/jpeg", **cache_headers},
            b"fake jpeg",
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    url = "/api/workers/unit1/camera/experiments/experiment%20a/stills/image%201.jpg"
    response = client.get(url)

    assert response.status_code == 200
    assert response.data == b"fake jpeg"
    assert response.content_type == "image/jpeg"
    assert captured == {
        "address": "unit1.local",
        "endpoint": "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg",
        "path": "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg",
    }
    assert {name: response.headers[name] for name in cache_headers} == cache_headers
    revalidated = client.get(
        url,
        headers={
            "If-None-Match": response.headers["ETag"],
            "If-Modified-Since": response.headers["Last-Modified"],
        },
    )
    assert revalidated.status_code == 304
    assert revalidated.data == b""
    assert revalidated.headers["ETag"] == cache_headers["ETag"]


def test_delete_camera_still_proxy_forwards_to_worker(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import _prepare_request
    from pioreactor.mureq import Response as MureqResponse
    from pioreactor.pubsub import create_webserver_path

    captured: dict[str, str] = {}

    def fake_delete_from(address: str, endpoint: str, **kwargs: object) -> MureqResponse:
        _, connection, path = _prepare_request("DELETE", create_webserver_path(address, endpoint))
        connection.close()
        captured["address"] = address
        captured["endpoint"] = endpoint
        captured["path"] = path
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "application/json"},
            b'{"image_id":"image-1"}',
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.delete_from", fake_delete_from)

    response = client.delete("/api/workers/unit1/camera/experiments/experiment%20a/stills/image%201.jpg")

    assert response.status_code == 200
    assert response.get_json() == {"image_id": "image-1"}
    assert captured == {
        "address": "unit1.local",
        "endpoint": "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg",
        "path": "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg",
    }


def test_rename_camera_still_proxy_forwards_to_worker(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import _prepare_request
    from pioreactor.mureq import Response as MureqResponse
    from pioreactor.pubsub import create_webserver_path

    captured: dict[str, object] = {}

    def fake_patch_into(
        address: str,
        endpoint: str,
        **kwargs: object,
    ) -> MureqResponse:
        _, connection, path = _prepare_request("PATCH", create_webserver_path(address, endpoint))
        connection.close()
        captured["address"] = address
        captured["endpoint"] = endpoint
        captured["path"] = path
        captured["body"] = kwargs["json"]
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "application/json"},
            b'{"image_id":"inoculation"}',
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.patch_into", fake_patch_into)

    response = client.patch(
        "/api/workers/unit1/camera/experiments/experiment%20a/stills/image%201.jpg",
        json={"new_image_id": "inoculation"},
    )

    assert response.status_code == 200
    assert response.get_json() == {"image_id": "inoculation"}
    assert captured["address"] == "unit1.local"
    assert captured["endpoint"] == "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg"
    assert captured["path"] == "/unit_api/camera/experiments/experiment%20a/stills/image%201.jpg"
    assert captured["body"] == structs.RenameCameraStillRequest(new_image_id="inoculation")


@pytest.mark.parametrize(
    "path,content_type,body",
    [
        ("", "application/json", b'{"dirs":["test"],"files":[]}'),
        ("test/a%20%23%3F%25.txt", "text/plain", b"worker file"),
    ],
)
def test_unit_system_path_streams_selected_unit(
    client: FlaskClient, monkeypatch: MonkeyPatch, path: str, content_type: str, body: bytes
) -> None:
    upstream = Mock(status=200, headers={"Content-Type": content_type}, read=BytesIO(body).read)
    stream = Mock(return_value=nullcontext(upstream))
    monkeypatch.setattr("pioreactor.web.api.yield_response", stream)
    monkeypatch.setattr("pioreactor.web.api.resolve_to_address", lambda unit: f"{unit}.local")

    response = client.get(f"/api/units/unit1/system/path/{path}")
    assert response.is_streamed
    assert response.data == body
    assert response.content_type == content_type
    assert stream.call_args.args[1].endswith(f"/unit_api/system/path/{path}")
    assert stream.call_args.kwargs["headers"]["X-Pioreactor-Target"] == "unit1"


@pytest.mark.parametrize(
    "path", ["unknown/system/path/", "$broadcast/system/path/", "unit1/system/path/%2E%2E/config"]
)
def test_unit_system_path_rejects_invalid_targets(
    client: FlaskClient, monkeypatch: MonkeyPatch, path: str
) -> None:
    stream = Mock()
    monkeypatch.setattr("pioreactor.web.api.yield_response", stream)
    assert client.get(f"/api/units/{path}").status_code == 400
    stream.assert_not_called()


def test_zipped_camera_stills_proxy_preserves_zip_content_type(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from http.client import HTTPMessage
    from pioreactor.mureq import _prepare_request

    captured: dict[str, object] = {"context_closed": False, "read_sizes": []}

    class FakeStreamingResponse:
        url = "http://unit1.local/unit_api/camera/experiments/experiment%20a/stills.zip"
        status = 200
        headers = HTTPMessage()
        chunks = iter((b"fake ", b"zip", b""))

        def read(self, size: int) -> bytes:
            captured["read_sizes"].append(size)
            return next(self.chunks)

    class FakeStreamingResponseContext:
        def __enter__(self) -> FakeStreamingResponse:
            return FakeStreamingResponse()

        def __exit__(self, *_args: object) -> None:
            captured["context_closed"] = True
            return None

    FakeStreamingResponse.headers["Content-Type"] = "application/zip"
    FakeStreamingResponse.headers["Content-Length"] = "8"
    FakeStreamingResponse.headers["Content-Disposition"] = 'attachment; filename="worker.zip"'

    def fake_yield_response(method: str, url: str, **kwargs: object) -> FakeStreamingResponseContext:
        _, connection, path = _prepare_request(method, url)
        connection.close()
        captured["path"] = path
        captured["timeout"] = kwargs["timeout"]
        return FakeStreamingResponseContext()

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(mod, "yield_response", fake_yield_response)

    response = client.get("/api/workers/unit1/camera/experiments/experiment%20a/stills.zip")

    assert response.status_code == 200
    assert response.is_streamed
    assert response.data == b"fake zip"
    assert response.content_type == "application/zip"
    assert response.headers["Content-Length"] == "8"
    assert response.headers["Content-Disposition"] == 'attachment; filename="worker.zip"'
    assert captured == {
        "context_closed": True,
        "path": "/unit_api/camera/experiments/experiment%20a/stills.zip",
        "read_sizes": [64 * 1024, 64 * 1024, 64 * 1024],
        "timeout": 60,
    }


def test_zipped_camera_stills_proxy_preserves_worker_error_details(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from http.client import HTTPMessage

    class FakeErrorResponse:
        url = "http://unit1.local/unit_api/camera/experiments/experiment-a/stills.zip"
        status = 503
        headers = HTTPMessage()

        def read(self, size: int) -> bytes:
            assert size == 1_048_576
            return (
                b'{"error":"Camera archive unavailable.","status":503,'
                b'"cause":"The worker ran out of temporary storage.",'
                b'"remediation":"Free storage on the worker and retry."}'
            )

    class FakeErrorResponseContext:
        def __enter__(self) -> FakeErrorResponse:
            return FakeErrorResponse()

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr(
        mod,
        "yield_response",
        lambda *_args, **_kwargs: FakeErrorResponseContext(),
    )

    response = client.get("/api/workers/unit1/camera/experiments/experiment-a/stills.zip")

    assert response.status_code == 503
    assert response.get_json() == {
        "error": "Camera archive unavailable.",
        "status": 503,
        "cause": "The worker ran out of temporary storage.",
        "remediation": "Free storage on the worker and retry.",
    }


def test_camera_capture_proxy_is_not_available(client) -> None:
    assert client.post("/api/workers/unit1/camera/capture", json={}).status_code == 404


def test_task_result_proxy_fetches_worker_task_result(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    captured: dict[str, str] = {}

    def fake_get_from(address: str, endpoint: str, **kwargs: object) -> MureqResponse:
        captured["address"] = address
        captured["endpoint"] = endpoint
        return MureqResponse(
            f"http://{address}{endpoint}",
            200,
            {"Content-Type": "application/json"},
            b'{"status":"succeeded","result":{"image_id":"image-1"}}',
        )

    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")

    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    response = client.get("/api/workers/unit1/task_results/task-1")

    assert response.status_code == 200
    assert response.get_json()["result"]["image_id"] == "image-1"
    assert captured == {"address": "unit1.local", "endpoint": "/unit_api/task_results/task-1"}


def test_run_job(client) -> None:
    # regression test
    with capture_requests() as bucket:
        client.post(
            "/api/workers/unit1/jobs/run/job_name/stirring/experiments/exp1",
            json={"options": {"target_rpm": 10}},
        )
    assert len(bucket) == 1
    assert bucket[0].path == "/unit_api/jobs/run/job_name/stirring"

    assert bucket[0].json == {
        "args": [],
        "options": {"target_rpm": 10},
        "config_overrides": [],
        "env": {
            "EXPERIMENT": "exp1",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
    }

    # wrong experiment!
    with capture_requests() as bucket:
        client.post(
            "/api/workers/unit1/jobs/run/job_name/stirring/experiments/exp99",
            json={"options": {"target_rpm": 10}},
        )
    assert len(bucket) == 0

    # not active!
    with capture_requests() as bucket:
        client.post(
            "/api/workers/unit4/jobs/run/job_name/stirring/experiments/exp3",
            json={"options": {"target_rpm": 10}},
        )
    assert len(bucket) == 0


def test_run_job_rejects_unknown_request_fields(client) -> None:
    response = client.post(
        "/api/workers/unit1/jobs/run/job_name/stirring/experiments/exp1",
        json={"optoins": {"target_rpm": 10}},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."
    assert response.get_json()["status"] == 400


def test_run_job_with_job_source(client) -> None:
    # regression test
    with capture_requests() as bucket:
        client.post(
            "/api/workers/unit1/jobs/run/job_name/stirring/experiments/exp1",
            json={"options": {"target_rpm": 10}, "env": {"JOB_SOURCE": "experiment_profile"}},
        )
    assert len(bucket) == 1
    assert bucket[0].path == "/unit_api/jobs/run/job_name/stirring"

    assert bucket[0].json == {
        "args": [],
        "options": {"target_rpm": 10},
        "config_overrides": [],
        "env": {
            "EXPERIMENT": "exp1",
            "JOB_SOURCE": "experiment_profile",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
    }


def test_run_job_response(client) -> None:
    # regression test
    with capture_requests():
        run_post_response = client.post(
            "/api/workers/unit1/jobs/run/job_name/stirring/experiments/exp1",
            json={"options": {"target_rpm": 10}},
        )
    assert run_post_response.status_code == 202
    task_data = run_post_response.get_json()

    multicast_task_query_response = client.get(task_data["result_url_path"])
    assert multicast_task_query_response.status_code == 200
    multicast_task_data = multicast_task_query_response.get_json()
    assert multicast_task_data["status"] == "succeeded"


def test_stop_specific_job_uses_worker_job_manager(client, monkeypatch) -> None:
    import pioreactor.web.api as mod

    class DummyTask:
        id = "stop-task"

    captured: dict[str, object] = {}

    def fake_multicast_post(method: str, endpoint: str, units: list[str], json: dict[str, str]) -> DummyTask:
        captured.update({"method": method, "endpoint": endpoint, "units": units, "json": json})
        return DummyTask()

    monkeypatch.setattr(mod.tasks, "multicast", fake_multicast_post)

    response = client.post("/api/workers/unit1/jobs/stop/job_name/stirring/experiments/exp1")

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "stop-task"
    assert data["result_url_path"] == "/unit_api/task_results/stop-task"
    assert captured == {
        "method": "POST",
        "endpoint": "/unit_api/jobs/stop",
        "units": ["unit1"],
        "json": {"job_name": "stirring", "experiment": "exp1"},
    }


def test_stop_specific_job_broadcast_uses_worker_job_manager(client, monkeypatch) -> None:
    import pioreactor.web.api as mod

    class DummyTask:
        id = "broadcast-stop-task"

    captured: dict[str, object] = {}

    def fake_broadcast_post(method: str, endpoint: str, json: dict[str, str]) -> DummyTask:
        captured.update({"method": method, "endpoint": endpoint, "json": json})
        return DummyTask()

    monkeypatch.setattr(mod.fanout, "broadcast_across_cluster", fake_broadcast_post)

    response = client.post("/api/workers/$broadcast/jobs/stop/job_name/stirring/experiments/exp1")

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "broadcast-stop-task"
    assert data["result_url_path"] == "/unit_api/task_results/broadcast-stop-task"
    assert captured == {
        "method": "POST",
        "endpoint": "/unit_api/jobs/stop",
        "json": {"job_name": "stirring", "experiment": "exp1"},
    }


def test_export_datasets_returns_async_task_response(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    class DummyTask:
        id = "export-task"

    def fake_export_experiment_data_task(
        experiment: str,
        dataset_names: list[str],
        output: str,
        start_time: str | None = None,
        end_time: str | None = None,
        partition_by_unit: bool = False,
    ) -> DummyTask:
        captured["experiment"] = experiment
        captured["dataset_names"] = dataset_names
        captured["output"] = output
        captured["start_time"] = start_time
        captured["end_time"] = end_time
        captured["partition_by_unit"] = partition_by_unit
        return DummyTask()

    monkeypatch.setenv("RUN_PIOREACTOR", tmp_path.as_posix())
    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 8, 17, 14, 47, 59, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "pioreactor.web.api.tasks.export_experiment_data_task", fake_export_experiment_data_task
    )

    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": ["od_readings"],
            "experiment": "my-experiment-name",
            "partition_by_unit": True,
            "partition_by_experiment": False,
            "start_time": "2025-11-02T01:30:00-05:00",
            "end_time": None,
        },
    )

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "export-task"
    assert data["result_url_path"] == "/unit_api/task_results/export-task"
    assert captured["experiment"] == "my-experiment-name"
    assert captured["dataset_names"] == ["od_readings"]
    output_path = Path(str(captured["output"]))
    assert output_path.parent == tmp_path / "exports"
    assert output_path.name.startswith("export_my-experiment-name_20260817144759_")
    assert output_path.suffix == ".zip"
    assert captured["start_time"] == "2025-11-02T06:30:00.000Z"
    assert captured["end_time"] is None
    assert captured["partition_by_unit"] is True

    second = client.post(
        "/api/datasets/exportable/export",
        json={"datasets": ["pwm_dcs"], "experiment": "my-experiment-name", "partition_by_unit": False},
    )
    assert second.status_code == 202
    assert captured["output"] != str(output_path)


def test_export_datasets_rejects_timezone_naive_bounds(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": ["od_readings"],
            "experiment": "exp1",
            "partition_by_unit": True,
            "partition_by_experiment": False,
            "start_time": "2026-01-01T00:00",
            "end_time": None,
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_export_datasets_rejects_reversed_bounds(client: FlaskClient) -> None:
    response = client.post(
        "/api/datasets/exportable/export",
        json={
            "datasets": ["od_readings"],
            "experiment": "exp1",
            "partition_by_unit": True,
            "partition_by_experiment": False,
            "start_time": "2026-01-02T00:00:00Z",
            "end_time": "2026-01-01T00:00:00Z",
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_export_datasets_to_usb_returns_async_task_response(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class DummyTask:
        id = "usb-export-task"

    def fake_export_experiment_data_to_usb_task(
        experiment: str,
        dataset_names: list[str],
        filename: str,
        start_time: str | None = None,
        end_time: str | None = None,
        partition_by_unit: bool = False,
    ) -> DummyTask:
        captured["experiment"] = experiment
        captured["dataset_names"] = dataset_names
        captured["filename"] = filename
        captured["start_time"] = start_time
        captured["end_time"] = end_time
        captured["partition_by_unit"] = partition_by_unit
        return DummyTask()

    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime",
        lambda: datetime(2026, 8, 17, 14, 47, 59, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "pioreactor.web.api.tasks.export_experiment_data_to_usb_task",
        fake_export_experiment_data_to_usb_task,
    )

    response = client.post(
        "/api/datasets/exportable/export-to-usb",
        json={
            "datasets": ["od_readings"],
            "experiment": "exp1",
            "partition_by_unit": True,
            "partition_by_experiment": False,
            "start_time": "2026-01-01T00:00:00Z",
            "end_time": None,
        },
    )

    assert response.status_code == 202
    data = response.get_json()
    assert data["task_id"] == "usb-export-task"
    assert captured["experiment"] == "exp1"
    assert captured["dataset_names"] == ["od_readings"]
    filename = str(captured["filename"])
    assert filename.startswith("export_exp1_20260817144759_")
    assert filename.endswith(".zip")
    assert captured["start_time"] == "2026-01-01T00:00:00.000Z"
    assert captured["end_time"] is None
    assert captured["partition_by_unit"] is True

    second = client.post(
        "/api/datasets/exportable/export-to-usb",
        json={"datasets": ["pwm_dcs"], "experiment": "exp1", "partition_by_unit": False},
    )
    assert second.status_code == 202
    assert captured["filename"] != filename


def test_install_plugin_from_leader_usb_targets_selected_unit(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_install_plugin_from_leader_usb_across_units(units: list[str], filepath: str, leader: str) -> str:
        captured["units"] = units
        captured["filepath"] = filepath
        captured["leader"] = leader
        return "task"

    monkeypatch.setattr(
        "pioreactor.web.api.tasks.install_plugin_from_leader_usb_across_units",
        fake_install_plugin_from_leader_usb_across_units,
    )
    monkeypatch.setattr("pioreactor.web.api.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post(
        "/api/units/unit1/plugins/install-from-leader-usb",
        json={"filepath": "/run/pioreactor/usb/usb-1/pioreactor_demo-1.0.0-py3-none-any.whl"},
    )

    assert response.status_code == 202
    assert response.get_json() == {"task": "task"}
    assert captured == {
        "units": ["unit1"],
        "filepath": "/run/pioreactor/usb/usb-1/pioreactor_demo-1.0.0-py3-none-any.whl",
        "leader": "leader",
    }


def test_install_plugin_from_leader_usb_accepts_broadcast(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_install_plugin_from_leader_usb_across_units(units: list[str], filepath: str, leader: str) -> str:
        captured["units"] = units
        captured["filepath"] = filepath
        captured["leader"] = leader
        return "task"

    monkeypatch.setattr(
        "pioreactor.web.api.tasks.install_plugin_from_leader_usb_across_units",
        fake_install_plugin_from_leader_usb_across_units,
    )
    monkeypatch.setattr("pioreactor.web.api.get_all_units", lambda: ["leader", "unit1"])
    monkeypatch.setattr("pioreactor.web.api.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post(
        "/api/units/$broadcast/plugins/install-from-leader-usb",
        json={"filepath": "/run/pioreactor/usb/usb-1/pioreactor_demo-1.0.0-py3-none-any.whl"},
    )

    assert response.status_code == 202
    assert captured == {
        "units": ["leader", "unit1"],
        "filepath": "/run/pioreactor/usb/usb-1/pioreactor_demo-1.0.0-py3-none-any.whl",
        "leader": "leader",
    }


def test_preview_exportable_dataset_uses_default_row_limit(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    exportable_datasets_dir = tmp_path / "exportable_datasets"
    exportable_datasets_dir.mkdir()
    descriptor = exportable_datasets_dir / "test_dataset.yaml"
    descriptor.write_text(
        """\
dataset_name: test_dataset
default_order_by: null
description: Test dataset
display_name: Test dataset
has_experiment: false
has_unit: false
table: experiments
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_PIOREACTOR", tmp_path.as_posix())

    captured: dict[str, object] = {}

    def fake_query_app_db(
        query: str, args: tuple[object, ...] = (), one: bool = False
    ) -> list[dict[str, object]]:
        captured["query"] = query
        captured["args"] = args
        captured["one"] = one
        return [{"experiment": "exp1"}]

    monkeypatch.setattr("pioreactor.web.api.query_app_db", fake_query_app_db)

    response = client.get("/api/datasets/exportable/test_dataset/preview")

    assert response.status_code == 200
    assert response.get_json() == [{"experiment": "exp1"}]
    assert captured["query"] == "SELECT * FROM (experiments) LIMIT ?;"
    assert captured["args"] == (5,)
    assert captured["one"] is False

    descriptor.write_text(descriptor.read_text().replace("table: experiments", "table: od_readings"))
    assert client.get("/api/datasets/exportable").get_json()[0]["table"] == "od_readings"
    assert client.get("/api/datasets/exportable/test_dataset/preview").status_code == 200
    assert captured["query"] == "SELECT * FROM (od_readings) LIMIT ?;"


def test_preview_exportable_dataset_accepts_small_row_limit(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    exportable_datasets_dir = tmp_path / "exportable_datasets"
    exportable_datasets_dir.mkdir()
    (exportable_datasets_dir / "test_dataset.yaml").write_text(
        """\
dataset_name: test_dataset
default_order_by: null
description: Test dataset
display_name: Test dataset
has_experiment: false
has_unit: false
table: experiments
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_PIOREACTOR", tmp_path.as_posix())

    response = client.get("/api/datasets/exportable/test_dataset/preview?n_rows=2")

    assert response.status_code == 200
    assert len(response.get_json()) == 2


@pytest.mark.parametrize("n_rows", ["-1", "0", "101", "not-an-int"])
def test_preview_exportable_dataset_rejects_invalid_row_limit(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path, n_rows: str
) -> None:
    exportable_datasets_dir = tmp_path / "exportable_datasets"
    exportable_datasets_dir.mkdir()
    (exportable_datasets_dir / "test_dataset.yaml").write_text(
        """\
dataset_name: test_dataset
default_order_by: null
description: Test dataset
display_name: Test dataset
has_experiment: false
has_unit: false
table: experiments
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOT_PIOREACTOR", tmp_path.as_posix())

    def fake_query_app_db(
        query: str, args: tuple[object, ...] = (), one: bool = False
    ) -> list[dict[str, object]]:
        raise AssertionError("preview should reject invalid n_rows before querying the database")

    monkeypatch.setattr("pioreactor.web.api.query_app_db", fake_query_app_db)

    response = client.get(f"/api/datasets/exportable/test_dataset/preview?n_rows={n_rows}")

    assert response.status_code == 400
    payload = response.get_json()
    assert payload["error"] == "Invalid n_rows"
    assert payload["cause"]
    assert payload["remediation"]


def test_update_app_from_release_archive_requires_json_object(client: FlaskClient) -> None:
    response = client.post(
        "/api/system/update_from_archive",
        data='["not", "an", "object"]',
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_update_app_from_release_archive_requires_zip_suffix(
    client: FlaskClient,
) -> None:
    response = client.post(
        "/api/system/update_from_archive",
        json={"release_archive_location": "/tmp/release_26.5.2.zip_1", "units": "$broadcast"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "release_archive_location must point to a .zip file"


def test_update_app_from_release_archive_verifies_renamed_zip_upload(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor.release_archive import ReleaseArchiveManifest

    uploaded_archive = tmp_path / "release_26.5.2_1.zip"
    uploaded_archive.write_bytes(b"archive")
    monkeypatch.setattr("pioreactor.web.api.tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        "pioreactor.web.api.verify_release_archive",
        lambda *_args, **_kwargs: ReleaseArchiveManifest(
            format=1, product="pioreactor", version="26.5.2", files={}
        ),
    )
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    captured: dict[str, str] = {}

    def fake_update_app_from_release_archive_across_cluster(archive_location: str, units: str) -> str:
        captured["archive_location"] = archive_location
        return "task"

    monkeypatch.setattr(
        "pioreactor.web.api.tasks.queue_archive_update",
        fake_update_app_from_release_archive_across_cluster,
    )

    response = client.post(
        "/api/system/update_from_archive",
        json={"release_archive_location": str(uploaded_archive), "units": "$broadcast"},
    )

    assert response.status_code == 202
    assert captured["archive_location"].endswith("_release_26.5.2.zip")


def test_update_app_from_release_archive_requires_units(client: FlaskClient) -> None:
    response = client.post(
        "/api/system/update_from_archive",
        json={"release_archive_location": "/tmp/release.zip"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid request body."


def test_update_app_from_release_archive_verifies_archive_before_queuing(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from pioreactor.release_archive import ReleaseArchiveManifest

    captured: dict[str, object] = {}
    uploaded_archive = tmp_path / "release_26.5.2_1.zip"
    uploaded_archive.write_bytes(b"archive")
    monkeypatch.setattr("pioreactor.web.api.tempfile.gettempdir", lambda: str(tmp_path))

    def fake_verify_release_archive(
        archive_location: str, expected_version: str | None = None
    ) -> ReleaseArchiveManifest:
        captured["verified_archive_location"] = archive_location
        captured["verified_expected_version"] = expected_version
        return ReleaseArchiveManifest(format=1, product="pioreactor", version="26.5.2", files={})

    def fake_update_app_from_release_archive_across_cluster(archive_location: str, units: str) -> str:
        captured["archive_location"] = archive_location
        captured["units"] = units
        return "task"

    monkeypatch.setattr("pioreactor.web.api.verify_release_archive", fake_verify_release_archive)
    monkeypatch.setattr(
        "pioreactor.web.api.tasks.queue_archive_update",
        fake_update_app_from_release_archive_across_cluster,
    )
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post(
        "/api/system/update_from_archive",
        json={"release_archive_location": str(uploaded_archive), "units": "$broadcast"},
    )

    assert response.status_code == 202
    assert captured["verified_archive_location"] == str(uploaded_archive)
    assert captured["verified_expected_version"] is None
    assert captured["units"] == "$broadcast"
    staged_archive_location = Path(str(captured["archive_location"]))
    assert staged_archive_location.parent == tmp_path
    assert staged_archive_location.name.startswith("pioreactor_update_archive_")
    assert staged_archive_location.name.endswith("_release_26.5.2.zip")
    assert staged_archive_location.read_bytes() == b"archive"


def test_update_app_from_release_archive_rejects_unverified_archive(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    from pioreactor.release_archive import ReleaseArchiveVerificationError

    queued = False

    def fake_verify_release_archive(_archive_location: str, expected_version: str | None = None) -> None:
        raise ReleaseArchiveVerificationError("bad signature")

    def fake_update_app_from_release_archive_across_cluster(_archive_location: str, units: str) -> str:
        nonlocal queued
        queued = True
        return "task"

    monkeypatch.setattr("pioreactor.web.api.verify_release_archive", fake_verify_release_archive)
    monkeypatch.setattr(
        "pioreactor.web.api.tasks.queue_archive_update",
        fake_update_app_from_release_archive_across_cluster,
    )

    response = client.post(
        "/api/system/update_from_archive",
        json={"release_archive_location": "/tmp/release_26.5.2.zip", "units": "$broadcast"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Release archive failed verification"
    assert queued is False


def test_job_settings_unit_api_does_not_advertise_patch(client: FlaskClient) -> None:
    get_response = client.get("/unit_api/experiments/exp1/jobs/unknown")
    assert get_response.status_code == 404
    assert get_response.get_json()["error"] == "No record of job `unknown` in experiment `exp1`."

    patch_response = client.patch(
        "/unit_api/experiments/exp1/jobs/unknown",
        json={"settings": {"target_rpm": 500}},
    )
    assert patch_response.status_code == 405
    assert patch_response.get_json()["status"] == 405
    assert patch_response.get_json()["error"] == "The method is not allowed for the requested URL."


def test_job_snapshot_across_stop_and_restart(client: FlaskClient, local_profile_worker: None) -> None:
    from pioreactor.background_jobs.stirring import start_stirring
    from pioreactor.experiment_profiles.parser import parse_profile_expression
    from pioreactor.exc import ProfileSettingUnavailable

    endpoint = "/unit_api/experiments/_testing_experiment/jobs/stirring"
    env = {"unit": "unit1"}
    with start_stirring() as stirring:
        snapshot = client.get(endpoint).get_json()
        assert snapshot["state"] == "ready"
        assert "$state" not in snapshot["settings"]
        assert snapshot["settings"]["target_rpm"] == 500.0
        assert client.get("/unit_api/experiments/unrelated/jobs/stirring").status_code == 404

    assert client.get(endpoint).get_json() == {
        "job_name": "stirring",
        "job_id": stirring.job_id,
        "state": "disconnected",
        "settings": {},
    }
    assert parse_profile_expression("::stirring:$state == disconnected", env) is True
    with pytest.raises(ProfileSettingUnavailable):
        parse_profile_expression("::stirring:target_rpm", env)
    with start_stirring() as restarted:
        assert restarted.job_id != stirring.job_id
        assert client.get(endpoint).get_json()["job_id"] == restarted.job_id
        assert parse_profile_expression("::stirring:$state == ready", env) is True


def test_worker_returns_decoded_settings(client: FlaskClient) -> None:
    from pioreactor.utils.job_manager import JobManager

    with JobManager() as jm:
        job_id = jm.register_and_set_running("unit1", "exp1", "test_job", "test", 1, "leader", False)
        jm.upsert_setting(job_id, "sample", {"od": 0.42})
        jm.upsert_setting(job_id, "encoded", b'{"enabled":false}')
        jm.upsert_setting(job_id, "label", b"ready")
        jm.upsert_setting(job_id, "count", 101)
        jm.upsert_setting(job_id, "enabled", False)

        expected = {
            "sample": {"od": 0.42},
            "encoded": {"enabled": False},
            "label": "ready",
            "count": 101,
            "enabled": False,
        }
        endpoint = "/unit_api/experiments/exp1/jobs/test_job"
        settings = client.get(endpoint).get_json()["settings"]
        assert settings == expected
        assert settings["enabled"] is False
        assert jm.get_setting_from_running_job("test_job", "enabled") is False
        jm.upsert_setting(job_id, "$state", "ready")
        jm.set_not_running(job_id)
        stopped = client.get(endpoint).get_json()
        assert stopped["state"] is None
        assert stopped["settings"] == {}


def test_withdrawn_stirring_setting_is_unavailable_over_http(client: FlaskClient) -> None:
    from pioreactor.background_jobs.stirring import start_stirring

    setting = "target_rpm_during_od_reading"
    endpoint = "/unit_api/experiments/_testing_experiment/jobs/stirring"
    with start_stirring() as stirring:
        stirring.add_to_published_settings(setting, {"datatype": "float", "settable": True})
        assert client.get(endpoint).get_json()["settings"][setting] == stirring.target_rpm_during_od_reading
        stirring.remove_from_published_settings(setting)
        assert setting not in client.get(endpoint).get_json()["settings"]


def test_profile_reads_live_od_settings_from_the_running_worker_job(local_profile_worker: None) -> None:
    from pioreactor.exc import ProfileSettingUnavailable
    from pioreactor.experiment_profiles.parser import parse_profile_expression
    from pioreactor.utils.job_manager import JobManager

    env = {"unit": "unit2", "job_name": "od_reading"}
    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            "unit2", "_testing_experiment", "od_reading", "test", 1, "leader", False
        )
        with pytest.raises(ProfileSettingUnavailable, match="od1"):
            parse_profile_expression("::od_reading:od1.od", env)

        for prefix in ("od", "raw_od", "calibrated_od"):
            for channel in range(1, 5):
                setting = f"{prefix}{channel}"
                jm.upsert_setting(job_id, setting, {"od": channel / 10})
                assert parse_profile_expression(f"::od_reading:{setting}.od", env) == channel / 10

        diagnostic = "relative_intensity_of_ir_led"
        jm.upsert_setting(job_id, diagnostic, {diagnostic: 0.98})
        assert parse_profile_expression(f"unit2:od_reading:{diagnostic}.{diagnostic}") == 0.98
        jm.upsert_setting(job_id, "od1", b'{"od":2.5}')
        assert parse_profile_expression("unit():job_name():od1.od > 2", env) is True

        jm.set_not_running(job_id)
        other_job = jm.register_and_set_running(
            "unit2", "other_experiment", "od_reading", "test", 2, "leader", False
        )
        jm.upsert_setting(other_job, "od1", {"od": 9.0})
        with pytest.raises(ProfileSettingUnavailable, match="od1"):
            parse_profile_expression("::od_reading:od1.od", env)


def test_profile_reads_led_intensity_between_jobs(local_profile_worker: None) -> None:
    from pioreactor.actions.led_intensity import led_intensity
    from pioreactor.experiment_profiles.parser import parse_profile_expression

    env = {"unit": "unit1"}
    assert parse_profile_expression("::leds:intensity.B", env) == 0
    assert led_intensity({"B": 37.5}, unit="unit1", experiment="_testing_experiment")
    assert parse_profile_expression("::leds:intensity", env) == {"A": 0, "B": 37.5, "C": 0, "D": 0}
    assert parse_profile_expression("::leds:intensity.B", env) == 37.5


def test_profile_reads_bioreactor_value_without_a_job(
    local_profile_worker: None, client: FlaskClient
) -> None:
    from pioreactor.bioreactor import get_default_bioreactor_value
    from pioreactor.bioreactor import set_bioreactor_value
    from pioreactor.experiment_profiles.parser import parse_profile_expression

    env = {"unit": "unit1"}
    setting = "current_volume_ml"
    set_bioreactor_value("another_experiment", setting, 8.5)
    assert client.get("/unit_api/bioreactor/experiments/another_experiment").json["values"][setting] == 8.5
    expression = "::bioreactor:current_volume_ml.value"
    assert parse_profile_expression(expression, env) == get_default_bioreactor_value(setting)
    set_bioreactor_value("_testing_experiment", setting, 12.5)
    assert parse_profile_expression(expression + " > 12", env) is True
    assert parse_profile_expression(expression, env) == 12.5
    from pioreactor.exc import ProfileSettingUnavailable

    with pytest.raises(ProfileSettingUnavailable):
        parse_profile_expression("::bioreactor:unknown.value", env)


def test_profile_reads_active_pwm_channels(local_profile_worker: None) -> None:
    from pioreactor.experiment_profiles.parser import parse_profile_expression
    from pioreactor.hardware import get_pwm_to_pin_map
    from pioreactor.utils.pwm import PWM
    from tests.utils import FakeMQTTClient

    env = {"unit": "unit1"}
    with PWM(
        get_pwm_to_pin_map()["1"], 100, experiment="_testing_experiment", pub_client=FakeMQTTClient()
    ) as pwm:
        pwm.start(37.5)
        assert parse_profile_expression("::pwms:channel_dc.channels.1", env) == 37.5
        assert parse_profile_expression("unit1:pwms:channel_dc.channels.1") == 37.5
    assert "1" not in parse_profile_expression("::pwms:channel_dc.channels", env)


def test_get_settings_api(client, monkeypatch: MonkeyPatch) -> None:
    from pioreactor.mureq import Response as MureqResponse

    headers = Message()
    headers["Content-Type"] = "application/json"

    def fake_get_from(address: str, endpoint: str, **_kwargs: object) -> MureqResponse:
        assert endpoint == "/unit_api/experiments/exp1/jobs/stirring"
        if address == "unit1":
            return MureqResponse(
                f"http://{address}{endpoint}",
                200,
                headers,
                b'{"job_id":"e12d9312-515f-461b-8fc5-22e336b05cf8","job_name":"stirring","state":"ready","settings":{"target_rpm":500.0}}',
            )
        return MureqResponse(
            f"http://{address}{endpoint}",
            404,
            headers,
            b'{"error":"No record of job `stirring` in experiment `exp1`."}',
        )

    monkeypatch.setattr("pioreactor.web.tasks.resolve_to_address", lambda unit: unit)
    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    r = client.get("/api/workers/$broadcast/experiments/exp1/jobs/stirring")
    r = client.get(r.json["result_url_path"])
    settings_per_unit = r.json["result"]
    assert settings_per_unit["unit2"]["ok"] is False
    assert settings_per_unit["unit1"]["ok"] is True
    assert settings_per_unit["unit1"]["value"]["settings"]["target_rpm"] == 500.0

    r = client.get("/api/workers/unit1/experiments/exp1/jobs/stirring")
    r = client.get(r.json["result_url_path"])
    settings_per_unit = r.json["result"]
    assert settings_per_unit["unit1"]["ok"] is True
    assert settings_per_unit["unit1"]["value"]["settings"]["target_rpm"] == 500.0


def test_get_settings_descriptors(client) -> None:
    response = client.get("/api/settings/descriptors")

    assert response.status_code == 200
    assert isinstance(response.get_json(), list)


def test_get_job_descriptors_for_worker_proxies_unit_api(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    def fake_get_from(*_args, **_kwargs) -> MureqResponse:
        return MureqResponse(
            "http://unit1.local:4999/unit_api/jobs/descriptors",
            200,
            {"Content-Type": "application/json"},
            b'[{"job_name":"worker_plugin","display_name":"Worker plugin","display":true,"published_settings":[]}]',
        )

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)
    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")

    response = client.get("/api/workers/unit1/jobs/descriptors")

    assert response.status_code == 200
    assert response.get_json() == [
        {
            "job_name": "worker_plugin",
            "display_name": "Worker plugin",
            "display": True,
            "published_settings": [],
        }
    ]


def test_get_settings_descriptors_for_worker_proxies_unit_api(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    def fake_get_from(*_args, **_kwargs) -> MureqResponse:
        return MureqResponse(
            "http://unit1.local:4999/unit_api/settings/descriptors",
            200,
            {"Content-Type": "application/json"},
            b'[{"key":"worker_settings","display_name":"Worker settings","display":true,"published_settings":[]}]',
        )

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)
    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")

    response = client.get("/api/workers/unit1/settings/descriptors")

    assert response.status_code == 200
    assert response.get_json() == [
        {
            "key": "worker_settings",
            "display_name": "Worker settings",
            "display": True,
            "published_settings": [],
        }
    ]


def test_get_job_descriptors_for_worker_rejects_broadcast(client) -> None:
    response = client.get("/api/workers/$broadcast/jobs/descriptors")

    assert response.status_code == 400
    assert response.mimetype == "application/json"
    data = response.get_json()
    assert data["error"] == "Cannot fetch job descriptors with $broadcast; choose a specific Pioreactor."
    assert data["status"] == 400


def test_get_settings_descriptors_for_worker_rejects_broadcast(client) -> None:
    response = client.get("/api/workers/$broadcast/settings/descriptors")

    assert response.status_code == 400
    assert response.mimetype == "application/json"
    data = response.get_json()
    assert data["error"] == "Cannot fetch settings descriptors with $broadcast; choose a specific Pioreactor."
    assert data["status"] == 400


def test_get_automation_descriptors_for_worker_proxies_unit_api(client, monkeypatch: MonkeyPatch) -> None:
    import pioreactor.web.api as mod
    from pioreactor.mureq import Response as MureqResponse

    def fake_get_from(*_args, **_kwargs) -> MureqResponse:
        return MureqResponse(
            "http://unit1.local:4999/unit_api/automations/descriptors/dosing",
            200,
            {"Content-Type": "application/json"},
            b'[{"automation_name":"worker_automation","display_name":"Worker automation","description":"Worker-only automation","fields":[]}]',
        )

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)
    monkeypatch.setattr(mod, "resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.utils.networking.resolve_to_address", lambda unit: f"{unit}.local")

    response = client.get("/api/workers/unit1/automations/descriptors/dosing")

    assert response.status_code == 200
    assert response.get_json() == [
        {
            "automation_name": "worker_automation",
            "display_name": "Worker automation",
            "description": "Worker-only automation",
            "fields": [],
        }
    ]


def test_get_automation_descriptors_for_worker_rejects_broadcast(client) -> None:
    response = client.get("/api/workers/$broadcast/automations/descriptors/dosing")

    assert response.status_code == 400
    data = response.get_json()
    assert (
        data["error"] == "Cannot fetch automation descriptors with $broadcast; choose a specific Pioreactor."
    )


def test_update_bioreactor_on_unit_queues_multicast_patch(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_multicast_patch(method: str, endpoint: str, units: list[str], json: dict | None = None) -> str:
        assert method == "PATCH"
        captured["endpoint"] = endpoint
        captured["units"] = units
        captured["json"] = json
        return "task"

    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", fake_multicast_patch)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.patch(
        "/api/workers/unit1/bioreactor/update/experiments/exp1",
        json={"values": {"current_volume_ml": 12.5, "alt_media_fraction": 0.4}},
    )

    assert response.status_code == 202
    assert captured["endpoint"] == "/unit_api/bioreactor/experiments/exp1"
    assert captured["units"] == ["unit1"]
    assert captured["json"] == {"values": {"current_volume_ml": 12.5, "alt_media_fraction": 0.4}}


def test_update_bioreactor_on_unit_old_route_is_not_available(client) -> None:
    response = client.patch(
        "/api/workers/unit1/experiments/exp1/bioreactor",
        json={"values": {"current_volume_ml": 12.5}},
    )

    assert response.status_code == 404


def test_update_next_version_defaults_to_broadcast(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_update_app_across_cluster(units: str = "$broadcast") -> str:
        captured["units"] = units
        return "task"

    monkeypatch.setattr("pioreactor.web.api.tasks.update_app_across_cluster", fake_update_app_across_cluster)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post("/api/system/update_next_version")
    assert response.status_code == 202
    assert captured["units"] == "$broadcast"


def test_update_next_version_accepts_unit_selection(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_update_app_across_cluster(units: str = "$broadcast") -> str:
        captured["units"] = units
        return "task"

    monkeypatch.setattr("pioreactor.web.api.tasks.update_app_across_cluster", fake_update_app_across_cluster)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post("/api/system/update_next_version", json={"units": "unit2"})
    assert response.status_code == 202
    assert captured["units"] == "unit2"


def test_system_upload_uses_unique_staged_temp_archive_name(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("pioreactor.web.api.tempfile.gettempdir", lambda: str(tmp_path))

    response = client.post(
        "/api/system/upload",
        data={"file": (BytesIO(b"archive-bytes"), "release_26.4.2.zip")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    payload = response.get_json()
    save_path = Path(payload["save_path"])

    assert save_path.parent == tmp_path
    assert save_path.name.startswith("pioreactor_update_archive_")
    assert save_path.name.endswith("_release_26.4.2.zip")
    assert save_path.read_bytes() == b"archive-bytes"


def test_system_upload_rejects_oversized_request_before_staging_file(
    client: FlaskClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("pioreactor.web.api.tempfile.gettempdir", lambda: str(tmp_path))
    archive = tmp_path / "oversized-release.zip"
    with archive.open("wb") as archive_file:
        archive_file.truncate(60_000_001)

    with archive.open("rb") as archive_file:
        response = client.post(
            "/api/system/upload",
            data={"file": (archive_file, "release.zip")},
            content_type="multipart/form-data",
        )

    assert response.status_code == 413
    assert response.get_json()["error"] == "Upload too large"
    assert list(tmp_path.glob("pioreactor_update_archive_*")) == []


def test_zipped_calibrations_unwraps_raw_fanout_envelopes(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("od.yaml", "calibration-data")

    class FakeTask:
        def get(self, blocking: bool, timeout: float) -> dict[str, object]:
            return {
                "unit1": {"ok": True, "unit": "unit1", "value": archive.getvalue()},
                "unit2": {
                    "ok": False,
                    "unit": "unit2",
                    "error": {"kind": "connection_error", "message": "Could not reach unit2."},
                    "status_code": None,
                    "retryable": True,
                },
            }

    monkeypatch.setattr("pioreactor.web.api.fanout.broadcast_across_workers", lambda *a, **k: FakeTask())

    response = client.get("/api/workers/$broadcast/zipped_calibrations")

    assert response.status_code == 200
    with zipfile.ZipFile(BytesIO(response.data), "r") as zf:
        assert zf.read("unit1/od.yaml") == b"calibration-data"
        assert all(not name.startswith("unit2/") for name in zf.namelist())


@pytest.mark.parametrize("target", ["unit1", "$broadcast"])
def test_zipped_dot_pioreactor_preserves_worker_files_and_compression(
    client: FlaskClient, monkeypatch: MonkeyPatch, target: str
) -> None:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("config.ini", "[section]\n")
        zf.writestr("still.jpg", b"jpeg", compress_type=zipfile.ZIP_STORED)

    units = ["unit1", "unit2"] if target == "$broadcast" else [target]
    task = Mock()
    task.get.return_value = {unit: {"ok": True, "unit": unit, "value": archive.getvalue()} for unit in units}
    monkeypatch.setattr("pioreactor.web.api.multicast_to_unit", lambda *a, **k: task)
    monkeypatch.setattr("pioreactor.web.api.fanout.broadcast_across_cluster", lambda *a, **k: task)

    response = client.get(f"/api/units/{target}/zipped_dot_pioreactor")

    assert response.status_code == 200
    with zipfile.ZipFile(BytesIO(response.data), "r") as zf:
        for unit in units:
            prefix = f"{unit}/" if target == "$broadcast" else ""
            assert zf.read(prefix + "config.ini") == b"[section]\n"
            assert zf.getinfo(prefix + "config.ini").compress_type == zipfile.ZIP_DEFLATED
            assert zf.read(prefix + "still.jpg") == b"jpeg"
            assert zf.getinfo(prefix + "still.jpg").compress_type == zipfile.ZIP_STORED


def test_zipped_dot_pioreactor_single_unit_rejects_failed_fanout_envelope(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    class FakeTask:
        def get(self, blocking: bool, timeout: float) -> dict[str, object]:
            return {
                "unit1": {
                    "ok": False,
                    "unit": "unit1",
                    "error": {"kind": "connection_error", "message": "Could not reach unit1."},
                    "status_code": None,
                    "retryable": True,
                }
            }

    monkeypatch.setattr("pioreactor.web.api.multicast_to_unit", lambda *a, **k: FakeTask())

    response = client.get("/api/units/unit1/zipped_dot_pioreactor")

    assert response.status_code == 502
    assert response.get_json()["error"] == "No data received from worker"


def test_cached_multicast_get_reuses_cached_unit_payloads(monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web import cache

    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", ["unit1"])

    calls: list[str] = []

    def fake_request_unit(method: str, unit: str, endpoint: str, **_kwargs: object) -> tuple[str, object]:
        calls.append(unit)
        assert endpoint == "/unit_api/calibrations"
        return unit, {"od90": [{"calibration_name": "cached-on-leader"}]}

    monkeypatch.setattr("pioreactor.web.tasks._request_unit", fake_request_unit)

    first = cache.cached_multicast_get(cache.CALIBRATIONS, ["unit1"])
    second = cache.cached_multicast_get(cache.CALIBRATIONS, ["unit1"])

    first_payload = first.get(blocking=True, timeout=1)
    assert first_payload == {
        "unit1": {
            "ok": True,
            "unit": "unit1",
            "value": {"od90": [{"calibration_name": "cached-on-leader"}]},
        }
    }
    assert second.get(blocking=True, timeout=1) == first_payload
    assert calls == ["unit1"]

    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", ["unit1"])


def test_cached_multicast_get_fetches_only_cache_misses(monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web import cache

    units = ["unit1", "unit2"]
    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", units)

    calls: list[str] = []

    def fake_request_unit(method: str, unit: str, endpoint: str, **_kwargs: object) -> tuple[str, object]:
        calls.append(unit)
        return unit, {"od90": [{"calibration_name": f"{unit}-calibration"}]}

    monkeypatch.setattr("pioreactor.web.tasks._request_unit", fake_request_unit)

    cache.cached_multicast_get(cache.CALIBRATIONS, ["unit1"]).get(blocking=True, timeout=1)
    payload = cache.cached_multicast_get(cache.CALIBRATIONS, units).get(blocking=True, timeout=1)

    assert calls == ["unit1", "unit2"]
    assert list(payload) == units
    assert payload["unit2"]["value"] == {"od90": [{"calibration_name": "unit2-calibration"}]}

    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", units)


def test_cached_multicast_get_does_not_cache_unit_failures(monkeypatch: MonkeyPatch) -> None:
    from pioreactor.web import cache
    from pioreactor.web import tasks

    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", ["unit1"])

    calls = 0

    def fake_request_unit(method: str, unit: str, endpoint: str, **_kwargs: object) -> tuple[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return unit, tasks.fanout_failure(
                unit, "connection_error", "Could not reach unit1.", retryable=True
            )
        return unit, {"od90": [{"calibration_name": "after-retry"}]}

    monkeypatch.setattr("pioreactor.web.tasks._request_unit", fake_request_unit)

    first = cache.cached_multicast_get(cache.CALIBRATIONS, ["unit1"])
    assert first.get(blocking=True, timeout=1)["unit1"]["ok"] is False

    second = cache.cached_multicast_get(cache.CALIBRATIONS, ["unit1"])
    assert second.get(blocking=True, timeout=1) == {
        "unit1": {
            "ok": True,
            "unit": "unit1",
            "value": {"od90": [{"calibration_name": "after-retry"}]},
        }
    }
    assert calls == 2

    cache.clear_multicast_get_cache("calibrations", "/unit_api/calibrations", ["unit1"])


def test_get_all_calibrations_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/workers/$broadcast/calibrations")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "calibrations"
    assert captured["endpoint"] == "/unit_api/calibrations"
    assert captured["units"] == ["unit4", "unit3", "unit2", "unit1"]
    assert captured["timeout"] == 5.0


def test_get_calibration_protocols_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/workers/$broadcast/calibration_protocols")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "calibration_protocols"
    assert captured["endpoint"] == "/unit_api/calibration_protocols"
    assert captured["units"] == ["unit4", "unit3", "unit2", "unit1"]
    assert captured["timeout"] == 5.0


def test_get_all_active_calibrations_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/workers/$broadcast/active_calibrations")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "active_calibrations"
    assert captured["endpoint"] == "/unit_api/active_calibrations"
    assert captured["units"] == ["unit4", "unit3", "unit2", "unit1"]
    assert captured["timeout"] == 5.0


def test_create_calibration_invalidates_cached_worker_payloads(client, monkeypatch: MonkeyPatch) -> None:
    captured_calls: list[tuple[str, str, list[str]]] = []

    def fake_invalidate_multicast_get_cache(targets: list[object], units: list[str]) -> None:
        captured_calls.extend((target.namespace, target.endpoint, units) for target in targets)

    monkeypatch.setattr(
        "pioreactor.web.api.cache.invalidate_multicast_get_cache", fake_invalidate_multicast_get_cache
    )
    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", lambda *args, **kwargs: "task")
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post(
        "/api/workers/unit1/calibrations/media_pump",
        json={"calibration_data": _build_valid_calibration_yaml("uploaded_for_cache"), "set_as_active": True},
    )

    assert response.status_code == 202
    assert captured_calls == [
        ("calibrations", "/unit_api/calibrations", ["unit1"]),
        ("active_calibrations", "/unit_api/active_calibrations", ["unit1"]),
    ]


def test_get_all_estimators_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/workers/$broadcast/estimators")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "estimators"
    assert captured["endpoint"] == "/unit_api/estimators"
    assert captured["units"] == ["unit4", "unit3", "unit2", "unit1"]
    assert captured["timeout"] == 5.0


def test_get_all_active_estimators_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/workers/$broadcast/active_estimators")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "active_estimators"
    assert captured["endpoint"] == "/unit_api/active_estimators"
    assert captured["units"] == ["unit4", "unit3", "unit2", "unit1"]
    assert captured["timeout"] == 5.0


def test_set_active_estimator_invalidates_estimator_cache(client, monkeypatch: MonkeyPatch) -> None:
    captured_calls: list[tuple[str, str, list[str]]] = []

    def fake_invalidate_multicast_get_cache(targets: list[object], units: list[str]) -> None:
        captured_calls.extend((target.namespace, target.endpoint, units) for target in targets)

    monkeypatch.setattr(
        "pioreactor.web.api.cache.invalidate_multicast_get_cache", fake_invalidate_multicast_get_cache
    )
    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", lambda *args, **kwargs: "task")
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.patch("/api/workers/unit1/active_estimators/od90/example-estimator")

    assert response.status_code == 202
    assert captured_calls == [
        ("active_estimators", "/unit_api/active_estimators", ["unit1"]),
        ("estimators", "/unit_api/estimators", ["unit1"]),
    ]


def test_get_plugins_on_machine_queues_cached_multicast_get(client, monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_cached_multicast_get(target: object, units: list[str], timeout: float = 5.0) -> str:
        captured["cache_namespace"] = target.namespace
        captured["endpoint"] = target.endpoint
        captured["units"] = units
        captured["timeout"] = timeout
        return "task"

    monkeypatch.setattr("pioreactor.web.api.cache.cached_multicast_get", fake_cached_multicast_get)
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.get("/api/units/$broadcast/plugins/installed")

    assert response.status_code == 202
    assert captured["cache_namespace"] == "plugins_installed"
    assert captured["endpoint"] == "/unit_api/plugins/installed"
    assert set(captured["units"]) == {"localhost", "unit1", "unit2", "unit3", "unit4"}
    assert captured["timeout"] == 5.0


def test_install_plugin_invalidates_plugins_cache(client, monkeypatch: MonkeyPatch) -> None:
    captured_calls: list[tuple[str, str, list[str]]] = []

    def fake_invalidate_multicast_get_cache(targets: list[object], units: list[str]) -> None:
        captured_calls.extend((target.namespace, target.endpoint, units) for target in targets)

    monkeypatch.setattr(
        "pioreactor.web.api.cache.invalidate_multicast_get_cache", fake_invalidate_multicast_get_cache
    )
    monkeypatch.setattr("pioreactor.web.api.tasks.multicast", lambda *args, **kwargs: "task")
    monkeypatch.setattr("pioreactor.web.api.create_task_response", lambda task: ({"task": task}, 202))

    response = client.post("/api/units/unit1/plugins/install", json={"args": ["example-plugin"]})

    assert response.status_code == 202
    assert captured_calls == [
        ("plugins_installed", "/unit_api/plugins/installed", ["unit1"]),
        ("calibration_protocols", "/unit_api/calibration_protocols", ["unit1"]),
    ]
