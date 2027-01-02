# -*- coding: utf-8 -*-
"""Run after the new wheel is installed, before update.sql creates the history indexes."""
import sqlite3
from contextlib import closing
from pathlib import Path

from pioreactor.config import config
from pioreactor.utils.job_manager import JobManager


def migrate_cache(path: Path) -> None:
    if not path.is_file():
        return
    with closing(sqlite3.connect(path, timeout=15)) as db:
        key = db.execute(
            "SELECT type FROM pragma_table_info('pio_job_metadata') WHERE name='job_id'"
        ).fetchone()
        if key is None or key[0] == "TEXT":
            return

        # Preserve integer handles as text: processes started before this update
        # still use them to publish settings and mark themselves stopped.
        db.executescript(
            """
            PRAGMA foreign_keys = ON;
            BEGIN IMMEDIATE;
            CREATE TEMP TABLE jobs AS
                SELECT job_id, unit, experiment, job_name, job_source, started_at,
                       is_running, leader, pid, is_long_running_job, ended_at
                FROM pio_job_metadata ORDER BY rowid;
            CREATE TEMP TABLE settings AS
                SELECT setting, value, proposed_value, created_at, updated_at, job_id
                FROM pio_job_published_settings;
            DROP TABLE pio_job_published_settings;
            DROP TABLE pio_job_metadata;
            """
            + JobManager.CREATE_TABLES
            + """
            INSERT INTO pio_job_metadata SELECT * FROM temp.jobs ORDER BY rowid;
            INSERT INTO pio_job_published_settings SELECT * FROM temp.settings;
            COMMIT;
            """
        )


def migrate_history(path: Path) -> None:
    if not path.is_file():
        return
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("job_runs", "job_setting_changes"):
            if db.execute("SELECT 1 FROM pragma_table_info(?) WHERE name='job_run_id'", (table,)).fetchone():
                db.execute(f"ALTER TABLE {table} RENAME COLUMN job_run_id TO job_id")


if __name__ == "__main__":
    migrate_cache(Path(config.get("storage", "temporary_cache")))
    migrate_history(Path(config.get("storage", "database")))
