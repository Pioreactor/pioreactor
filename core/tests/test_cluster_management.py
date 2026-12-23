# -*- coding: utf-8 -*-
"""
Tests for cluster_management API interactions against the leader webserver.
"""
import pytest
from click.testing import CliRunner
from pioreactor import cluster_management
from pioreactor.cluster_management import add_worker
from pioreactor.cluster_management import cluster_status
from pioreactor.cluster_management import get_active_workers_in_experiment
from pioreactor.cluster_management import get_active_workers_in_inventory
from pioreactor.cluster_management import get_workers_in_experiment
from pioreactor.cluster_management import get_workers_in_inventory
from pioreactor.mureq import Response
from pioreactor.utils.networking import DiscoveredWorker


def test_get_workers_in_inventory(active_workers_in_cluster) -> None:
    """get_workers_in_inventory should return all workers including inactive ones"""
    units = get_workers_in_inventory()
    assert isinstance(units, tuple)
    # mock returns active_workers plus one notactiveworker
    expected = set(active_workers_in_cluster) | {"notactiveworker"}
    assert set(units) == expected


def test_get_active_workers_in_inventory(active_workers_in_cluster) -> None:
    """get_active_workers_in_inventory should return only active workers"""
    units = get_active_workers_in_inventory()
    assert isinstance(units, tuple)
    assert set(units) == set(active_workers_in_cluster)


def test_workers_in_experiment_respect_assignment_and_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    assignments = {
        "/api/experiments/first/workers": (
            b'[{"pioreactor_unit":"unit1","is_active":1},{"pioreactor_unit":"unit2","is_active":0}]'
        ),
        "/api/experiments/second/workers": b'[{"pioreactor_unit":"unit3","is_active":1}]',
    }

    def get_assignments(endpoint: str) -> Response:
        return Response(endpoint, 200, {}, assignments[endpoint])

    monkeypatch.setattr(cluster_management, "get_from_leader", get_assignments)

    assert set(get_workers_in_experiment("first")) == {"unit1", "unit2"}
    assert get_active_workers_in_experiment("first") == ("unit1",)
    assert get_workers_in_experiment("second") == ("unit3",)
    assert get_active_workers_in_experiment("second") == ("unit3",)


def test_cluster_status_surfaces_structured_api_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "pioreactor.cluster_management.get_from_leader",
        lambda *_args, **_kwargs: Response(
            "http://localhost:4999/api/workers",
            503,
            {"Content-Type": "application/json"},
            (
                b'{"error":"Unable to list workers.","status":503,'
                b'"cause":"Database is unavailable.","remediation":"Retry after the database starts."}'
            ),
        ),
    )

    result = CliRunner().invoke(cluster_status)

    assert result.exit_code == 1
    assert result.output == (
        "Error: Unable to get workers. HTTP 503: Unable to list workers. "
        "Cause: Database is unavailable. Remediation: Retry after the database starts.\n"
    )


class _AddWorkerEvents:
    """Stubs everything `pio workers add` touches outside the process, and records the calls."""

    def __init__(self, monkeypatch, register_status: int = 201) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock

        self.events: list[tuple] = []

        def run(args: list[str], **kwargs: object) -> SimpleNamespace:
            assert args[0] == "bash"
            self.events.append(("ssh_setup", tuple(args[2:]), kwargs["env"]["SSHPASS"]))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def ssh(address: str, command: str, detach: bool = True) -> None:
            if command == "sudo reboot":
                self.events.append(("reboot", address, detach))
                return
            self.events.append(("join", address, command, detach))

        def register(endpoint: str, json: dict) -> Response:
            self.events.append(("register", json))
            return Response("http://leader/api/workers", register_status, {}, b"{}")

        monkeypatch.setattr(cluster_management.whoami, "get_unit_name", lambda: "leader")
        monkeypatch.setattr(cluster_management.whoami, "is_testing_env", lambda: False)
        monkeypatch.setattr(cluster_management, "create_logger", lambda *_args, **_kwargs: Mock())
        monkeypatch.setattr(
            cluster_management.networking, "discover_workers_on_network", lambda terminate: iter(())
        )
        monkeypatch.setattr(cluster_management, "put_into_leader", register)
        monkeypatch.setattr(
            cluster_management,
            "set_config_value_in_file",
            lambda _path, section, key, value: self.events.append(("address", section, key, value)),
        )
        monkeypatch.setattr(
            cluster_management.networking,
            "cp_file_across_cluster",
            lambda unit, source, target, timeout: self.events.append(("stage", unit, source, target)),
        )
        monkeypatch.setattr(
            cluster_management, "secure_worker_ssh", lambda *args: self.events.append(("secure", *args))
        )
        monkeypatch.setattr(cluster_management.networking, "ssh", ssh)
        monkeypatch.setattr(cluster_management.subprocess, "run", run)

    def names(self) -> list[str]:
        return [event[0] for event in self.events]


