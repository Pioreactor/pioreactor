# -*- coding: utf-8 -*-
# test_cli.py
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from typing import Iterator
from unittest.mock import Mock

import click
import pioreactor.config as config_module
import pytest
from click.testing import CliRunner
from pioreactor import bioreactor
from pioreactor import exc
from pioreactor import structs
from pioreactor import whoami
from pioreactor.cli.pio import pio
from pioreactor.cli.pios import kill
from pioreactor.cli.pios import parse_click_arguments
from pioreactor.cli.pios import pios
from pioreactor.cli.pios import reboot
from pioreactor.cli.pios import run
from pioreactor.cli.pios import shutdown
from pioreactor.cli.status_checks import check_dot_pioreactor_tree
from pioreactor.cli.status_checks import ExpectedOwner
from pioreactor.config import get_config
from pioreactor.config import get_leader_hostname
from pioreactor.config import resolve_global_config_path
from pioreactor.config import resolve_local_config_path
from pioreactor.config import temporary_config_change
from pioreactor.mureq import Response
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.networking import DiscoveredWorker
from pioreactor.utils.networking import resolve_to_address
from pioreactor.utils.sqlite_cache import cache as sqlite_cache
from tests.conftest import capture_requests
from tests.utils import wait_for


@pytest.fixture(autouse=True)
def restore_config_singleton_after_cli_test() -> Iterator[None]:
    original_config = config_module.config

    yield

    config_module.config = original_config
    config_module.get_config.cache_clear()
    config_module.get_leader_hostname.cache_clear()
    config_module.get_leader_address.cache_clear()
    config_module._get_mqtt_address.cache_clear()
    whoami.am_I_leader.cache_clear()
    # Reload now. Otherwise the next test to read the config caches it for the whole session, even if that
    # test points GLOBAL_CONFIG at a temporary file.
    config_module.get_config()


def test_run_exits_if_command_not_found() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["run", "no_command"])
    assert result.exit_code == 2


def test_workers_discover_prints_hostname_and_ipv4(monkeypatch) -> None:
    monkeypatch.setattr(
        "pioreactor.utils.networking.discover_workers_on_network",
        lambda terminate: iter(
            [
                DiscoveredWorker(hostname="unit1", ipv4_address="192.168.1.10"),
                DiscoveredWorker(hostname="unit2", ipv4_address="192.168.1.11"),
            ]
        ),
    )

    runner = CliRunner()
    result = runner.invoke(pio, ["workers", "discover", "--terminate"])

    assert result.exit_code == 0
    assert result.output == "unit1\t192.168.1.10\nunit2\t192.168.1.11\n"


def test_run() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["run"])
    assert result.exit_code == 0


def test_pio_mqtt_subscribes_with_exactly_once(monkeypatch) -> None:
    import pioreactor.config as config_module

    captured_args: list[str] = []

    class FakePopen:
        def __init__(self, args: list[str], **kwargs) -> None:
            captured_args.extend(args)
            self.stdout: Iterator[str] = iter([])

        def __enter__(self) -> "FakePopen":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    with temporary_config_change(config_module.config, "mqtt", "username", "custom-user"):
        with temporary_config_change(config_module.config, "mqtt", "password", "custom-password"):
            runner = CliRunner()
            result = runner.invoke(pio, ["mqtt", "-t", "pioreactor/unit/exp/events/dosing"])

    assert result.exit_code == 0
    assert captured_args == [
        "mosquitto_sub",
        "-h",
        config_module.mqtt_address,
        "-p",
        str(config_module.get_mqtt_connection()[1]),
        "-v",
        "-t",
        "pioreactor/unit/exp/events/dosing",
        "-q",
        "2",
        "-F",
        "%19.19I||%t||%p",
        "-u",
        "custom-user",
        "-P",
        "custom-password",
    ]


def test_pio_config_get(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local

[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "unit_config.ini").write_text(
        """
[mqtt]
broker_address=local-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "get", "mqtt", "broker_address"])
        assert result.exit_code == 0
        assert result.output == "local-broker\n"
    finally:
        get_config.cache_clear()


def test_pio_config_get_shared_reads_only_shared_file(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "unit_config.ini").write_text(
        """
[mqtt]
broker_address=local-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(tmp_path / "config.ini"))
    monkeypatch.setenv("LOCAL_CONFIG", str(tmp_path / "unit_config.ini"))
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "get", "mqtt", "broker_address", "--shared"])
        assert result.exit_code == 0
        assert result.output == "global-broker\n"
    finally:
        get_config.cache_clear()


