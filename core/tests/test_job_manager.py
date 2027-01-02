# -*- coding: utf-8 -*-
import time
from datetime import datetime
from os import getpid
from pathlib import Path
from re import fullmatch
from signal import Signals
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from msgspec.json import encode as dumps
from pioreactor.cli.pio import kill
from pioreactor.config import config
from pioreactor.utils.job_manager import ClusterJobManager
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.job_manager import JobMetadataKey
from tests.conftest import capture_requests


@pytest.fixture
def job_manager():
    with JobManager() as jm:
        yield jm


@pytest.fixture
def job_id(job_manager: JobManager) -> str:
    # Register a job to get a job_id to use in upsert tests
    return job_manager.register_and_set_running(
        unit="unit_test",
        experiment="experiment_test",
        job_name="test_job",
        job_source="source_test",
        pid=getpid(),
        leader="leader_test",
        is_long_running_job=False,
    )


def test_create_table(job_manager: JobManager) -> None:
    assert (
        job_manager.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='pio_job_metadata'"
        ).fetchone()
        is not None
    )


def test_job_ids_survive_reopening_and_distinguish_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(config["storage"], "temporary_cache", str(tmp_path / "jobs.sqlite"))
    with JobManager() as jm:
        first = jm.register_and_set_running("unit", "exp", "demo", "test", getpid(), "leader", False)
        assert fullmatch("[0-9a-f]{12}", first)
        jm.set_not_running(first)

    with JobManager() as jm:
        second = jm.register_and_set_running("unit", "exp", "demo", "test", getpid(), "leader", False)
        previous = jm.get_job_info(first)
        assert previous is not None and previous[0] == first
        assert second != first


def test_register_and_set_running(job_manager: JobManager) -> None:
    job_key = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "test_name", "test_source", 12345, "test_leader", False
    )
    assert isinstance(job_key, JobMetadataKey)
    job = job_manager.conn.execute(
        "SELECT unit, experiment, job_name, job_source, pid, leader, is_running, is_long_running_job FROM pio_job_metadata WHERE job_id=?",
        (job_key,),
    ).fetchone()
    assert job is not None
    assert job[0] == "test_unit"
    assert job[1] == "test_experiment"
    assert job[2] == "test_name"
    assert job[3] == "test_source"
    assert job[4] == 12345
    assert job[5] == "test_leader"
    assert job[6] == 1
    assert job[7] == 0
    job_manager.set_not_running(job_key)


def test_set_not_running(job_manager: JobManager) -> None:
    job_key = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "test_name", "test_source", 12345, "test_leader", False
    )
    job_manager.set_not_running(job_key)
    job = job_manager.conn.execute(
        "SELECT is_running FROM pio_job_metadata WHERE job_id=?", (job_key,)
    ).fetchone()
    assert job is not None
    assert job[0] == 0


def test_can_kill_long_running_job_if_request(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    send_signal = Mock()
    monkeypatch.setattr("pioreactor.utils.job_manager.kill", send_signal)
    monkeypatch.setattr("pioreactor.utils.job_manager.is_process_alive", lambda pid: pid == 12345)
    job_manager.register_and_set_running(
        "test_unit", "test_experiment", "monitor", "test_source", 12345, "test_leader", True
    )
    result = CliRunner().invoke(kill, ["--job-name", "monitor"])

    assert result.exit_code == 0
    assert result.output.strip() == "Requested stop for 1 job."
    send_signal.assert_called_once_with(12345, Signals.SIGINT)
    assert job_manager.is_job_running("monitor")


def test_list_jobs_includes_long_running_jobs(job_manager: JobManager) -> None:
    regular_job_id = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "stirring", "test_source", getpid(), "test_leader", False
    )
    long_running_job_id = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "monitor", "test_source", getpid(), "test_leader", True
    )

    listed_job_ids = {job_id for _, _, job_id in job_manager.list_jobs()}

    assert listed_job_ids == {regular_job_id, long_running_job_id}