def test_add_worker_falls_back_from_stale_config_address_to_discovered_ipv4(monkeypatch) -> None:
    events = _AddWorkerEvents(monkeypatch)
    monkeypatch.setattr(cluster_management.config, "get", lambda *_args, **_kwargs: "192.168.1.50")
    monkeypatch.setattr(
        cluster_management.networking,
        "discover_workers_on_network",
        lambda terminate: iter([DiscoveredWorker(hostname="unit1", ipv4_address="192.168.1.99")]),
    )
    monkeypatch.setattr(
        cluster_management.networking,
        "is_address_on_network",
        lambda address, timeout=10.0: address == "192.168.1.99",
    )

    result = CliRunner().invoke(add_worker, ["unit1"])

    assert result.exit_code == 0, result.output
    assert events.events[0] == ("ssh_setup", ("unit1", "192.168.1.99"), "raspberry")
    # A discovered address may be a DHCP lease, so it isn't pinned in config.ini.
    assert "address" not in events.names()
    assert next(event for event in events.events if event[0] == "join")[1] == "192.168.1.99"


def test_add_worker_explicit_address_does_not_try_config_or_discovery(monkeypatch) -> None:
    _AddWorkerEvents(monkeypatch)
    captured_addresses: list[str] = []
    discovery_was_called = False

    def discover_workers_on_network(terminate: bool):
        nonlocal discovery_was_called
        discovery_was_called = True
        return iter([DiscoveredWorker(hostname="unit1", ipv4_address="192.168.1.99")])

    def fake_is_address_on_network(address: str, timeout: float = 10.0) -> bool:
        captured_addresses.append(address)
        return True

    monkeypatch.setattr(cluster_management.config, "get", lambda *_args, **_kwargs: "192.168.1.50")
    monkeypatch.setattr(
        cluster_management.networking,
        "discover_workers_on_network",
        discover_workers_on_network,
    )
    monkeypatch.setattr(cluster_management.networking, "is_address_on_network", fake_is_address_on_network)

    result = CliRunner().invoke(add_worker, ["unit1", "--address", "unit1.local", "-p", "secret"])

    assert result.exit_code == 0, result.output
    assert captured_addresses == ["unit1.local"]
    assert discovery_was_called is False


@pytest.mark.parametrize("selected", [True, False])
def test_add_worker_registers_before_configuring_then_reboots(
    monkeypatch: pytest.MonkeyPatch, selected: bool
) -> None:
    events = _AddWorkerEvents(monkeypatch)
    monkeypatch.setattr(cluster_management, "_find_reachable_worker_add_address", lambda *a: "10.0.0.5")

    args = ["unit1", "-m", "pioreactor_40ml", "-v", "1.5"] if selected else ["unit1"]
    result = CliRunner().invoke(add_worker, args)

    assert result.exit_code == 0, result.output
    assert events.names() == ["ssh_setup", "register", "stage", "join", "secure", "reboot"]
    register = events.events[1]
    assert register[1] == {
        "pioreactor_unit": "unit1",
        "model_name": "pioreactor_40ml" if selected else None,
        "model_version": "1.5" if selected else None,
    }
    _, stage_address, source, staged_file = events.events[2]
    assert stage_address == "10.0.0.5"
    assert source == str(cluster_management.resolve_global_config_path())
    assert staged_file == ".pioreactor/.incoming-config.ini"
    _, _, join_command, detached = events.events[3]
    assert staged_file in join_command
    assert detached is False
    assert events.events[4] == ("secure", "unit1", "10.0.0.5", "leader")
    assert events.events[5] == ("reboot", "10.0.0.5", True)
    assert "cluster join " in join_command
    assert "--staged-config " in join_command
    assert ("--model-name pioreactor_40ml --model-version 1.5" in join_command) is selected