def test_pio_config_get_specific_reads_only_specific_file(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "unit_config.ini").write_text(
        """
[mqtt]
broker_address=local-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(tmp_path / "config.ini"))
    monkeypatch.setenv("LOCAL_CONFIG", str(tmp_path / "unit_config.ini"))
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "get", "mqtt", "broker_address", "--specific"])
        assert result.exit_code == 0
        assert result.output == "local-broker\n"
    finally:
        get_config.cache_clear()


def test_pio_config_get_missing_key(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local

[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "get", "mqtt", "missing"])
        assert result.exit_code != 0
        assert "Key 'missing' not found in section 'mqtt'." in result.output
    finally:
        get_config.cache_clear()


def test_pio_config_get_shared_missing_derived_section_errors(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[PWM]
0=stirring
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(tmp_path / "config.ini"))
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "get", "PWM_reverse", "stirring", "--shared"])
        assert result.exit_code != 0
        assert "Section 'PWM_reverse' not found in config file." in result.output
    finally:
        get_config.cache_clear()


def test_pio_config_get_rejects_both_targets(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(tmp_path / "config.ini"))
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    runner = CliRunner()
    result = runner.invoke(
        pio,
        ["config", "get", "mqtt", "broker_address", "--shared", "--specific"],
    )
    assert result.exit_code != 0
    assert "Specify at most one of --shared or --specific." in result.output


def test_pio_config_set_preserves_existing_file_mode(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.ini"
    config_path.write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local

[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )
    config_path.chmod(0o664)

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setenv("GLOBAL_CONFIG", str(config_path))
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "set", "mqtt", "broker_address", "updated-broker", "--shared"])
        assert result.exit_code == 0
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o664
    finally:
        get_config.cache_clear()


def test_pio_config_set_shared_is_noop_if_not_leader(tmp_path: Path, monkeypatch) -> None:
    original_shared_text = """
[mqtt]
broker_address=global-broker
""".strip()
    (tmp_path / "config.ini").write_text(original_shared_text, encoding="utf-8")

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(pio, ["config", "set", "mqtt", "broker_address", "updated-broker", "--shared"])
        assert result.exit_code == 0
        assert (tmp_path / "config.ini").read_text(encoding="utf-8") == original_shared_text
    finally:
        get_config.cache_clear()


def test_pio_config_set_specific_uses_dot_pioreactor_fallback(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local
""".strip(),
        encoding="utf-8",
    )
    unit_config_path = tmp_path / "unit_config.ini"
    unit_config_path.write_text(
        """
[mqtt]
broker_address=local-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(
            pio, ["config", "set", "mqtt", "broker_address", "updated-broker", "--specific"]
        )

        assert result.exit_code == 0
        assert "broker_address=updated-broker" in unit_config_path.read_text(encoding="utf-8")
    finally:
        get_config.cache_clear()


def test_pio_config_set_requires_exactly_one_target(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    runner = CliRunner()

    result = runner.invoke(pio, ["config", "set", "mqtt", "broker_address", "updated-broker"])
    assert result.exit_code != 0
    assert "Specify exactly one of --shared or --specific." in result.output

    result = runner.invoke(
        pio,
        ["config", "set", "mqtt", "broker_address", "updated-broker", "--shared", "--specific"],
    )
    assert result.exit_code != 0
    assert "Specify exactly one of --shared or --specific." in result.output


def test_pio_config_shortcut_lookup_is_not_supported() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["config", "mqtt", "broker_address"])
    assert result.exit_code != 0
    assert "No such command 'mqtt'." in result.output


def test_pio_config_show_section_and_key_filter(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local

[mqtt]
broker_address=global-broker
""".strip()
    )
    (tmp_path / "unit_config.ini").write_text(
        """
[mqtt]
broker_address=local-broker
""".strip()
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(
            pio,
            ["config", "show", "--json", "--section", "mqtt", "--key", "broker_address"],
        )
        assert result.exit_code == 0
        assert json.loads(result.output) == {"mqtt": {"broker_address": "local-broker"}}
    finally:
        get_config.cache_clear()


def test_pio_config_show_with_source_uses_dot_pioreactor_fallback(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.ini").write_text(
        """
[cluster.topology]
leader_hostname=leader
leader_address=leader.local

[mqtt]
broker_address=global-broker
""".strip(),
        encoding="utf-8",
    )
    (tmp_path / "unit_config.ini").write_text(
        """
[mqtt]
broker_address=local-broker
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("DOT_PIOREACTOR", str(tmp_path))
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    get_config.cache_clear()
    try:
        runner = CliRunner()
        result = runner.invoke(
            pio,
            ["config", "show", "--json", "--with-source", "--section", "mqtt", "--key", "broker_address"],
        )

        assert result.exit_code == 0
        assert json.loads(result.output) == {
            "mqtt": {"broker_address": {"value": "local-broker", "source": "local"}}
        }
    finally:
        get_config.cache_clear()


def test_config_path_resolvers_use_testing_fallback(monkeypatch) -> None:
    monkeypatch.delenv("GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("LOCAL_CONFIG", raising=False)
    monkeypatch.delenv("DOT_PIOREACTOR", raising=False)

    assert resolve_global_config_path() == Path(".pioreactor/config.ini")
    assert resolve_local_config_path() == Path(".pioreactor/unit_config.ini")


def test_pio_config_show_key_requires_section() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["config", "show", "--key", "broker_address"])
    assert result.exit_code != 0
    assert "--key requires --section." in result.output


@pytest.fixture(scope="module", autouse=True)
def small_dot_pioreactor_for_status_checks(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    # `pio status` stats every file in this tree. A development tree can hold tens of thousands.
    root = tmp_path_factory.mktemp("dot_pioreactor")
    (root / "storage").mkdir()
    (root / "config.ini").touch()
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("pioreactor.cli.status_checks.get_dot_pioreactor_path", lambda: root)
        yield


def test_status_check_counts_permission_problems_in_dot_pioreactor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    for name, mode in (("good.yaml", 0o664), ("not_group_writable.yaml", 0o644)):
        (storage / name).touch()
        (storage / name).chmod(mode)
    tmp_path.chmod(0o2775)
    storage.chmod(0o775)  # missing setgid
    monkeypatch.setattr("pioreactor.cli.status_checks.get_dot_pioreactor_path", lambda: tmp_path)

    check = check_dot_pioreactor_tree(ExpectedOwner(ids=(-1, -1), description="nobody"))

    assert check.status == "WARN"
    assert check.details == (
        f"path={tmp_path} checked=4 wrong_owner=4 expected_owner=nobody "
        "missing_group_write=1 missing_setgid_dirs=1"
    )


def test_pio_status_handles_unassigned_experiment(monkeypatch) -> None:
    def raise_not_assigned(_unit: str) -> str:
        raise exc.NotAssignedAnExperimentError("no experiment assigned")

    monkeypatch.setattr("pioreactor.whoami.get_assigned_experiment_name", raise_not_assigned)

    runner = CliRunner()
    result = runner.invoke(pio, ["status"])

    assert result.exit_code == 0
    experiment_line = next(
        line for line in result.output.splitlines() if line.startswith("identity:experiment")
    )
    assert experiment_line.split() == ["identity:experiment", "OK"]
    assert "worker is not assigned to an experiment" not in result.output


@pytest.mark.parametrize("json_output", [False, True])
def test_pio_status_field_returns_value(json_output: bool) -> None:
    args = ["status", "identity:unit"] + (["--json"] if json_output else [])
    result = CliRunner().invoke(pio, args)

    assert result.exit_code == 0
    if json_output:
        assert json.loads(result.output) == {
            "status": "OK",
            "checks": [{"name": "identity:unit", "status": "OK", "details": whoami.get_unit_name()}],
        }
    else:
        assert result.output == f"{whoami.get_unit_name()}\n"


def test_pio_status_rejects_unknown_field() -> None:
    result = CliRunner().invoke(pio, ["status", "unknown"])

    assert result.exit_code == 2
    assert "Unknown status field: unknown" in result.output


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize(
    ("field", "target", "expected_status"),
    [
        ("identity:experiment", "pioreactor.whoami.get_assigned_experiment_name", "WARN"),
        ("cluster:workers", "pioreactor.cli.status_checks.get_workers_in_inventory", "WARN"),
        ("jobs:running", "pioreactor.utils.job_manager.JobManager.count_running_jobs", "FAIL"),
    ],
)
def test_pio_status_field_lookup_failure_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    json_output: bool,
    field: str,
    target: str,
    expected_status: str,
) -> None:
    def raise_lookup_error(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("lookup unavailable")

    monkeypatch.setattr("pioreactor.whoami.am_I_leader", lambda: True)
    monkeypatch.setattr(target, raise_lookup_error)

    args = ["status", field] + (["--json"] if json_output else [])
    result = CliRunner().invoke(pio, args)

    assert result.exit_code == 1
    if json_output:
        payload = json.loads(result.output)
        assert payload["status"] == expected_status
        assert len(payload["checks"]) == 1
        assert payload["checks"][0]["name"] == field
        assert payload["checks"][0]["status"] == expected_status
        assert "lookup unavailable" in payload["checks"][0]["details"]
    else:
        assert "lookup unavailable" in result.output


def test_pio_status_json_outputs_machine_readable_checks() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] in {"OK", "WARN", "FAIL"}
    assert "Check" not in result.output

    checks = payload["checks"]
    assert isinstance(checks, list)
    identity_checks = [check for check in checks if check["name"].startswith("identity:")]
    assert [check["name"] for check in identity_checks] == [
        "identity:unit",
        "identity:role",
        "identity:experiment",
    ]
    for check in identity_checks:
        assert set(check) == {"name", "status", "details"}
        assert check["status"] == "OK"
    assert identity_checks[0]["details"] == whoami.get_unit_name()

    model_check = next(check for check in checks if check["name"] == "model")
    assert model_check["status"] == "OK"
    assert model_check["details"].startswith("Pioreactor 40ml, v1.5")

    hardware_model_check = next(check for check in checks if check["name"] == "hardware:model")
    assert hardware_model_check["status"] == "OK"
    assert hardware_model_check["details"] in {
        "compatible",
        "skipped: hardware check only applies to HAT v1.x",
    }


def test_pio_status_excludes_long_running_jobs() -> None:
    with JobManager() as job_manager:
        job_manager.register_and_set_running(
            unit=whoami.get_unit_name(),
            experiment=whoami.UNIVERSAL_EXPERIMENT,
            job_name="stirring",
            job_source="test",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )
        job_manager.register_and_set_running(
            unit=whoami.get_unit_name(),
            experiment=whoami.UNIVERSAL_EXPERIMENT,
            job_name="monitor",
            job_source="test",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=True,
        )

    result = CliRunner().invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    running_jobs_check = next(check for check in payload["checks"] if check["name"] == "jobs:running")
    assert running_jobs_check == {
        "name": "jobs:running",
        "status": "OK",
        "details": "count=1",
    }


def test_pio_status_checks_leader_api_health() -> None:
    with temporary_config_change(
        config_module.config,
        "cluster.topology",
        "leader_address",
        "leader.local",
    ):
        with capture_requests() as requests:
            runner = CliRunner()
            result = runner.invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    leader_api_check = next(
        check for check in payload["checks"] if check["name"] == "connectivity:leader_api"
    )
    assert leader_api_check == {
        "name": "connectivity:leader_api",
        "status": "OK",
        "details": "http://leader.local:4999/unit_api/health",
    }
    assert any(request.url == "http://leader.local:4999/unit_api/health" for request in requests)


@pytest.mark.parametrize(
    ("ipv4_address", "expected_status", "expected_details"),
    [
        ("192.168.1.5,10.0.0.2", "OK", "192.168.1.5,10.0.0.2"),
        ("not-an-ip", "FAIL", "not-an-ip (invalid IPv4 address)"),
        ("", "FAIL", "no IPv4 address found"),
    ],
)
def test_pio_status_reports_ipv4_address(
    monkeypatch: pytest.MonkeyPatch,
    ipv4_address: str,
    expected_status: str,
    expected_details: str,
) -> None:
    monkeypatch.setattr("pioreactor.utils.networking.get_ip", lambda: ipv4_address)

    runner = CliRunner()
    result = runner.invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    ipv4_check = next(check for check in payload["checks"] if check["name"] == "connectivity:ipv4")
    assert ipv4_check == {
        "name": "connectivity:ipv4",
        "status": expected_status,
        "details": expected_details,
    }


def test_pio_status_warns_on_model_hardware_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pioreactor.hardware.check_model_hardware_compatibility",
        lambda *_args: {"status": "warning", "reason": "missing I2C devices at 0x48"},
    )

    runner = CliRunner()
    result = runner.invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    hardware_model_check = next(check for check in payload["checks"] if check["name"] == "hardware:model")
    assert hardware_model_check == {
        "name": "hardware:model",
        "status": "WARN",
        "details": "missing I2C devices at 0x48",
    }


@pytest.mark.parametrize("is_leader", [True, False])
@pytest.mark.parametrize("include_self", [True, False])
def test_pio_status_counts_non_self_workers(
    monkeypatch: pytest.MonkeyPatch, is_leader: bool, include_self: bool
) -> None:
    workers = ("worker1", "worker2") + ((whoami.get_unit_name(),) if include_self else ())
    monkeypatch.setattr("pioreactor.whoami.am_I_leader", lambda: is_leader)
    monkeypatch.setattr("pioreactor.cli.status_checks.get_workers_in_inventory", lambda: workers)

    result = CliRunner().invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    checks = json.loads(result.output)["checks"]
    worker_checks = [check for check in checks if check["name"] == "cluster:workers"]
    assert worker_checks == (
        [{"name": "cluster:workers", "status": "OK", "details": "2"}] if is_leader else []
    )


def test_pio_status_handles_internal_errors_without_aborting(monkeypatch) -> None:

    def raise_is_worker() -> bool:
        raise RuntimeError("worker lookup failed")

    def raise_config(*_args, **_kwargs):
        raise RuntimeError("config unavailable")

    class BrokenJobManager:
        def __enter__(self):
            raise RuntimeError("job manager unavailable")

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr("pioreactor.whoami.am_I_a_worker", raise_is_worker)
    monkeypatch.setattr("pioreactor.pubsub.create_webserver_path", raise_config)
    monkeypatch.setattr("pioreactor.config.config.get", raise_config)
    monkeypatch.setattr("pioreactor.config.config.getint", raise_config)
    monkeypatch.setattr("pioreactor.utils.job_manager.JobManager", BrokenJobManager)

    runner = CliRunner()
    result = runner.invoke(pio, ["status"])

    assert result.exit_code == 0
    assert "identity" in result.output
    assert "model" in result.output
    assert "hardware:model" in result.output
    assert "services:web" in result.output
    assert "jobs:running" in result.output
    assert "job manager unavailable" in result.output


def test_pio_status_reports_detected_i2c_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pioreactor.utils.mock.MockI2C.scan", lambda _self: [0x17, 0x48])

    runner = CliRunner()
    result = runner.invoke(pio, ["status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    i2c_check = next(check for check in payload["checks"] if check["name"] == "hardware:i2c_bus1")
    assert i2c_check == {
        "name": "hardware:i2c_bus1",
        "status": "OK",
        "details": "0x17, 0x48",
    }


def test_pio_status_handles_i2c_scan_errors_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_i2c_error(*_args: object, **_kwargs: object) -> list[int]:
        raise RuntimeError("i2c unavailable")

    monkeypatch.setattr("pioreactor.utils.mock.MockI2C.scan", raise_i2c_error)

    runner = CliRunner()
    result = runner.invoke(pio, ["status"])

    assert result.exit_code == 0
    i2c_line = next(line for line in result.output.splitlines() if line.startswith("hardware:i2c_bus1"))
    assert "WARN" in i2c_line
    assert "scan failed (i2c unavailable)" in i2c_line


def test_pio_repair_restores_permissions_and_restarts_inactive_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    storage = dot_pioreactor / "storage"
    storage.mkdir(parents=True)
    dot_pioreactor.chmod(0o700)
    storage.chmod(0o700)
    config_file = dot_pioreactor / "config.ini"
    config_file.touch(mode=0o600)
    outside = tmp_path / "outside"
    outside.touch(mode=0o600)
    link = storage / "external"
    link.symlink_to(outside)

    runtime = tmp_path / "runtime"
    exports = runtime / "exports"
    cache = runtime / "cache"
    exports.mkdir(parents=True)
    cache.mkdir()
    sidecar = cache / "huey.db-wal"
    sidecar.touch(mode=0o600)
    for name, age_minutes in [
        ("stale.csv", 40),
        ("stale.tmp", 40),
        ("export_old.zip", 400),
        ("fresh.csv", 1),
        ("export_recent.zip", 60),
        ("keep.zip", 400),
    ]:
        file = exports / name
        file.touch()
        when = time.time() - age_minutes * 60
        os.utime(file, (when, when))

    # Run the actual file selection, chmod, and cleanup locally. Record ownership and service
    # operations at the OS boundary so the test needs neither root nor systemd.
    owners: dict[Path, str] = {}
    inactive = {"huey.service", "pioreactor_startup_run@mqtt_to_db_streaming.service"}
    restarted: list[str] = []
    real_run = subprocess.run

    def run(command: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        args = command[1:] if command[0] == "sudo" else command.copy()
        args = [
            str(runtime) + arg.removeprefix("/run/pioreactor") if arg.startswith("/run/pioreactor") else arg
            for arg in args
        ]
        for arg in args:
            if Path(arg).is_absolute():
                assert Path(arg).resolve().is_relative_to(tmp_path.resolve())
        if args[0] == "systemctl":
            if args[1] == "is-active":
                return subprocess.CompletedProcess(args, 3 if args[-1] in inactive else 0)
            assert args[1] == "restart"
            restarted.append(args[-1])
        elif "chown" in args:
            owner_at = args.index("pioreactor:www-data")
            if args[0] == "find":
                selector = args[: args.index("-exec")]
                # The test files have their developer's UID/GID. Use different numeric IDs to
                # represent the intended service account on machines where it doesn't exist.
                for flag, account, other_id in [
                    ("-user", "pioreactor", os.getuid() + 1),
                    ("-group", "www-data", os.getgid() + 1),
                ]:
                    if flag in selector:
                        i = selector.index(flag) + 1
                        assert selector[i] == account
                        selector[i] = str(other_id)
                selected = real_run([*selector, "-print0"], capture_output=True, check=True).stdout
                targets = [Path(os.fsdecode(name)) for name in selected.split(b"\0") if name]
            else:
                targets = [Path(name) for name in args[owner_at + 1 :]]
            for target in targets:
                owners[target if "-h" in args else target.resolve()] = args[owner_at]
        elif args[0] == "install":
            target = Path(args[-1])
            owner = args[args.index("-o") + 1]
            group = args[args.index("-g") + 1]
            owners[target] = f"{owner}:{group}"
            for flag in ("-o", "-g"):
                i = args.index(flag)
                del args[i : i + 2]
            return real_run(args, check=check)
        else:
            assert args[0] in {"find", "chmod", "touch"}
            return real_run(args, check=check)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: True)
    monkeypatch.setattr(subprocess, "run", run)

    result = CliRunner().invoke(pio, ["repair"])

    assert result.exit_code == 0, result.exception
    cache_files = {cache / "local_intermittent_pioreactor_metadata.sqlite", cache / "huey.db", sidecar}
    for target in (dot_pioreactor, storage, config_file, link, runtime, exports, cache, *cache_files):
        assert owners[target] == "pioreactor:www-data"
    assert outside not in owners
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert config_file.stat().st_mode & stat.S_IWGRP
    assert not config_file.stat().st_mode & (0o111 | stat.S_IRWXO)
    assert storage.stat().st_mode & stat.S_IWGRP
    for directory, permissions in [(runtime, 0o775), (exports, 0o775), (cache, 0o770)]:
        assert directory.stat().st_mode & 0o777 == permissions
    if sys.platform.startswith("linux"):  # APFS does not retain directory setgid.
        assert all(
            directory.stat().st_mode & stat.S_ISGID
            for directory in (dot_pioreactor, storage, runtime, exports, cache)
        )
    assert all(stat.S_IMODE(file.stat().st_mode) == 0o660 for file in cache_files)
    assert {file.name for file in exports.iterdir()} == {"fresh.csv", "export_recent.zip", "keep.zip"}
    assert sorted(restarted) == sorted(inactive)


def test_pio_repair_does_not_check_mqtt_to_db_streaming_on_workers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: False)

    class DummyResult:
        def __init__(self, returncode: int = 0) -> None:
            self.returncode = returncode

    def record_run(command: list[str], check: bool) -> DummyResult:
        commands.append(command)
        if command == [
            "/usr/bin/systemctl",
            "is-active",
            "--quiet",
            "pioreactor_startup_run@monitor.service",
        ]:
            assert check is False
            return DummyResult(returncode=3)

        if command[:3] == ["/usr/bin/systemctl", "is-active", "--quiet"]:
            assert check is False
        else:
            assert check is True
        return DummyResult()

    monkeypatch.setattr("subprocess.run", record_run)

    runner = CliRunner()
    result = runner.invoke(pio, ["repair"])

    assert result.exit_code == 0
    assert [
        "/usr/bin/systemctl",
        "is-active",
        "--quiet",
        "pioreactor_startup_run@mqtt_to_db_streaming.service",
    ] not in commands
    assert [
        "/usr/bin/sudo",
        "/usr/bin/systemctl",
        "restart",
        "pioreactor_startup_run@monitor.service",
    ] in commands


def test_pio_cache_list_combines_sorts_and_deduplicates_names(tmp_path: Path) -> None:
    temporary_path = tmp_path / "temporary.sqlite"
    persistent_path = tmp_path / "persistent.sqlite"
    config = get_config()

    with temporary_config_change(config, "storage", "temporary_cache", str(temporary_path)):
        with temporary_config_change(config, "storage", "persistent_cache", str(persistent_path)):
            with sqlite_cache("shared", str(temporary_path)) as c:
                c[12] = 0.5
            with sqlite_cache("shared", str(persistent_path)) as c:
                c[("experiment", "setting")] = "value"
            with sqlite_cache("other", str(persistent_path)) as c:
                c["key"] = "value"
            with sqlite_cache("temporary_only", str(temporary_path)):
                pass

            result = CliRunner().invoke(pio, ["cache", "list"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["other", "shared", "temporary_only"]


def test_pio_cache_list_skips_missing_stores_and_non_cache_tables(tmp_path: Path) -> None:
    temporary_path = tmp_path / "missing.sqlite"
    persistent_path = tmp_path / "persistent.sqlite"
    config = get_config()
    with sqlite3.connect(persistent_path) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.execute("CREATE TABLE cacheish (id INTEGER)")
        conn.execute("CREATE TABLE cache_empty (key BLOB, value BLOB)")

    with temporary_config_change(config, "storage", "temporary_cache", str(temporary_path)):
        with temporary_config_change(config, "storage", "persistent_cache", str(persistent_path)):
            result = CliRunner().invoke(pio, ["cache", "list"])

    assert result.exit_code == 0, result.output
    assert result.output == "empty\n"
    assert not temporary_path.exists()


def test_pio_cache_view_without_key_shows_all_keys() -> None:
    cache_name = "test_pio_cache_view_without_key_shows_all_keys"

    try:
        with local_intermittent_storage(cache_name) as c:
            c["b"] = "intermittent_b"
            c["a"] = "intermittent_a"

        with local_persistent_storage(cache_name) as c:
            c["c"] = "persistent_c"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "view", cache_name])

        assert result.exit_code == 0
        assert "a = intermittent_a" in result.output
        assert "b = intermittent_b" in result.output
        assert "c = persistent_c" in result.output
    finally:
        with local_intermittent_storage(cache_name) as c:
            for key in tuple(c.iterkeys()):
                del c[key]
        with local_persistent_storage(cache_name) as c:
            for key in tuple(c.iterkeys()):
                del c[key]


def test_pio_cache_view_handles_tuple_keys() -> None:
    experiment = "test_pio_cache_view_handles_tuple_keys"

    try:
        bioreactor.set_bioreactor_value(experiment, "current_volume_ml", 12.5)
        bioreactor.set_bioreactor_value(experiment, "alt_media_fraction", 0.3)

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "view", "bioreactor"])

        assert result.exit_code == 0
        assert "('test_pio_cache_view_handles_tuple_keys', 'alt_media_fraction') = 0.3" in result.output
        assert "('test_pio_cache_view_handles_tuple_keys', 'current_volume_ml') = 12.5" in result.output
    finally:
        with local_persistent_storage("bioreactor") as c:
            c.pop((experiment, "current_volume_ml"), None)
            c.pop((experiment, "alt_media_fraction"), None)


def test_pio_cache_view_with_key_filters_integer_keys() -> None:
    cache_name = "test_pio_cache_view_with_key_filters_integer_keys"

    try:
        with local_persistent_storage(cache_name) as c:
            c[12] = "twelve"
            c[13] = "thirteen"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "view", cache_name, "12"])

        assert result.exit_code == 0
        assert "12 = twelve" in result.output
        assert "13 = thirteen" not in result.output
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop(12, None)
            c.pop(13, None)


def test_pio_cache_view_with_key_filters_tuple_keys() -> None:
    cache_name = "test_pio_cache_view_with_key_filters_tuple_keys"

    try:
        with local_persistent_storage(cache_name) as c:
            c[("a", "b")] = "first"
            c[("c", "d")] = "second"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "view", cache_name, "('a', 'b')"])

        assert result.exit_code == 0
        assert "('a', 'b') = first" in result.output
        assert "('c', 'd') = second" not in result.output
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop(("a", "b"), None)
            c.pop(("c", "d"), None)


def test_pio_cache_purge_with_key_removes_tuple_keys() -> None:
    cache_name = "test_pio_cache_purge_with_key_removes_tuple_keys"

    try:
        with local_persistent_storage(cache_name) as c:
            c[("a", "b")] = "first"
            c[("c", "d")] = "second"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "purge", cache_name, "('a', 'b')"])

        assert result.exit_code == 0
        assert "Removed key ('a', 'b')" in result.output

        with local_persistent_storage(cache_name) as c:
            assert ("a", "b") not in c
            assert ("c", "d") in c
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop(("a", "b"), None)
            c.pop(("c", "d"), None)


def test_pio_cache_purge_prefers_raw_string_key_over_parsed_literal() -> None:
    cache_name = "test_pio_cache_purge_prefers_raw_string_key_over_parsed_literal"

    try:
        with local_persistent_storage(cache_name) as c:
            c["12"] = "string-twelve"
            c[12] = "int-twelve"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "purge", cache_name, "12"])

        assert result.exit_code == 0
        assert "Removed key 12" in result.output

        with local_persistent_storage(cache_name) as c:
            assert "12" not in c
            assert 12 in c
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop("12", None)
            c.pop(12, None)


def test_pio_cache_purge_falls_back_to_parsed_literal_when_raw_string_missing() -> None:
    cache_name = "test_pio_cache_purge_falls_back_to_parsed_literal_when_raw_string_missing"

    try:
        with local_persistent_storage(cache_name) as c:
            c[12] = "int-twelve"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "purge", cache_name, "12"])

        assert result.exit_code == 0
        assert "Removed key 12" in result.output

        with local_persistent_storage(cache_name) as c:
            assert 12 not in c
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop(12, None)


def test_pio_cache_purge_prefers_raw_string_boolean_like_keys() -> None:
    cache_name = "test_pio_cache_purge_prefers_raw_string_boolean_like_keys"

    try:
        with local_persistent_storage(cache_name) as c:
            c["True"] = "string-true"
            c[True] = "bool-true"

        runner = CliRunner()
        result = runner.invoke(pio, ["cache", "purge", cache_name, "True"])

        assert result.exit_code == 0
        assert "Removed key True" in result.output

        with local_persistent_storage(cache_name) as c:
            assert "True" not in c
            assert True in c
    finally:
        with local_persistent_storage(cache_name) as c:
            c.pop("True", None)
            c.pop(True, None)


def test_led_intensity() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["run", "led_intensity", "--A", "1"])
    assert result.exit_code == 0
    with local_intermittent_storage("leds") as c:
        assert float(cast(float, c["A"])) == 1.0


@pytest.mark.parametrize(
    ("supplied_name", "expected_image_id"),
    [
        ("inoculation", "inoculation"),
        ("run.05", "run.05"),
        ("run.05.jpg", "run.05.jpg"),
    ],
)
def test_camera_snapshot(monkeypatch: pytest.MonkeyPatch, supplied_name: str, expected_image_id: str) -> None:
    from pioreactor.actions import camera_snapshot
    from pioreactor.camera import CameraStillMetadata

    metadata = CameraStillMetadata(
        experiment="experiment-a",
        captured_at=datetime(2026, 7, 13, 12, 0, tzinfo=UTC),
        image_id="image-a",
    )
    supplied_names: list[str | None] = []

    def capture(name: str | None, *, capture_profile: Path | None) -> CameraStillMetadata:
        supplied_names.append(name)
        return metadata

    monkeypatch.setattr(camera_snapshot, "camera_snapshot", capture)

    result = CliRunner().invoke(pio, ["run", "camera_snapshot", "--name", supplied_name])

    assert result.exit_code == 0
    assert supplied_names == [expected_image_id]
    expected_path = camera_snapshot.camera_still_image_path(metadata)
    assert result.output == f"Captured camera snapshot image-a, at {expected_path}\n"


def test_camera_snapshot_reports_capture_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.actions import camera_snapshot
    from pioreactor.camera import CameraUnavailableError

    def raise_camera_unavailable(name: str | None, *, capture_profile: Path | None) -> None:
        raise CameraUnavailableError("No camera detected.")

    monkeypatch.setattr(camera_snapshot, "camera_snapshot", raise_camera_unavailable)

    result = CliRunner().invoke(pio, ["run", "camera_snapshot"])

    assert result.exit_code == 1
    assert result.output == "Error: No camera detected.\n"


def test_plugin_is_available_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.cli.run import run as run_command

    @click.command(name="example_plugin")
    def click_example_plugin() -> None:
        click.echo("example plugin ran")

    plugin = SimpleNamespace(module=SimpleNamespace(click_example_plugin=click_example_plugin))
    monkeypatch.setattr("pioreactor.plugin_management.get_plugins", lambda: {"example": plugin})
    monkeypatch.setattr(run_command, "_plugins_loaded", False)
    monkeypatch.setattr(run_command, "commands", run_command.commands.copy())

    result = CliRunner().invoke(pio, ["run", "example_plugin"])
    assert result.exit_code == 0
    assert result.output == "example plugin ran\n"


def test_plugin_overriding_lazy_command_is_listed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.cli.run import run as run_command

    override = click.Command("temperature_automation")
    plugin = SimpleNamespace(module=SimpleNamespace(click_temperature_automation=override))
    monkeypatch.setattr("pioreactor.plugin_management.get_plugins", lambda: {"probe": plugin})
    monkeypatch.setattr(run_command, "_plugins_loaded", False)
    monkeypatch.setattr(run_command, "commands", run_command.commands.copy())
    ctx = click.Context(run_command)
    assert run_command.list_commands(ctx).count("temperature_automation") == 1
    assert run_command.get_command(ctx, "temperature_automation") is override


def test_list_plugins() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["plugins", "list"])
    assert "my-example-plugin==0.2.0" in result.output


def test_pios_plugin_install_forwards_exact_version(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[tuple[str, str, dict[str, object]]] = []

    class SuccessfulResponse:
        ok = True

        def json(self) -> dict[str, str]:
            return {"unit": "unit1"}

    def fake_post_into(address: str, endpoint: str, **kwargs: object) -> SuccessfulResponse:
        requests.append((address, endpoint, kwargs))
        return SuccessfulResponse()

    monkeypatch.setattr("pioreactor.cli.pios.am_I_leader", lambda: True)
    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_cluster_units_including_leader",
        lambda units, experiments: ["unit1"],
    )
    monkeypatch.setattr("pioreactor.cli.pios.resolve_to_address", lambda unit: "unit1.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", fake_post_into)

    result = CliRunner().invoke(
        pios,
        [
            "plugins",
            "install",
            "pioreactor-air-bubbler",
            "--version",
            "0.12.1",
            "--units",
            "unit1",
            "--yes",
        ],
    )

    assert result.exit_code == 0
    assert requests == [
        (
            "unit1.local",
            "/unit_api/plugins/install",
            {
                "body": None,
                "headers": {"X-Pioreactor-Target": "unit1"},
                "json": {
                    "args": ["pioreactor-air-bubbler"],
                    "options": {"version": "0.12.1"},
                },
                "timeout": 60,
            },
        )
    ]


def test_pio_log(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = Mock()
    create_logger = Mock(return_value=logger)
    monkeypatch.setattr("pioreactor.logging.create_logger", create_logger)

    result = CliRunner().invoke(pio, ["log", "-m", "test msg", "-n", "job1"])

    assert result.exit_code == 0
    create_logger.assert_called_once_with(
        "job1", unit=whoami.get_unit_name(), experiment=whoami.UNIVERSAL_EXPERIMENT, to_mqtt=True
    )
    logger.debug.assert_called_once_with("test msg")


def test_pio_jobs_set_requires_value() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["jobs", "set", "stirring", "target-rpm"])

    assert result.exit_code == 2
    assert "Missing argument 'VALUE'." in result.output


@pytest.mark.parametrize(
    ("arguments", "raw_units", "raw_experiments", "resolved_units"),
    [
        ([], (), (), ("unit1", "unit2")),
        (["--units", "unit2", "--units", "unit1"], ("unit2", "unit1"), (), ("unit1", "unit2")),
        (["--experiments", "demo"], (), ("demo",), ("unit1", "unit2")),
    ],
)
def test_pios_jobs_set_confirms_resolved_targets_before_publishing(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    raw_units: tuple[str, ...],
    raw_experiments: tuple[str, ...],
    resolved_units: tuple[str, ...],
) -> None:
    resolver_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def resolve_active_job_units(units: tuple[str, ...], experiments: tuple[str, ...]) -> tuple[str, ...]:
        resolver_calls.append((units, experiments))
        return resolved_units

    def create_client() -> None:
        raise AssertionError("A rejected confirmation must not publish settings.")

    monkeypatch.setattr("pioreactor.cli.pios.resolve_active_job_units", resolve_active_job_units)
    monkeypatch.setattr("pioreactor.pubsub.create_client", create_client)

    runner = CliRunner()
    result = runner.invoke(
        pios,
        ["jobs", "set", "stirring", "target-rpm", "500", *arguments],
        input="n\n",
    )

    assert result.exit_code == 1
    assert f"Confirm setting stirring's target_rpm to 500 on {resolved_units}? Y/n:" in result.output
    assert resolver_calls == [(raw_units, raw_experiments)]


def test_pios_jobs_set_publishes_to_each_resolved_target(monkeypatch: pytest.MonkeyPatch) -> None:
    published_topics: list[str] = []

    class FakePublishResult:
        def wait_for_publish(self, timeout: float) -> None:
            assert timeout == 2.0

    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
            return None

        def publish(self, topic: str, value: str, qos: object) -> FakePublishResult:
            assert value == "500"
            published_topics.append(topic)
            return FakePublishResult()

    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_active_job_units", lambda _units, _experiments: ("unit1", "unit2")
    )
    monkeypatch.setattr("pioreactor.cli.pios.get_assigned_experiment_name", lambda unit: f"experiment-{unit}")
    monkeypatch.setattr("pioreactor.pubsub.create_client", FakeClient)

    runner = CliRunner()
    result = runner.invoke(pios, ["jobs", "set", "stirring", "target-rpm", "500", "-y"])

    assert result.exit_code == 0
    assert published_topics == [
        "pioreactor/unit1/experiment-unit1/stirring/target_rpm/set",
        "pioreactor/unit2/experiment-unit2/stirring/target_rpm/set",
    ]


def test_pio_kill_cleans_up_automations_correctly() -> None:
    executable = Path(sys.executable).with_name("pio")
    with (
        JobManager() as jobs,
        subprocess.Popen(
            [executable, "run", "dosing_automation", "--automation-name", "silent"],
            env={**os.environ, "TESTING": "1", "EXPERIMENT": "test_pio_kill"},
        ) as child,
    ):
        try:
            assert wait_for(
                lambda: jobs.get_setting_from_running_job("dosing_automation", "$state", timeout=0)
                == "ready",
                timeout=15,
            )
            (job_id,) = [
                job_id
                for name, pid, job_id in jobs.list_jobs()
                if name == "dosing_automation" and pid == child.pid
            ]
            result = CliRunner().invoke(pio, ["kill", "--job-id", job_id])
            assert result.exit_code == 0, result.output
            assert "Requested stop for 1 job." in result.output
            child.wait(timeout=10)
            assert not jobs.does_pid_exist(child.pid)
        finally:
            if child.poll() is None:
                child.kill()


def test_pios_run_requests() -> None:
    with capture_requests() as bucket:
        ctx = click.Context(run, allow_extra_args=True)
        ctx.forward(run, job="stirring", yes=True)

    assert len(bucket) == 2
    assert sorted(bucket)[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/stirring"
    assert [request.headers["X-Pioreactor-Target"] for request in sorted(bucket)] == ["unit1", "unit2"]


def test_pios_run_preserves_order_and_repeated_pump_steps() -> None:
    steps = ["--media", "2", "--sleep", "5", "--waste", "2", "--media", "1.5"]
    with capture_requests() as bucket:
        result = CliRunner().invoke(pios, ["run", "pumps", "--units", "unit1", "-y", *steps])

    assert result.exit_code == 0, result.output
    assert [req.json for req in bucket] == [structs.ArgsOptionsEnvsConfigOverrides(args=steps)]


def test_parse_click_arguments_returns_request_struct() -> None:
    request = parse_click_arguments(["positional", "--target-rpm", "500", "--skip-first-run"])

    assert isinstance(request, structs.ArgsOptionsEnvsConfigOverrides)
    assert request.args == ["positional"]
    assert request.options == {"target-rpm": "500", "skip-first-run": None}
    assert request.env == {}
    assert request.config_overrides == []


def test_pios_run_requests_dedup() -> None:
    units = ("unit1", "unit1")

    with capture_requests() as bucket:
        ctx = click.Context(run, allow_extra_args=True)
        ctx.forward(run, job="stirring", yes=True, units=units)

    assert len(bucket) == 1
    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/stirring"


def test_pios_run_requests_with_experiments(active_workers_in_cluster) -> None:
    runner = CliRunner()
    with capture_requests() as bucket:
        result = runner.invoke(pios, ["run", "--experiments", "exp1", "stirring", "-y"])
    assert result.exit_code == 0

    expected_urls = [
        f"http://{unit}.local:4999/unit_api/jobs/run/job_name/stirring" for unit in active_workers_in_cluster
    ]
    assert sorted(req.url for req in bucket) == sorted(expected_urls)


def test_pios_run_requests_with_config_override() -> None:
    runner = CliRunner()
    with capture_requests() as bucket:
        result = runner.invoke(
            pios,
            [
                "run",
                "stirring",
                "--config-override",
                "stirring.config",
                "pwm_hz",
                "100",
                "-y",
            ],
        )

    assert result.exit_code == 0
    assert len(bucket) == 2
    expected_request = structs.ArgsOptionsEnvsConfigOverrides(
        config_overrides=[["stirring.config", "pwm_hz", "100"]]
    )
    assert [req.json for req in bucket] == [expected_request, expected_request]


def test_pios_run_surfaces_structured_unit_api_error(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "pioreactor.pubsub.post_into",
        lambda *_args, **_kwargs: Response(
            "http://unit1.local:4999/unit_api/jobs/run/job_name/stirring",
            409,
            {"Content-Type": "application/json"},
            (
                b'{"error":"Unable to start job.","status":409,'
                b'"cause":"A conflicting job is already running.",'
                b'"remediation":"Stop the conflicting job and retry."}'
            ),
        ),
    )

    with pytest.raises(click.Abort):
        ctx = click.Context(run, allow_extra_args=True)
        ctx.forward(run, job="stirring", yes=True, units=("unit1",))

    assert capsys.readouterr().out == (
        "Unable to execute run command on unit1 at unit1.local due to server error: "
        "HTTP 409: Unable to start job. Cause: A conflicting job is already running. "
        "Remediation: Stop the conflicting job and retry.\n"
    )


def test_pios_cp_copies_to_same_path_when_target_is_omitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copied: list[tuple[str, str, str, int]] = []
    source = tmp_path / "plugin.whl"
    source.write_text("wheel", encoding="utf-8")

    def fake_cp_file_across_cluster(unit: str, localpath: str, remotepath: str, timeout: int) -> None:
        copied.append((unit, localpath, remotepath, timeout))

    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_all_worker_units", lambda _units, _experiments: ("unit1",)
    )
    monkeypatch.setattr("pioreactor.cli.pios.cp_file_across_cluster", fake_cp_file_across_cluster)

    runner = CliRunner()
    result = runner.invoke(pios, ["cp", source.as_posix(), "--units", "unit1", "-y"])

    assert result.exit_code == 0
    assert copied == [("unit1", source.as_posix(), source.as_posix(), 15)]


def test_pios_cp_copies_to_explicit_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    copied: list[tuple[str, str, str, int]] = []
    source = tmp_path / "plugin.whl"
    target = "/tmp/plugin.whl"
    source.write_text("wheel", encoding="utf-8")

    def fake_cp_file_across_cluster(unit: str, localpath: str, remotepath: str, timeout: int) -> None:
        copied.append((unit, localpath, remotepath, timeout))

    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_all_worker_units", lambda _units, _experiments: ("unit1",)
    )
    monkeypatch.setattr("pioreactor.cli.pios.cp_file_across_cluster", fake_cp_file_across_cluster)

    runner = CliRunner()
    result = runner.invoke(pios, ["cp", source.as_posix(), target, "--units", "unit1", "-y"])

    assert result.exit_code == 0
    assert copied == [("unit1", source.as_posix(), target, 15)]


def test_pios_cp_limits_parallel_copies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pioreactor.utils.networking import MAX_PARALLEL_COPIES

    source = tmp_path / "release.zip"
    source.write_text("archive", encoding="utf-8")
    units = tuple(f"unit{i}" for i in range(9))
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    copied: list[str] = []

    def fake_cp_file_across_cluster(unit: str, localpath: str, remotepath: str, timeout: int) -> None:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
            copied.append(unit)

    monkeypatch.setattr("pioreactor.cli.pios.resolve_all_worker_units", lambda _units, _experiments: units)
    monkeypatch.setattr("pioreactor.cli.pios.cp_file_across_cluster", fake_cp_file_across_cluster)

    result = CliRunner().invoke(pios, ["cp", source.as_posix(), "-y"])

    assert result.exit_code == 0
    assert sorted(copied) == sorted(units)
    assert max_in_flight == MAX_PARALLEL_COPIES


def test_pios_update_requires_explicit_subcommand() -> None:
    runner = CliRunner()
    git_sha = "a0b1c2d3"
    with capture_requests() as bucket:
        result = runner.invoke(pios, ["update", "--sha", git_sha, "-y"])

    assert result.exit_code == 2
    assert "No such option" in result.output
    assert "--sha" in result.output
    assert bucket == []


def test_pio_update_requires_explicit_subcommand() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["update", "--sha", "a0b1c2d3"])

    assert result.exit_code == 2
    assert "No such option" in result.output
    assert "--sha" in result.output


def test_pio_update_app_runs_argv_without_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    run_calls: list[tuple[list[str], dict[str, object]]] = []

    monkeypatch.setenv("PIO_VENV", "/opt/pioreactor/venv")

    class FakeCompletedProcess:
        returncode = 0
        stdout = ""
        stderr = ""

    class FakeLogger:
        def debug(self, *_args: object, **_kwargs: object) -> None:
            return

        def notice(self, *_args: object, **_kwargs: object) -> None:
            return

        def error(self, *_args: object, **_kwargs: object) -> None:
            return

    def fake_run(command: list[str], **kwargs: object) -> FakeCompletedProcess:
        run_calls.append((command, kwargs))
        return FakeCompletedProcess()

    monkeypatch.setattr("pioreactor.cli.pio.whoami.is_testing_env", lambda: False)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.check_firstboot_successful", lambda: True)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: True)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_a_worker", lambda: True)
    monkeypatch.setattr("pioreactor.cli.pio.geteuid", lambda: 1000)
    monkeypatch.setattr("pioreactor.cli.pio.subprocess.run", fake_run)
    monkeypatch.setattr("pioreactor.logging.create_logger", lambda *_args, **_kwargs: FakeLogger())
    published: list[bytes] = []
    monkeypatch.setattr("importlib.metadata.version", lambda name: "26.12.1")
    monkeypatch.setattr("pioreactor.pubsub.publish", lambda topic, payload: published.append(payload))

    result = runner.invoke(pio, ["update", "app", "--branch", "main", "--repo", "pioreactor/pioreactor"])

    assert result.exit_code == 0
    assert b'"app":"26.12.1"' in published[-1]
    assert len(run_calls) >= 1
    assert all(call_kwargs.get("shell") is not True for _command, call_kwargs in run_calls)
    assert run_calls[0][0][:3] == ["/opt/pioreactor/venv/bin/pip", "install", "--force-reinstall"]


@pytest.mark.parametrize(
    ("database_exists", "migration", "optimization_fails", "expected_exit"),
    [
        pytest.param(True, "CREATE TABLE migrated (id INTEGER);", False, 0, id="joined-worker"),
        pytest.param(True, "", False, 0, id="empty-release-migration"),
        pytest.param(True, "CREATE TABLE migrated (id INTEGER);", True, 0, id="optional-optimization-fails"),
        pytest.param(
            True,
            "BEGIN;\nCREATE TABLE migrated (id INTEGER);\nINSERT INTO missing VALUES (1);\nCOMMIT;",
            False,
            1,
            id="broken-migration-rolls-back",
        ),
        pytest.param(False, "CREATE TABLE migrated (id INTEGER);", False, 0, id="worker-without-database"),
    ],
)
def test_pio_update_app_release_database_migration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    database_exists: bool,
    migration: str,
    optimization_fails: bool,
    expected_exit: int,
) -> None:
    database_path = tmp_path / "pioreactor.sqlite"
    if database_exists:
        database_path.touch()
    release_dir = tmp_path / "release_26.3.0"
    release_dir.mkdir()
    (release_dir / "update.sql").write_text(migration, encoding="utf-8")
    real_run = subprocess.run
    commands: list[list[str]] = []
    logger = Mock()
    publish = Mock()

    def run_update_step(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:2] == ["sudo", "sqlite3"]:
            assert str(database_path) in command
            if optimization_fails and command[-1].startswith("PRAGMA optimize"):
                return subprocess.CompletedProcess(command, 1, "", "optimization failed")
            return real_run(command[1:], capture_output=True, text=True)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("pioreactor.cli.pio.whoami.is_testing_env", lambda: False)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.check_firstboot_successful", lambda: True)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: False)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_a_worker", lambda: True)
    monkeypatch.setattr("pioreactor.cli.pio.geteuid", lambda: 1000)
    monkeypatch.setattr(subprocess, "run", run_update_step)
    monkeypatch.setattr("pioreactor.logging.create_logger", Mock(return_value=logger))
    monkeypatch.setattr("pioreactor.pubsub.publish", publish)

    with temporary_config_change(config_module.config, "storage", "database", str(database_path)):
        result = CliRunner().invoke(
            pio,
            ["update", "app", "--source", str(tmp_path / "release_26.3.0.zip"), "--defer-web-restart"],
        )

    assert result.exit_code == expected_exit, result.output
    succeeded = expected_exit == 0
    assert logger.notice.called == succeeded
    assert publish.called == succeeded
    assert any(cmd[-1].endswith("/post_update.sh") for cmd in commands) == succeeded
    assert any(cmd[-1].startswith("PRAGMA optimize") for cmd in commands) == (database_exists and succeeded)
    assert database_path.exists() == database_exists
    if database_exists:
        with sqlite3.connect(database_path) as connection:
            migrated = connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'migrated'"
            ).fetchone()
        assert (migrated is not None) == (bool(migration) and succeeded)


@pytest.mark.parametrize("is_leader", [True, False])
def test_pio_update_app_cleans_up_staged_release_archives(
    monkeypatch: pytest.MonkeyPatch, is_leader: bool
) -> None:
    from pioreactor.cli.pio import build_staged_release_archive_location
    from pioreactor.cli.pio import get_update_app_commands

    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: is_leader)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_a_worker", lambda: True)
    source = build_staged_release_archive_location("release_26.11.0.zip")

    commands, _ = get_update_app_commands(None, "pioreactor/pioreactor", source, None)
    commands_by_argv = {tuple(command): priority for command, priority, _ in commands}

    sweep = next(command for command in commands_by_argv if command[:2] == ("sudo", "find"))
    assert commands_by_argv[sweep] < 0
    assert sweep[-3:] == ("-path", source, "-delete")
    # the leader keeps its archive: its update task copies it to workers, then removes it.
    assert (("sudo", "rm", "-f", source) in commands_by_argv) is (not is_leader)


def test_pio_update_app_never_removes_a_usb_release_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.cli.pio import get_update_app_commands

    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: False)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_a_worker", lambda: True)
    source = "/run/pioreactor/usb/usb-1/release_26.11.0.zip"

    commands, _ = get_update_app_commands(None, "pioreactor/pioreactor", source, None)

    assert not any(source in command and command[1] == "rm" for command, _, _ in commands)


def test_pio_update_app_parses_version_from_archive_filename_only(monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile

    from pioreactor.cli.pio import get_update_app_commands

    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_leader", lambda: False)
    monkeypatch.setattr("pioreactor.cli.pio.whoami.am_I_a_worker", lambda: True)
    source = "/home/pioreactor/release_archives/release_26.11.0.zip"

    commands, version_installed = get_update_app_commands(None, "pioreactor/pioreactor", source, None)

    assert version_installed == "26.11.0"
    assert ["sudo", "rm", "-rf", f"{tempfile.gettempdir()}/release_26.11.0"] in [
        command for command, _, _ in commands
    ]


def test_pio_update_app_rejects_malicious_branch() -> None:
    runner = CliRunner()

    result = runner.invoke(
        pio,
        [
            "update",
            "app",
            "--branch",
            'main"; /usr/bin/touch /tmp/pwned #',
            "--repo",
            "pioreactor/pioreactor",
        ],
    )

    assert result.exit_code == 2
    assert "branch/ref" in result.output


def test_pios_update_app_requests_with_sha() -> None:
    runner = CliRunner()
    git_sha = "a0b1c2d3"
    with capture_requests() as bucket:
        result = runner.invoke(pios, ["update", "app", "--sha", git_sha, "-y"])

    assert result.exit_code == 0
    update_requests = [req for req in bucket if req.path == "/unit_api/system/update/app"]
    assert len(update_requests) >= 3
    update_urls = {req.url for req in update_requests}
    assert (
        f"http://{resolve_to_address(get_leader_hostname())}:4999/unit_api/system/update/app" in update_urls
    )
    assert "http://unit1.local:4999/unit_api/system/update/app" in update_urls
    assert "http://unit2.local:4999/unit_api/system/update/app" in update_urls
    assert all(req.json == {"options": {"sha": git_sha}} for req in update_requests)


def test_pios_rejects_combining_units_and_experiments() -> None:
    runner = CliRunner()

    result = runner.invoke(
        pios,
        ["run", "--units", "unit1", "--experiments", "exp1", "stirring", "-y"],
    )

    assert result.exit_code != 0
    assert "Use either --units or --experiments, not both" in result.output


def test_pios_rejects_unknown_explicit_units() -> None:
    runner = CliRunner()

    result = runner.invoke(
        pios,
        ["run", "--units", "unknown-unit", "stirring", "-y"],
    )

    assert result.exit_code != 0
    assert "Unknown unit(s): unknown-unit" in result.output


def test_pios_update_app_ssh_fallback_includes_repo(monkeypatch) -> None:
    from pioreactor.mureq import HTTPException

    runner = CliRunner()
    commands: list[str] = []

    def fail_post_into(*_args, **_kwargs):
        raise HTTPException("worker webserver unavailable")

    def record_ssh(_address: str, command: str) -> None:
        commands.append(command)

    monkeypatch.setattr("pioreactor.pubsub.post_into", fail_post_into)
    monkeypatch.setattr("pioreactor.cli.pios.ssh", record_ssh)

    result = runner.invoke(
        pios,
        ["update", "app", "--version", "1.2.3", "--repo", "org/repo", "-y"],
    )

    assert result.exit_code == 0
    assert len(commands) >= 1
    assert all("--repo org/repo" in command for command in commands)


@pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
def test_pios_update_app_reports_partial_failure_without_ssh_on_identity_rejection(
    monkeypatch: pytest.MonkeyPatch, json_output: bool
) -> None:
    ssh = Mock()

    def worker_response(
        address: str, endpoint: str, *, headers: dict[str, str], **kwargs: object
    ) -> Response:
        unit = headers["X-Pioreactor-Target"]
        if unit == "unit1":
            return Response(address + endpoint, 409, {}, b'{"error":"Worker hostname mismatch"}')
        return Response(address + endpoint, 202, {}, b'{"unit":"unit2","task_id":"queued"}')

    monkeypatch.setattr("pioreactor.pubsub.post_into", worker_response)
    monkeypatch.setattr("pioreactor.cli.pios.ssh", ssh)

    args = ["update", "app", "--units", "unit1", "--units", "unit2", "-y"]
    result = CliRunner().invoke(pios, args + (["--json"] if json_output else []))

    assert result.exit_code == 1
    if json_output:
        assert [json.loads(line) for line in result.stdout.splitlines()] == [
            {"unit": "unit1", "status": "error"},
            {"unit": "unit2", "task_id": "queued", "status": "success"},
        ]
    ssh.assert_not_called()


def test_pios_update_app_options_are_not_accepted_on_update_group() -> None:
    runner = CliRunner()
    result = runner.invoke(
        pios,
        ["update", "--version", "1.2.3", "--repo", "org/repo", "-y"],
    )

    assert result.exit_code == 2
    assert "No such option" in result.output
    assert "--version" in result.output


def test_pios_update_app_explicit_units_include_leader_when_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    requests: list[str] = []

    class DummyResponse:
        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, str]:
            return {"unit": "ok"}

        @property
        def ok(self):
            return True

    def fake_post_into(address: str, endpoint: str, **_kwargs):
        requests.append(f"{address}{endpoint}")
        return DummyResponse()

    monkeypatch.setattr("pioreactor.cli.pios.get_workers_in_inventory", lambda: ("worker1",))
    monkeypatch.setattr("pioreactor.cli.pios.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr("pioreactor.cli.pios.resolve_to_address", lambda unit: f"http://{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", fake_post_into)

    result = runner.invoke(
        pios,
        ["update", "app", "--units", "leader", "--units", "worker1", "-y"],
    )

    assert result.exit_code == 0
    assert requests == [
        "http://leader.local/unit_api/system/update/app",
        "http://worker1.local/unit_api/system/update/app",
    ]


def test_pios_update_app_rejects_broadcast_as_explicit_unit() -> None:
    runner = CliRunner()

    with capture_requests() as bucket:
        result = runner.invoke(
            pios,
            ["update", "app", "--units", "$broadcast", "-y"],
        )

    assert result.exit_code != 0
    assert "$broadcast is not valid with --units here" in result.output
    assert "Omit --units and --experiments to target the whole cluster" in result.output
    assert bucket == []


def test_pios_update_app_experiments_include_leader_when_assigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    requests: list[str] = []

    class DummyResponse:
        def raise_for_status(self) -> None:
            return

        def json(self) -> dict[str, str]:
            return {"unit": "ok"}

        @property
        def ok(self):
            return True

    def fake_post_into(address: str, endpoint: str, **_kwargs):
        requests.append(f"{address}{endpoint}")
        return DummyResponse()

    monkeypatch.setattr(
        "pioreactor.cli.pios.get_active_workers_in_experiment", lambda _exp: ("leader", "worker1")
    )
    monkeypatch.setattr("pioreactor.cli.pios.get_active_workers_in_inventory", lambda: ("leader", "worker1"))
    monkeypatch.setattr("pioreactor.cli.pios.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr("pioreactor.cli.pios.resolve_to_address", lambda unit: f"http://{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", fake_post_into)

    result = runner.invoke(
        pios,
        ["update", "app", "--experiments", "demo", "-y"],
    )

    assert result.exit_code == 0
    assert requests == [
        "http://leader.local/unit_api/system/update/app",
        "http://worker1.local/unit_api/system/update/app",
    ]


def test_pios_kill_requests() -> None:
    with capture_requests() as bucket:
        ctx = click.Context(kill, allow_extra_args=True)
        ctx.forward(kill, experiment="demo", yes=True)

    assert len(bucket) == 2
    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/stop"
    assert bucket[0].json == {"experiment": "demo"}
    assert bucket[1].url == "http://unit2.local:4999/unit_api/jobs/stop"
    assert bucket[1].json == {"experiment": "demo"}
    assert [request.headers["X-Pioreactor-Target"] for request in sorted(bucket)] == ["unit1", "unit2"]


def test_pios_jobs_list_requests_history_endpoint(monkeypatch) -> None:
    class DummyResponse:
        def raise_for_status(self) -> None:
            return

        def json(self) -> list[dict[str, str | int | None]]:
            return [
                {
                    "job_id": "bac34102-515f-461b-8fc5-22e336b05cf8",
                    "job_name": "stirring",
                    "experiment": "_testing_experiment",
                    "job_source": "cli",
                    "unit": "unit1",
                    "started_at": "2026-01-01T00:00:00.000Z",
                    "ended_at": "2026-01-01T00:10:00.000Z",
                }
            ]

    captured: list[tuple[str, str]] = []

    def fake_get_from(address: str, endpoint: str, **_kwargs):
        captured.append((address, endpoint))
        return DummyResponse()

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    runner = CliRunner()
    result = runner.invoke(pios, ["jobs", "list", "--units", "unit1"])
    assert result.exit_code == 0
    assert captured == [("unit1.local", "/unit_api/jobs")]
    assert "[job_id=bac34102-515f-461b-8fc5-22e336b05cf8]" in result.output
    assert "stirring" in result.output


def test_pios_jobs_list_running_requests_running_endpoint(monkeypatch) -> None:
    class DummyResponse:
        def raise_for_status(self) -> None:
            return

        def json(self) -> list[dict[str, str | int | None]]:
            return [
                {
                    "job_id": "33ffc201-515f-461b-8fc5-22e336b05cf8",
                    "job_name": "od_reading",
                    "experiment": "_testing_experiment",
                    "job_source": "cli",
                    "unit": "unit1",
                    "started_at": "2026-01-01T00:00:00.000Z",
                    "ended_at": None,
                }
            ]

    captured: list[tuple[str, str]] = []

    def fake_get_from(address: str, endpoint: str, **_kwargs):
        captured.append((address, endpoint))
        return DummyResponse()

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    runner = CliRunner()
    result = runner.invoke(pios, ["jobs", "list", "running", "--units", "unit1"])
    assert result.exit_code == 0
    assert captured == [("unit1.local", "/unit_api/jobs/running")]
    assert "[job_id=33ffc201-515f-461b-8fc5-22e336b05cf8]" in result.output
    assert "still running" in result.output


def test_pios_jobs_list_partitions_output_by_unit(monkeypatch) -> None:
    class DummyResponse:
        def __init__(self, payload: list[dict[str, str | int | None]]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return

        def json(self) -> list[dict[str, str | int | None]]:
            return self._payload

    responses = {
        "unit1.local": DummyResponse(
            [
                {
                    "job_id": "bac34102-515f-461b-8fc5-22e336b05cf8",
                    "job_name": "stirring",
                    "experiment": "_testing_experiment",
                    "job_source": "cli",
                    "unit": "unit1",
                    "started_at": "2026-01-01T00:00:00.000Z",
                    "ended_at": "2026-01-01T00:10:00.000Z",
                }
            ]
        ),
        "unit2.local": DummyResponse(
            [
                {
                    "job_id": "33ffc201-515f-461b-8fc5-22e336b05cf8",
                    "job_name": "od_reading",
                    "experiment": "_testing_experiment",
                    "job_source": "cli",
                    "unit": "unit2",
                    "started_at": "2026-01-01T00:05:00.000Z",
                    "ended_at": None,
                }
            ]
        ),
    }

    def fake_get_from(address: str, endpoint: str, **_kwargs):
        assert endpoint == "/unit_api/jobs"
        return responses[address]

    monkeypatch.setattr("pioreactor.pubsub.get_from", fake_get_from)

    runner = CliRunner()
    result = runner.invoke(pios, ["jobs", "list", "--units", "unit1", "--units", "unit2"])
    assert result.exit_code == 0

    lines = result.output.splitlines()
    assert "unit1" in lines
    assert "unit2" in lines
    assert "  [job_id=bac34102-515f-461b-8fc5-22e336b05cf8]" in result.output
    assert "  [job_id=33ffc201-515f-461b-8fc5-22e336b05cf8]" in result.output
    unit1_job_line = next(line for line in lines if "[job_id=bac34102-515f-461b-8fc5-22e336b05cf8]" in line)
    unit2_job_line = next(line for line in lines if "[job_id=33ffc201-515f-461b-8fc5-22e336b05cf8]" in line)
    assert lines.index("unit1") < lines.index(unit1_job_line)
    assert lines.index("unit2") < lines.index(unit2_job_line)


def test_pios_sync_configs_specific_refreshes_unit_snapshots(monkeypatch, tmp_path: Path) -> None:
    from pioreactor.mureq import Response
    from pioreactor.config import config

    db_path = tmp_path / "app.sqlite"
    dot_pioreactor = tmp_path / ".pioreactor"
    dot_pioreactor.mkdir()
    (dot_pioreactor / "config.ini").write_text(
        f"""
[cluster.topology]
leader_hostname=leader
leader_address=leader

[storage]
database={db_path}
""".strip(),
        encoding="utf-8",
    )
    (dot_pioreactor / "unit_config.ini").write_text("[leader]\nvalue=1\n", encoding="utf-8")

    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE config_files_histories(timestamp TEXT, filename TEXT, data TEXT)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("DOT_PIOREACTOR", str(dot_pioreactor))
    monkeypatch.setattr("pioreactor.cli.pios.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(
        "pioreactor.pubsub.get_from",
        lambda address, endpoint, **_kwargs: Response(
            f"http://{address}:4999{endpoint}",
            200,
            {},
            b"[remote]\nvalue=2\n",
        ),
    )

    with temporary_config_change(config, "storage", "database", str(db_path)):
        runner = CliRunner()
        result = runner.invoke(pios, ["sync-configs", "--specific", "--units", "unit1", "-y"])
        assert result.exit_code == 0

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT filename, data FROM config_files_histories WHERE filename = ?",
        ("unit_config.ini::unit1",),
    ).fetchall()
    conn.close()

    assert rows == [("unit_config.ini::unit1", "[remote]\nvalue=2\n")]


def test_pio_job_info_lists_job() -> None:
    runner = CliRunner()
    job_name = "test_job"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name,
            job_source="cli",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=True,
        )

    try:
        result = runner.invoke(pio, ["jobs", "info", "--job-name", job_name])
        assert result.exit_code == 0
        assert job_name in result.output
        assert str(job_id) in result.output
    finally:
        with JobManager() as jm:
            jm.set_not_running(job_id)


def test_pio_job_list_lists_job() -> None:
    runner = CliRunner()
    job_name = "test_job_list"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name,
            job_source="cli",
            pid=98765,
            leader=get_leader_hostname(),
            is_long_running_job=True,
        )
        jm.set_not_running(job_id)

    result = runner.invoke(pio, ["jobs", "list"])

    assert result.exit_code == 0
    matching_lines = [line for line in result.output.splitlines() if f"[job_id={job_id}]" in line]
    assert matching_lines, result.output
    assert "started_at=" in matching_lines[0]
    assert "ended_at=" in matching_lines[0]
    assert "still running" not in matching_lines[0]


def test_pio_job_list_running_lists_running_job() -> None:
    runner = CliRunner()
    job_name_running = "test_job_list_running_active"
    job_name_stopped = "test_job_list_running_stopped"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        running_job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name_running,
            job_source="cli",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )
        stopped_job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name_stopped,
            job_source="cli",
            pid=98767,
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )
        jm.set_not_running(stopped_job_id)

    try:
        result = runner.invoke(pio, ["jobs", "list", "running"])

        assert result.exit_code == 0
        running_lines = [line for line in result.output.splitlines() if f"[job_id={running_job_id}]" in line]
        stopped_lines = [line for line in result.output.splitlines() if f"[job_id={stopped_job_id}]" in line]

        assert running_lines, result.output
        assert not stopped_lines, result.output
        assert "started_at=" in running_lines[0]
        assert "ended_at=" in running_lines[0]
        assert "still running" in running_lines[0]
    finally:
        with JobManager() as jm:
            jm.set_not_running(running_job_id)


def test_pio_jobs_running_command_is_removed() -> None:
    runner = CliRunner()
    result = runner.invoke(pio, ["jobs", "running"])
    assert result.exit_code != 0
    assert "No such command 'running'" in result.output


def test_pio_job_info_shows_metadata_and_settings() -> None:
    runner = CliRunner()
    job_name = "test_job_info"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name,
            job_source="cli",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )
        jm.upsert_setting(job_id, "speed", "fast")

    try:
        result = runner.invoke(pio, ["jobs", "info", "--job-id", str(job_id)])
        assert result.exit_code == 0
        assert job_name in result.output
        assert "status=running" in result.output
        assert "published settings" in result.output
        assert "speed=fast" in result.output
        speed_line = next(line for line in result.output.splitlines() if "speed=fast" in line)
        match = re.search(r"created_at=([^,]+), updated_at=([^)]+)\)", speed_line)
        assert match, speed_line
        created_ts, updated_ts = match.groups()
        assert "." not in created_ts
        assert "." not in updated_ts

        # via job-name lookup
        result_by_name = runner.invoke(pio, ["jobs", "info", "--job-name", job_name])
        assert result_by_name.exit_code == 0
        assert str(job_id) in result_by_name.output
        assert "status=running" in result_by_name.output
    finally:
        with JobManager() as jm:
            jm.set_not_running(job_id)


def test_pio_job_purge_deletes_finished_job() -> None:
    runner = CliRunner()
    job_name = "test_job_remove"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name,
            job_source="cli",
            pid=445566,
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )
        jm.upsert_setting(job_id, "speed", "fast")
        jm.set_not_running(job_id)

    result = runner.invoke(pio, ["jobs", "purge", "--job-id", job_id])
    assert result.exit_code == 0
    assert "Removed job record" in result.output

    # via job-name, should fail gracefully since job removed
    result_by_name = runner.invoke(pio, ["jobs", "purge", "--job-name", job_name])
    assert "No running job found with name" in result_by_name.output

    with JobManager() as jm:
        assert jm.get_job_info(job_id) is None
        assert jm.list_job_settings(job_id) == []


def test_job_manager_get_running_job_id() -> None:
    job_name = "test_get_running_job_id"
    unit = whoami.get_unit_name()
    experiment = whoami.UNIVERSAL_EXPERIMENT

    with JobManager() as jm:
        job_id = jm.register_and_set_running(
            unit=unit,
            experiment=experiment,
            job_name=job_name,
            job_source="cli",
            pid=os.getpid(),
            leader=get_leader_hostname(),
            is_long_running_job=False,
        )

        assert jm.get_running_job_id(job_name) == job_id
        jm.set_not_running(job_id)

    with JobManager() as jm:
        assert jm.get_running_job_id(job_name) is None


def test_pios_kill_requests_with_experiments(active_workers_in_cluster) -> None:
    runner = CliRunner()
    with capture_requests() as bucket:
        result = runner.invoke(pios, ["kill", "--all-jobs", "-y"])
    assert result.exit_code == 0

    for req in bucket:
        assert req.url.endswith("/unit_api/jobs/stop/all")


def test_pios_reboot_requests() -> None:
    with capture_requests() as bucket:
        ctx = click.Context(reboot, allow_extra_args=True)
        ctx.forward(reboot, yes=True, units=("unit1",))

    assert len(bucket) == 1
    assert bucket[0].url == "http://unit1.local:4999/unit_api/system/reboot"
    assert bucket[0].headers == {"X-Pioreactor-Target": "unit1"}


@pytest.mark.parametrize(
    ("command", "endpoint"),
    [
        (shutdown, "/unit_api/system/shutdown"),
        (reboot, "/unit_api/system/reboot"),
    ],
)
@pytest.mark.parametrize(
    ("selected_units", "resolved_units", "expected_addresses"),
    [
        (("leader",), ("leader",), ("leader.local",)),
        (("leader", "worker1"), ("leader", "worker1"), ("worker1.local", "leader.local")),
    ],
)
def test_pios_system_actions_dispatch_explicit_leader_targets(
    monkeypatch: pytest.MonkeyPatch,
    command: click.Command,
    endpoint: str,
    selected_units: tuple[str, ...],
    resolved_units: tuple[str, ...],
    expected_addresses: tuple[str, ...],
) -> None:
    resolver_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    requests: list[tuple[str, str]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

    def resolve_explicit_units_including_leader(
        units: tuple[str, ...], experiments: tuple[str, ...]
    ) -> tuple[str, ...]:
        resolver_calls.append((units, experiments))
        return resolved_units

    def resolve_all_worker_units(_units: tuple[str, ...], _experiments: tuple[str, ...]) -> tuple[str, ...]:
        raise AssertionError("Explicit targets must use the leader-aware resolver.")

    def post_into(address: str, request_endpoint: str, **_kwargs: object) -> FakeResponse:
        requests.append((address, request_endpoint))
        return FakeResponse()

    monkeypatch.setattr("pioreactor.cli.pios.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_explicit_units_including_leader", resolve_explicit_units_including_leader
    )
    monkeypatch.setattr("pioreactor.cli.pios.resolve_all_worker_units", resolve_all_worker_units)
    monkeypatch.setattr("pioreactor.cli.pios.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", post_into)

    ctx = click.Context(command, allow_extra_args=True)
    ctx.forward(command, yes=True, units=selected_units, experiments=())

    assert resolver_calls == [(selected_units, ())]
    assert requests == [(address, endpoint) for address in expected_addresses]


@pytest.mark.parametrize(
    ("command", "endpoint"),
    [
        (shutdown, "/unit_api/system/shutdown"),
        (reboot, "/unit_api/system/reboot"),
    ],
)
@pytest.mark.parametrize("selected_units", [(), ("worker1",)])
def test_pios_system_actions_keep_worker_targets_worker_only(
    monkeypatch: pytest.MonkeyPatch,
    command: click.Command,
    endpoint: str,
    selected_units: tuple[str, ...],
) -> None:
    requests: list[tuple[str, str]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

    def post_into(address: str, request_endpoint: str, **_kwargs: object) -> FakeResponse:
        requests.append((address, request_endpoint))
        return FakeResponse()

    monkeypatch.setattr("pioreactor.cli.pios.get_leader_hostname", lambda: "leader")
    monkeypatch.setattr(
        "pioreactor.cli.pios.resolve_all_worker_units", lambda _units, _experiments: ("worker1",)
    )
    monkeypatch.setattr("pioreactor.cli.pios.resolve_to_address", lambda unit: f"{unit}.local")
    monkeypatch.setattr("pioreactor.pubsub.post_into", post_into)

    ctx = click.Context(command, allow_extra_args=True)
    ctx.forward(command, yes=True, units=selected_units, experiments=())

    assert requests == [("worker1.local", endpoint)]


def test_pio_blink_surfaces_structured_api_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "pioreactor.pubsub.post_into_leader",
        lambda *_args, **_kwargs: Response(
            "http://localhost:4999/api/workers/unit1/blink",
            503,
            {"Content-Type": "application/json"},
            (
                b'{"error":"Unable to blink.","status":503,'
                b'"cause":"Monitor is unavailable.","remediation":"Start the monitor and retry."}'
            ),
        ),
    )

    result = CliRunner().invoke(pio, ["blink"])

    assert result.exit_code == 1
    assert result.output == (
        "Error: Unable to blink this Pioreactor. HTTP 503: Unable to blink. "
        "Cause: Monitor is unavailable. Remediation: Start the monitor and retry.\n"
    )


def test_pios_reboot_surfaces_structured_unit_api_error(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "pioreactor.pubsub.post_into",
        lambda *_args, **_kwargs: Response(
            "http://unit1.local:4999/unit_api/system/reboot",
            409,
            {"Content-Type": "application/json"},
            (
                b'{"error":"Unable to reboot.","status":409,'
                b'"cause":"A job is still running.","remediation":"Stop the job and retry."}'
            ),
        ),
    )

    ctx = click.Context(reboot, allow_extra_args=True)
    ctx.forward(reboot, yes=True, units=("unit1",))

    assert capsys.readouterr().out == (
        "Unable to reboot unit1 at unit1.local. HTTP 409: Unable to reboot. "
        "Cause: A job is still running. Remediation: Stop the job and retry.\n"
    )
