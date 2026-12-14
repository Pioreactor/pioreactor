# -*- coding: utf-8 -*-
import re
import runpy
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Generator

import pytest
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


def test_pio_commands() -> None:
    scripts = find_shell_scripts(SCRIPT_DIRECTORY)
    error_msgs = []

    for script in scripts:
        with open(script, "r") as file:
            for line_number, line in enumerate(file, start=1):
                if line.lstrip().startswith("#"):  # comment
                    continue

                commands_that_need_pioreactor_user_and_env = ["pio", "pios", "python"]

                for command in commands_that_need_pioreactor_user_and_env:
                    # Checking for 'pio', `pios` and `python` not preceded by 'sudo -u pioreactor -i'
                    if (f"{command} " in line or line.strip().startswith(f"{command} ")) and (
                        "sudo -u pioreactor -i" not in line
                    ):
                        error_msgs.append(
                            f"Error in {script} at line {line_number}: '{command}' command must be prefixed with 'sudo -u pioreactor -i'."
                        )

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


def test_od_signal_migration_preserves_existing_tables(tmp_path: Path) -> None:
    import os
    import sqlite3
    import subprocess

    database = tmp_path / "test.sqlite"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
        CREATE TABLE od_readings(experiment TEXT, pioreactor_unit TEXT, timestamp TEXT,
                                 od_reading REAL, angle INTEGER NOT NULL, channel INTEGER);
        CREATE INDEX od_readings_ix ON od_readings(experiment, pioreactor_unit, channel, timestamp);
        CREATE TABLE activity(value REAL);
        CREATE TRIGGER track AFTER INSERT ON od_readings BEGIN
            INSERT INTO activity VALUES (new.od_reading);
        END;
        INSERT INTO od_readings(rowid,experiment,pioreactor_unit,timestamp,od_reading,angle,channel) VALUES (42,'e','u','t',0.25,90,1);
        CREATE TABLE raw_od_readings (od_reading REAL);
        """
        )
        connection.execute("INSERT INTO raw_od_readings VALUES (0.25)")

    # Exercise the shipped shell script against SQLite without root or a real cluster.
    commands = {
        "sudo": '#!/bin/bash\nshift 3\nexec "$@"\n',
        "pio": '#!/bin/bash\nif [ "$3" = "storage" ]; then echo "$TEST_DATABASE"; else hostname; fi\n',
        "chown": "#!/bin/bash\nexit 0\n",
        "systemctl": "#!/bin/bash\nexit 0\n",
        "install": (
            '#!/bin/bash\nargs=()\nwhile [ "$#" -gt 0 ]; do\n'
            'case "$1" in -o|-g) shift 2;; *) args+=("$1"); shift;; esac\ndone\n'
            '/usr/bin/install "${args[@]}"\n'
        ),
        "bash": (
            '#!/bin/bash\ncase "$1" in '
            "*/10_install_od_defaults.sh|*/install-local-mqtt-bridge.sh) "
            'exit 0;; esac\nexec /bin/bash "$@"\n'
        ),
    }
    for name, contents in commands.items():
        command = tmp_path / name
        command.write_text(contents)
        command.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TEST_DATABASE": str(database)}
    update_script = tmp_path / "update.sh"
    update_script.write_text((SCRIPT_DIRECTORY / "update.sh").read_text())
    for _ in range(2):
        subprocess.run(["bash", str(update_script)], env=env, check=True, capture_output=True)
        with sqlite3.connect(database) as connection:
            assert connection.execute("SELECT od_reading, angle FROM raw_od_readings").fetchall() == [
                (0.25, None)
            ]
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT rowid FROM od_readings").fetchall() == [(42,)]
        assert connection.execute("PRAGMA table_info(od_readings)").fetchall()[4][3] == 1
        connection.execute("INSERT INTO raw_od_readings VALUES (0.5, 0, 'a')")
        connection.execute(
            "INSERT INTO od_readings (experiment,pioreactor_unit,timestamp,od_reading,channel,signal,angle) VALUES ('e','u','t',0.5,2,'b',-1)"
        )
        assert connection.execute(
            "SELECT angle,signal FROM od_readings INDEXED BY od_readings_ix ORDER BY channel"
        ).fetchall() == [(90, None), (-1, "b")]
        assert connection.execute("SELECT value FROM activity").fetchall() == [(0.25,), (0.5,)]
    subprocess.run(["bash", str(update_script)], env=env, check=True, capture_output=True)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT angle FROM raw_od_readings WHERE od_reading=0.5").fetchone() == (0,)


def test_od_defaults_preserve_existing_selection(tmp_path: Path) -> None:
    import os
    import subprocess
    from pioreactor.models import CORE_MODELS

    model_root = tmp_path / "models"
    probe = model_root / "pioreactor_40ml/1.5/od.yaml"
    probe.parent.mkdir(parents=True)
    probe.write_text("driver: turbidvision\noptions:\n  bus: 1\n  address: 0x69\n")
    install = tmp_path / "install"
    # Exercise real installation, omitting only ownership changes on the development host.
    install.write_text(
        '#!/bin/bash\nargs=()\nwhile [ "$#" -gt 0 ]; do\n'
        'case "$1" in -o|-g) shift 2;; *) args+=("$1"); shift;; esac\ndone\n'
        '/usr/bin/install "${args[@]}"\n'
    )
    install.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    seed_root = Path(__file__).resolve().parents[2] / "packaging/shared-assets/pioreactor/hardware/models"
    for _ in range(2):
        subprocess.run(
            ["bash", str(SCRIPT_DIRECTORY / "10_install_od_defaults.sh"), str(model_root)],
            env=env,
            check=True,
            capture_output=True,
        )
        for model in CORE_MODELS:
            relative = Path(model.model_name) / model.model_version / "od.yaml"
            assert (seed_root / relative).read_text() == "driver: photodiodes\n"
            installed = model_root / relative
            assert installed.read_text() == (
                "driver: turbidvision\noptions:\n  bus: 1\n  address: 0x69\n"
                if installed == probe
                else "driver: photodiodes\n"
            )