@pytest.mark.parametrize(
    "address, pinned", [("10.0.0.5", True), ("unit1.local", False), ("2001:db8::5", False)]
)
def test_add_worker_pins_only_a_user_provided_ipv4_address(
    monkeypatch: pytest.MonkeyPatch, address: str, pinned: bool
) -> None:
    events = _AddWorkerEvents(monkeypatch)
    monkeypatch.setattr(cluster_management, "_find_reachable_worker_add_address", lambda *a: address)

    result = CliRunner().invoke(add_worker, ["unit1", "--address", address])

    assert result.exit_code == 0, result.output
    assert (("address", "cluster.addresses", "unit1", address) in events.events) is pinned


@pytest.mark.parametrize(
    "args, register_status, expected_error",
    [
        (["unit1.local"], 201, "Error: Please provide the hostname without the `.local` suffix."),
        (["leader"], 201, "Error: You cannot add the current leader Pioreactor as a worker this way."),
        (["unit1"], 400, "Error: Did not add worker unit1 to the inventory. HTTP 400."),
    ],
)
def test_add_worker_failures_end_with_an_error_line(
    monkeypatch: pytest.MonkeyPatch, args: list[str], register_status: int, expected_error: str
) -> None:
    # The UI shows the last `Error: ` line of `pio workers add`, so every failure must end with one.
    _AddWorkerEvents(monkeypatch, register_status=register_status)
    monkeypatch.setattr(cluster_management, "_find_reachable_worker_add_address", lambda *a: "10.0.0.5")

    result = CliRunner().invoke(add_worker, args)

    assert result.exit_code == 1
    assert result.output.strip().splitlines()[-1].startswith(expected_error)


def test_update_active_sends_the_new_active_value_for_the_worker(monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    def put(endpoint: str, json: dict) -> Response:
        calls.append((endpoint, json))
        return Response(f"http://leader{endpoint}", 200, {}, b"{}")

    monkeypatch.setattr(cluster_management, "put_into_leader", put)

    result = CliRunner().invoke(cluster_management.update_active, ["worker1", "0"])

    assert result.exit_code == 0, result.output
    assert calls == [("/api/workers/worker1/is_active", {"is_active": 0})]
    assert result.output == "Updated worker1's active to False\n"


def test_assign_worker_reports_saved_assignment_and_mqtt_retry_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(endpoint: str, **kwargs: object) -> Response:
        return Response(
            endpoint,
            503,
            {},
            b'{"error":"Assignment saved, but publishing failed.","status":503,"remediation":"Retry the same assignment."}',
        )

    monkeypatch.setattr(cluster_management, "put_into_leader", unavailable)
    result = CliRunner().invoke(cluster_management.assign_worker_to_experiment, ["worker1", "exp1"])
    assert result.exit_code != 0
    assert "Assignment saved" in result.output
    assert "Retry the same assignment." in result.output


def test_failed_ssh_confirmation_does_not_reboot_during_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    events = _AddWorkerEvents(monkeypatch)
    monkeypatch.setattr(cluster_management, "_find_reachable_worker_add_address", lambda *a: "10.0.0.5")
    monkeypatch.setattr(
        cluster_management, "secure_worker_ssh", Mock(side_effect=cluster_management.SSHError("offline"))
    )
    result = CliRunner().invoke(add_worker, ["unit1"])
    assert result.exit_code == 1
    assert "joined but was not rebooted" in result.output
    assert "reboot" not in events.names()