def test_stop_led_for_deleted_experiment_uses_job_experiment(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock(return_value=CompletedProcess(args=[], returncode=0))
    monkeypatch.setattr("pioreactor.utils.job_manager.run", run)
    job_manager.register_and_set_running("unit", "exp1", "led_intensity", "test", 12345, "leader", False)
    assert job_manager.kill_jobs(experiment="exp1") == 1
    assert run.call_args.kwargs["env"]["EXPERIMENT"] == "exp1"


def test_kill_all_jobs_excludes_long_running_jobs(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    send_signal = Mock()
    monkeypatch.setattr("pioreactor.utils.job_manager.kill", send_signal)
    job_manager.register_and_set_running(
        "test_unit", "test_experiment", "stirring", "test_source", 12345, "test_leader", False
    )
    job_manager.register_and_set_running(
        "test_unit", "test_experiment", "monitor", "test_source", 12346, "test_leader", True
    )

    assert job_manager.kill_jobs(all_jobs=True) == 1
    send_signal.assert_called_once_with(12345, Signals.SIGINT)


@pytest.mark.parametrize("include_running_job", [False, True])
def test_pio_kill_reports_rejected_signals_and_continues(
    monkeypatch: pytest.MonkeyPatch, job_manager: JobManager, include_running_job: bool
) -> None:
    signaled: list[int] = []

    def send_signal(pid: int, signum: int) -> None:
        assert signum == Signals.SIGINT
        if pid == 12345:
            raise ProcessLookupError("process has exited")
        if pid == 12346:
            raise PermissionError("permission denied")
        signaled.append(pid)

    monkeypatch.setattr("pioreactor.utils.job_manager.kill", send_signal)
    monkeypatch.setattr("pioreactor.utils.job_manager.is_process_alive", lambda pid: pid != 12345)
    for name, pid in [("missing", 12345), ("denied", 12346)]:
        job_manager.register_and_set_running("unit", "experiment", name, "test", pid, "leader", False)
    if include_running_job:
        job_manager.register_and_set_running("unit", "experiment", "running", "test", 12347, "leader", False)

    result = CliRunner().invoke(kill, ["--experiment", "experiment"])

    assert result.exit_code == 1
    assert "permission denied" in result.output
    assert not job_manager.is_job_running("missing")
    assert job_manager.is_job_running("denied")
    assert signaled == ([12347] if include_running_job else [])
    assert (
        "Requested stop for 1 job." if include_running_job else "Requested stop for 0 jobs."
    ) in result.output


def test_already_exited_job_does_not_prevent_stopping_activities(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    send_signal = Mock(side_effect=ProcessLookupError)
    monkeypatch.setattr("pioreactor.utils.job_manager.kill", send_signal)
    job_manager.register_and_set_running("unit", "experiment", "gone", "test", 12345, "leader", False)

    assert job_manager.kill_jobs(all_jobs=True) == 0
    assert not job_manager.is_job_running("gone")
    assert job_manager.kill_jobs(all_jobs=True) == 0
    send_signal.assert_called_once()


@pytest.mark.parametrize("pid", [0, -1])
def test_process_group_ids_cannot_be_registered_or_signaled(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch, pid: int
) -> None:
    with pytest.raises(ValueError, match="positive process ID"):
        job_manager.register_and_set_running("unit", "experiment", "invalid", "test", pid, "leader", False)

    job_id = job_manager.register_and_set_running(
        "unit", "experiment", "legacy", "test", 12345, "leader", False
    )
    job_manager.conn.execute("UPDATE pio_job_metadata SET pid = ? WHERE job_id = ?", (pid, job_id))
    send_signal = Mock()
    monkeypatch.setattr("pioreactor.utils.job_manager.kill", send_signal)
    with pytest.raises(OSError, match="positive process ID"):
        job_manager.kill_jobs(all_jobs=True)
    send_signal.assert_not_called()


def test_dead_service_can_restart_and_preserves_history(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check_process(pid: int, signal: int) -> None:
        assert signal == 0
        if pid == 12345:
            raise ProcessLookupError
        if pid == 12346:
            raise PermissionError

    monkeypatch.setattr("os.kill", check_process)
    job = "mqtt_to_db_streaming"
    original = job_manager.register_and_set_running("unit", "$experiment", job, "test", 12345, "leader", True)
    job_manager.upsert_setting(original, "$state", "ready")
    assert job_manager.get_running_job_id(job) is None
    history = job_manager.get_job_info(original)
    assert history is not None and history[6] is not None and not history[7]
    current = job_manager.register_and_set_running("unit", "$experiment", job, "test", 12346, "leader", True)
    assert job_manager.get_running_job_id(job) == current


def test_running_job_lookup_skips_dead_owner_but_preserves_persistent_leds(
    job_manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check_process(pid: int, signal: int) -> None:
        assert signal == 0
        if pid != getpid():
            raise ProcessLookupError

    monkeypatch.setattr("os.kill", check_process)
    live = job_manager.register_and_set_running("unit", "exp", "example", "test", getpid(), "leader", False)
    exited = getpid() + 1
    stale = job_manager.register_and_set_running("unit", "exp", "example", "test", exited, "leader", False)
    # The dead job is the newest, so the lookup must skip past it.
    assert [row[0] for row in job_manager.list_job_history()] == [stale, live]
    led = job_manager.register_and_set_running(
        "unit", "exp", "led_intensity", "test", exited, "leader", False
    )
    assert job_manager.get_running_job_id("example") == live
    assert job_manager.get_running_job_id("led_intensity") == led


def test_is_job_running(job_manager: JobManager) -> None:
    job_key = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "test_name", "test_source", getpid(), "test_leader", False
    )
    assert job_manager.is_job_running("test_name") is True
    job_manager.set_not_running(job_key)
    assert job_manager.is_job_running("test_name") is False


def test_does_pid_exist(job_manager: JobManager) -> None:
    job_key = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "test_name", "test_source", 777, "test_leader", False
    )
    assert job_manager.does_pid_exist(777) is True
    job_manager.set_not_running(job_key)
    assert job_manager.does_pid_exist(777) is False


def test_ClusterJobManager_sends_requests() -> None:
    workers = ("pio01", "pio02", "pio03")
    with capture_requests() as bucket:
        with ClusterJobManager() as cm:
            cm.kill_jobs(workers, job_name="stirring")

    assert len(bucket) == len(workers)
    assert bucket[0].body is None
    assert bucket[0].method == "POST"

    for request, worker in zip(sorted(bucket, key=lambda item: item.url), sorted(workers)):
        assert request.url == f"http://{worker}.local:4999/unit_api/jobs/stop"
        assert request.json == {"job_name": "stirring"}


def test_empty_ClusterJobManager() -> None:
    workers = tuple()  # type: ignore
    with capture_requests() as bucket:
        with ClusterJobManager() as cm:
            cm.kill_jobs(workers, job_name="stirring")

    assert len(bucket) == len(workers)


def test_upsert_setting_insert(job_manager, job_id) -> None:
    # Test inserting a new setting-value pair for a job
    setting = "setting1"
    value1 = "value1"

    # Call the upsert_setting function
    job_manager.upsert_setting(job_id, setting, value1)

    # Verify the setting was inserted correctly
    job_manager.cursor.execute(
        "SELECT value, created_at, updated_at FROM pio_job_published_settings WHERE job_id=? AND setting=?",
        (job_id, setting),
    )
    result = job_manager.cursor.fetchone()
    assert result is not None
    stored_value, created_at, updated_at = result
    assert stored_value == value1
    assert created_at is not None
    assert updated_at is not None

    created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    assert created_dt <= updated_dt

    # Call the upsert_setting function
    value2 = "value2"
    job_manager.upsert_setting(job_id, setting, value2)
    # Verify the setting was updated
    job_manager.cursor.execute(
        "SELECT value, created_at, updated_at FROM pio_job_published_settings WHERE job_id=? AND setting=?",
        (job_id, setting),
    )
    result = job_manager.cursor.fetchone()
    assert result is not None
    stored_value, created_at_after, updated_at_after = result
    assert stored_value == value2
    assert created_at_after == created_at
    updated_dt_after = datetime.fromisoformat(updated_at_after.replace("Z", "+00:00"))
    assert updated_dt <= updated_dt_after


def test_upsert_setting_insert_complex_types(job_manager, job_id) -> None:
    setting = "settingDict"
    value = {"A": 1, "B": {"C": 2}}

    # Call the upsert_setting function
    job_manager.upsert_setting(job_id, setting, value)

    # Verify the setting was inserted correctly
    job_manager.cursor.execute(
        "SELECT value FROM pio_job_published_settings WHERE job_id=? AND setting=?", (job_id, setting)
    )
    result = job_manager.cursor.fetchone()
    assert result is not None
    assert result[0] == dumps(value).decode() == r'{"A":1,"B":{"C":2}}'


def test_upsert_setting_update(job_manager, job_id) -> None:
    # First insert a setting-value pair
    setting = "setting1"
    initial_value = "initial_value"
    job_manager.upsert_setting(job_id, setting, initial_value)
    job_manager.cursor.execute(
        "SELECT value, created_at, updated_at FROM pio_job_published_settings WHERE job_id=? AND setting=?",
        (job_id, setting),
    )
    before_update = job_manager.cursor.fetchone()
    assert before_update is not None
    _, created_at_before, updated_at_before = before_update
    created_dt_before = datetime.fromisoformat(created_at_before.replace("Z", "+00:00"))
    updated_dt_before = datetime.fromisoformat(updated_at_before.replace("Z", "+00:00"))
    assert created_dt_before <= updated_dt_before

    # Now update the setting with a new value
    updated_value = "updated_value"
    time.sleep(0.01)
    job_manager.upsert_setting(job_id, setting, updated_value)

    # Verify the setting was updated
    job_manager.cursor.execute(
        "SELECT value, created_at, updated_at FROM pio_job_published_settings WHERE job_id=? AND setting=?",
        (job_id, setting),
    )
    result = job_manager.cursor.fetchone()
    assert result is not None
    stored_value, created_at_after, updated_at_after = result
    assert stored_value == updated_value
    assert created_at_after == created_at_before
    updated_dt_after = datetime.fromisoformat(updated_at_after.replace("Z", "+00:00"))
    assert updated_dt_before < updated_dt_after


def test_retrieve_setting(job_manager, job_id) -> None:
    job_key = job_manager.register_and_set_running(
        "test_unit", "test_experiment", "test_name", "test_source", getpid(), "test_leader", False
    )

    setting = "my_setting_str"
    initial_value_str = "initial_value"
    job_manager.upsert_setting(job_key, setting, initial_value_str)
    assert job_manager.get_setting_from_running_job("test_name", "my_setting_str") == initial_value_str

    setting = "my_setting_int"
    initial_value_int = 1
    job_manager.upsert_setting(job_key, setting, initial_value_int)
    assert job_manager.get_setting_from_running_job("test_name", "my_setting_int") == initial_value_int

    # turn off
    job_manager.set_not_running(job_key)
    with pytest.raises(NameError):
        job_manager.get_setting_from_running_job("test_name", "my_setting_int")


def test_retrieve_setting_with_zero_timeout(
    job_manager: JobManager, job_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_sleep(seconds: float) -> None:
        pytest.fail("A zero timeout must not poll for missing settings.")

    monkeypatch.setattr("pioreactor.utils.job_manager.sleep", unexpected_sleep)
    job_manager.upsert_setting(job_id, "interval", 5)
    assert job_manager.get_setting_from_running_job("test_job", "interval", timeout=0) == 5
    with pytest.raises(NameError, match="missing"):
        job_manager.get_setting_from_running_job("test_job", "missing", timeout=0)


def test_count_running_jobs_excludes_stopped_jobs_and_optionally_services(job_manager: JobManager) -> None:
    ordinary = job_manager.register_and_set_running(
        "unit", "exp", "stirring", "test", getpid(), "leader", False
    )
    job_manager.register_and_set_running("unit", "exp", "monitor", "test", getpid(), "leader", True)
    assert job_manager.count_running_jobs(include_long_running_jobs=True) == 2
    assert job_manager.count_running_jobs(include_long_running_jobs=False) == 1
    job_manager.set_not_running(ordinary)
    assert job_manager.count_running_jobs(include_long_running_jobs=True) == 1
    assert job_manager.count_running_jobs(include_long_running_jobs=False) == 0


def test_active_history_uses_partial_index_and_excludes_retired_jobs(
    job_manager: JobManager, job_id: str
) -> None:
    statements: list[str] = []
    job_manager.conn.set_trace_callback(statements.append)
    try:
        active = job_manager.list_job_history(running_only=True)
    finally:
        job_manager.conn.set_trace_callback(None)
    assert job_id in {row[0] for row in active}
    plan = job_manager.conn.execute("EXPLAIN QUERY PLAN " + statements[-1]).fetchall()
    assert any("idx_pio_job_metadata_active_history" in row[3] for row in plan)
    job_manager.set_not_running(job_id)
    assert job_id not in {row[0] for row in job_manager.list_job_history(running_only=True)}
    assert job_id in {row[0] for row in job_manager.list_job_history()}
