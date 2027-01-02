# -*- coding: utf-8 -*-
import re
import runpy
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Generator

import pytest
from pioreactor.config import config
from pioreactor.utils.job_manager import JobManager
from pioreactor.whoami import UNIVERSAL_EXPERIMENT


SCRIPT_DIRECTORY = Path(__file__).resolve().parent.parent / "update_scripts" / "upcoming"
REQUIRED_BASH_SCRIPT_PREFIX = "#!/bin/bash\n\nset -xeu\n\nexport LC_ALL=C\n\n"


def find_sql_scripts(directory: str | Path) -> Generator[Path, None, None]:
    """Recursively find all SQL script files in the specified directory."""
    for sql_file in Path(directory).rglob("*.sql"):
        if sql_file.is_file():
            yield sql_file


def find_shell_scripts(directory: str | Path) -> Generator[Path, None, None]:
    """Recursively find all shell script files in the specified directory."""
    types = {"update.sh", "pre_update.sh", "post_update.sh"}
    for script_file in Path(directory).rglob("*"):
        if script_file.is_file() and script_file.name in types:
            yield script_file


def test_missing_mosquitto_still_disables_local_bridge() -> None:
    script = SCRIPT_DIRECTORY / "enable_local_bridge.sh"
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
            systemctl() { return 5; }
            chown() { :; }
            sudo() { echo "$@"; }
            source "$1"
            """,
            "bash",
            str(script),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "unit_config.ini mqtt local_bridge false" in result.stdout


def test_job_id_upgrade_preserves_active_processes_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrate = runpy.run_path(str(SCRIPT_DIRECTORY / "migrate_job_ids.py"))["migrate_cache"]
    path = tmp_path / "cache.sqlite"
    monkeypatch.setitem(config["storage"], "temporary_cache", str(path))
    migrate(path)
    assert not path.exists()
    with closing(sqlite3.connect(path, isolation_level=None)) as old:
        old.executescript(
            """
            CREATE TABLE pio_job_metadata (
                job_id INTEGER PRIMARY KEY AUTOINCREMENT, unit, experiment, job_name, job_source,
                started_at, is_running, leader, pid, is_long_running_job, ended_at
            );
            CREATE TABLE pio_job_published_settings (
                setting, value, proposed_value, created_at, updated_at,
                job_id INTEGER REFERENCES pio_job_metadata(job_id)
            );
            INSERT INTO pio_job_metadata VALUES (42, 'u', 'e', 'demo', 'test', 't', 1, 'leader', 123, 0, NULL);
            INSERT INTO pio_job_published_settings VALUES ('speed', 5, NULL, 't', 't', 42);
        """
        )
        migrate(path)
        with JobManager() as jm:
            new = jm.register_and_set_running("u", "e", "other", "test", 124, "leader", False)
            migrate(path)
            assert set(jm.list_jobs()) == {("demo", 123, "42"), ("other", 124, new)}
            old.execute("UPDATE pio_job_published_settings SET value = 6 WHERE job_id = ?", (42,))
            old.execute("UPDATE pio_job_metadata SET is_running = 0 WHERE job_id = ?", (42,))
            assert jm.list_job_settings("42")[0][:2] == ("speed", 6)
            assert jm.list_jobs() == [("other", 124, new)]
            assert not old.execute("PRAGMA foreign_key_check").fetchall()


def test_history_install_retires_snapshot_exports_and_keeps_custom_queries(tmp_path: Path) -> None:
    datasets = tmp_path / "exportable_datasets"
    datasets.mkdir()
    old = datasets / "10_dosing_automation_settings.yaml"
    old.write_text(
        "query: SELECT *, BASE64(settings) as json_settings FROM dosing_automation_settings\n",
        encoding="utf-8",
    )
    custom = datasets / "11_led_automation_settings.yaml"
    custom.write_text("query: SELECT * FROM custom_history\n", encoding="utf-8")
    chart = tmp_path / "ui/charts/06_temperature.yaml"
    chart.parent.mkdir(parents=True)
    chart.write_text("chart_key: temperature\n", encoding="utf-8")
    normalized = chart.parent / "04_normalized_od.yaml"
    normalized.write_text("chart_key: normalized_optical_density\n", encoding="utf-8")

    for _ in range(2):
        subprocess.run(
            [
                "bash",
                "-c",
                # Skip the production owner/group on development machines.
                'install() { shift 4; command install "$@"; }; source "$0" "$1"',
                str(SCRIPT_DIRECTORY / "install-job-history.sh"),
                str(tmp_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    assert not old.exists()
    assert old.with_suffix(".yaml.disabled").is_file()
    assert custom.read_text(encoding="utf-8") == "query: SELECT * FROM custom_history\n"
    for filename in ("31_job_runs.yaml", "32_job_setting_changes.yaml"):
        assert (datasets / filename).read_bytes() == (SCRIPT_DIRECTORY / filename).read_bytes()
    assert chart.read_text(encoding="utf-8").count("temperature_automation/target_temperature") == 1
    assert normalized.read_text(encoding="utf-8").count("overlays:\n  - value: 1.0") == 1
    for path in (chart, chart.parent / "11_stirring_rates.yaml"):
        assert "    label: Target" in path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("creator", ["create_release", "create_rc", "create_hotfix_release"])
def test_release_version_check_ignores_login_banner(creator: str) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / f"{creator}.py"
    check = runpy.run_path(str(script))["render_pre_update_script"](None, "26.13.0")
    result = subprocess.run(
        ["bash"],
        input="""sudo() {
            if [[ $3 == -i ]]; then echo; echo "Wi-Fi is currently blocked by rfkill."; echo; fi
            echo 26.13.0
        }
        """
        + check,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "Version check passed: 26.13.0"


def test_pre_update_adds_columns_despite_login_banner(tmp_path: Path) -> None:
    database = tmp_path / "production.sqlite"
    expected = {
        "workers": {"software_version"},
        "dosing_events": {"pump_name", "pump_model"},
        "experiment_worker_assignments_history": {"model_name", "model_version", "software_version"},
    }
    with closing(sqlite3.connect(database)) as db:
        for table in expected:
            db.execute(f"CREATE TABLE {table} (pioreactor_unit TEXT)")

        # The SQL phase must reject a skipped pre-update even on an empty database.
        with pytest.raises(sqlite3.OperationalError, match="no such column: software_version"):
            db.executescript((SCRIPT_DIRECTORY / "update.sql").read_text())

        for _ in range(2):
            subprocess.run(
                [
                    "bash",
                    "-c",
                    """
                    dpkg() { echo armhf; }
                    dpkg-query() { echo 'install ok installed'; }
                    sudo() {
                        if [[ $* == *"pio config get storage database" ]]; then
                            if [[ $3 == -i ]]; then echo; echo "Wi-Fi is currently blocked by rfkill."; echo; fi
                            echo "$db_path"
                        fi
                    }
                    db_path=$2
                    source "$1"
                    """,
                    "bash",
                    str(SCRIPT_DIRECTORY / "pre_update.sh"),
                    str(database),
                ],
                check=True,
                capture_output=True,
            )
            for table, columns in expected.items():
                assert columns <= {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


@pytest.mark.parametrize("upgrade", [False, True])
def test_dosing_trigger_without_double_quoted_strings(upgrade: bool) -> None:
    sql = Path(__file__).resolve().parents[2] / "packaging/shared-assets/sql"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((sql / "create_tables.sql").read_text())
        db.executescript((sql / "create_triggers.sql").read_text())
        if upgrade:
            db.executescript((SCRIPT_DIRECTORY / "update.sql").read_text())
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DDL, False)
        db.execute("INSERT INTO experiments (experiment, created_at, started_at) VALUES ('test', 't', 't')")
        db.executemany(
            "INSERT INTO dosing_events (experiment, pioreactor_unit, timestamp, event, volume_change_ml) "
            "VALUES ('test', 'u', 't', ?, ?)",
            [("add_media", 1), ("remove_waste", 2), ("add_alt_media", 3)],
        )
        assert db.execute(
            "SELECT add_media_ml, remove_waste_ml, add_alt_media_ml FROM pioreactor_unit_activity_data"
        ).fetchall() == [(1, 2, 3)]


def test_pio_commands() -> None:
    error_msgs = []
    main_scripts = set(find_shell_scripts(SCRIPT_DIRECTORY))
    for script in SCRIPT_DIRECTORY.glob("*.sh"):
        for line_number, line in enumerate(script.read_text().splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            # A login shell can prepend a banner to the value captured by command substitution.
            if "pio config get " in line or "pio version" in line:
                if "sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio " not in line:
                    error_msgs.append(f"{script}:{line_number}: capture CLI output without a login shell")
            elif script in main_scripts and re.search(r"\b(pio|pios|python) ", line):
                if "sudo -u pioreactor -i" not in line:
                    error_msgs.append(f"{script}:{line_number}: run the command as the pioreactor login user")

    assert not error_msgs, "\n".join(error_msgs)


def test_pios_commands_do_not_fail_for_offline_workers() -> None:
    error_msgs = []
    pios_command_pattern = re.compile(r"\bpios(?:\s|$)")

    for script in SCRIPT_DIRECTORY.rglob("*.sh"):
        for line_number, line in enumerate(script.read_text().splitlines(), start=1):
            if line.lstrip().startswith("#"):  # comment
                continue

            if pios_command_pattern.search(line) and not line.rstrip().endswith("|| :"):
                error_msgs.append(
                    f"Error in {script} at line {line_number}: 'pios' commands must end with '|| :' "
                    "so offline workers do not abort the update."
                )

    assert not error_msgs, "\n".join(error_msgs)


def test_sql_scripts_start_with_our_PRAGMA() -> None:
    scripts = find_sql_scripts(SCRIPT_DIRECTORY)
    error_msgs = []

    for script in scripts:
        with open(script, "r") as file:
            first_line = file.readline().strip()
            if not first_line.startswith("PRAGMA"):
                error_msgs.append(f"Error in {script}: SQL scripts must start with a PRAGMA statement.")

    assert not error_msgs, "\n".join(error_msgs)


def test_no_restarting_huey_service() -> None:
    # this can mess with updating if we interrupt huey.
    scripts = find_shell_scripts(SCRIPT_DIRECTORY)
    error_msgs = []

    for script in scripts:
        with open(script, "r") as file:
            for line_number, line in enumerate(file, start=1):
                if line.lstrip().startswith("#"):  # comment
                    continue

                # Checking for 'systemctl restart huey'
                if "systemctl restart huey" in line or "systemctl restart pioreactor-web" in line:
                    error_msgs.append(
                        f"Error in {script} at line {line_number}: 'systemctl restart huey' should not be used since it will halt updates."
                    )

    assert not error_msgs, "\n".join(error_msgs)


def test_crudini_uses_venv_binary() -> None:
    scripts = find_shell_scripts(SCRIPT_DIRECTORY)
    error_msgs = []
    crudini_pattern = re.compile(r"(^|[^-\w])(?:.*/)?crudini(\s|$)")

    for script in scripts:
        with open(script, "r") as file:
            for line_number, line in enumerate(file, start=1):
                if line.lstrip().startswith("#"):  # comment
                    continue

                if crudini_pattern.search(line) and "/opt/pioreactor/venv/bin/crudini" not in line:
                    error_msgs.append(
                        f"Error in {script} at line {line_number}: 'crudini' must be invoked via '/opt/pioreactor/venv/bin/crudini'."
                    )

    assert not error_msgs, "\n".join(error_msgs)


def test_update_bash_scripts_start_with_required_prefix() -> None:
    scripts = find_shell_scripts(SCRIPT_DIRECTORY)
    error_msgs = []

    for script in scripts:
        contents = script.read_text()
        if not contents.startswith(REQUIRED_BASH_SCRIPT_PREFIX):
            error_msgs.append(
                f"Error in {script}: update bash scripts must start with:\n{REQUIRED_BASH_SCRIPT_PREFIX!r}"
            )

    assert not error_msgs, "\n".join(error_msgs)


def test_upcoming_sql_preserves_experiment_references() -> None:
    schema = Path(__file__).resolve().parents[2] / "packaging/shared-assets/sql/create_tables.sql"
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.executescript(schema.read_text())
        timestamp = "2026-01-01T00:00:00.000Z"
        db.execute(
            "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('normal', ?1, ?1)",
            (timestamp,),
        )
        db.execute("PRAGMA foreign_keys = OFF")  # Ingestion permits the virtual experiment without a parent.
        db.executemany(
            "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source) VALUES (?, 'u', ?, 'm', 's')",
            [("normal", timestamp), (UNIVERSAL_EXPERIMENT, timestamp)],
        )
        db.execute("PRAGMA foreign_keys = ON")

        # SQLite identifies actual schema operations, including those spelled differently or spread over lines.
        def require_transaction(
            action: int, _name: str | None, _detail: str | None, _db: str | None, _source: str | None
        ) -> int:
            if (
                action in (sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_ALTER_TABLE)
                and not db.in_transaction
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(require_transaction)
        for script in sorted(find_sql_scripts(SCRIPT_DIRECTORY)):
            db.executescript(script.read_text())
            assert not db.in_transaction, script
            assert db.execute("PRAGMA foreign_keys").fetchone() == (1,), script

        rows = db.execute(
            "SELECT experiment FROM logs WHERE pioreactor_unit = 'u' AND timestamp = ?", (timestamp,)
        )
        assert sorted(row[0] for row in rows) == sorted(["normal", UNIVERSAL_EXPERIMENT])

        # An orphan is legitimate only when the actual reference holds the virtual experiment.
        for table, rowid, parent, key_id in db.execute("PRAGMA foreign_key_check"):
            assert parent == "experiments", (table, rowid, parent)
            (column,) = db.execute(
                'SELECT "from" FROM pragma_foreign_key_list(?) WHERE id = ?', (table, key_id)
            ).fetchone()
            quoted_table = table.replace('"', '""')
            cursor = db.cursor()
            cursor.row_factory = sqlite3.Row
            orphan = cursor.execute(f'SELECT * FROM "{quoted_table}" WHERE rowid = ?', (rowid,)).fetchone()
            assert orphan[column] == UNIVERSAL_EXPERIMENT, (table, rowid, column, orphan[column])


def test_experiment_start_migration_rolls_back_a_failed_commit(tmp_path: Path) -> None:
    migration = SCRIPT_DIRECTORY.parent / "26.12.0/migrate_experiment_started_at.py"
    migrate = runpy.run_path(str(migration))["migrate"]
    path = tmp_path / "pioreactor.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """CREATE TABLE experiments (experiment TEXT UNIQUE, created_at TEXT, description TEXT);
            CREATE VIEW latest_experiment AS SELECT * FROM experiments ORDER BY rowid DESC LIMIT 1;
            INSERT INTO experiments VALUES ('existing', '2026-01-01T00:00:00Z', 'keep this');
            PRAGMA foreign_keys = ON;"""
        )
        original = list(db.iterdump())
        db.set_authorizer(
            lambda action, name, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT"
                else sqlite3.SQLITE_OK
            )
        )
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            migrate(db)
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)

    with closing(sqlite3.connect(path)) as reopened:
        assert list(reopened.iterdump()) == original
        migrate(reopened)
        assert reopened.execute("SELECT experiment, started_at FROM latest_experiment").fetchone() == (
            "existing",
            "2026-01-01T00:00:00.000Z",
        )


def test_worker_ssh_migration_checks_each_remote_worker_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    from pioreactor.exc import SSHError

    secure = Mock(side_effect=[SSHError("offline"), None])
    monkeypatch.setattr("pioreactor.worker_ssh.secure_worker_ssh", secure)
    monkeypatch.setattr("pioreactor.whoami.get_unit_name", lambda: "leader")
    monkeypatch.setattr(
        "pioreactor.cluster_management.get_workers_in_inventory", lambda: ("leader", "first", "second")
    )
    (migration,) = SCRIPT_DIRECTORY.parent.glob("*/migrate_worker_ssh.py")
    runpy.run_path(str(migration))
    assert [call.args[0] for call in secure.call_args_list] == ["first", "second"]
    assert "first: offline" in capsys.readouterr().out
