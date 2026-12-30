# -*- coding: utf-8 -*-
"""Replicate one worker's participation, never the other workers or their readings."""
import sqlite3
from contextlib import closing
from pathlib import Path

from msgspec import Struct
from msgspec.structs import asdict
from pioreactor.config import config
from pioreactor.exc import NotAssignedAnExperimentError


class Assignment(Struct):
    experiment: str
    created_at: str
    started_at: str
    description: str | None
    assigned_at: str
    unassigned_at: str | None
    model_name: str | None
    model_version: str | None
    software_version: str | None


class WorkerHistory(Struct):
    leader: str
    pioreactor_unit: str
    assignments: list[Assignment]


def database_uri() -> str:
    return Path(config["storage"]["database"]).absolute().as_uri()


def local_experiment(unit: str) -> str:
    with closing(sqlite3.connect(f"{database_uri()}?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT experiment FROM experiment_worker_assignments WHERE pioreactor_unit = ?", (unit,)
        ).fetchone()
    if row is None:
        raise NotAssignedAnExperimentError(f"Worker `{unit}` is not assigned to any experiment.")
    return str(row[0])


def apply_history(history: WorkerHistory) -> set[str]:
    """Apply one authoritative snapshot in a single transaction. Return conflicting names."""
    current = [a for a in history.assignments if a.unassigned_at is None]
    if len(current) > 1:
        raise ValueError("A worker cannot have multiple current assignments.")

    with closing(sqlite3.connect(f"{database_uri()}?mode=rw", uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        conflicts = save_experiments(db, history.assignments)
        # Readings are stored by experiment name, so a name clash keeps the assignment too. Every unit
        # starts with its own "Demo experiment", for example.
        active = current[0] if current else None
        # Changing the current row fires the history triggers. Apply the leader's
        # exact timestamps and versions afterwards, in the same transaction.
        update_current_assignment(db, history.pioreactor_unit, active)
        save_assignment_history(db, history)
    return conflicts


def save_experiments(db: sqlite3.Connection, assignments: list[Assignment]) -> set[str]:
    conflicts: set[str] = set()
    known = dict(db.execute("SELECT experiment, created_at FROM experiments"))
    for a in assignments:
        if a.experiment not in known:
            db.execute(
                "INSERT INTO experiments (experiment, created_at, started_at, description) VALUES (?, ?, ?, ?)",
                (a.experiment, a.created_at, a.started_at, a.description),
            )
            known[a.experiment] = a.created_at
        elif known[a.experiment] != a.created_at:
            conflicts.add(a.experiment)
        else:
            db.execute(
                """UPDATE experiments SET started_at = :started_at, description = :description
                   WHERE experiment = :experiment
                     AND (started_at, description) IS NOT (:started_at, :description)""",
                asdict(a),
            )

    return conflicts


def update_current_assignment(db: sqlite3.Connection, unit: str, active: Assignment | None) -> None:
    previous = db.execute(
        "SELECT experiment, assigned_at FROM experiment_worker_assignments WHERE pioreactor_unit = ?",
        (unit,),
    ).fetchone()
    target = (active.experiment, active.assigned_at) if active else None
    if previous == target:
        return
    db.execute("DELETE FROM experiment_worker_assignments WHERE pioreactor_unit = ?", (unit,))
    if target:
        db.execute(
            # A rejoin can restore an interval already present in history.
            # OR IGNORE also applies to the trigger's duplicate history insert.
            "INSERT OR IGNORE INTO experiment_worker_assignments (pioreactor_unit, experiment, assigned_at) VALUES (?, ?, ?)",
            (unit, *target),
        )


def save_assignment_history(db: sqlite3.Connection, history: WorkerHistory) -> None:
    db.executemany(
        """INSERT INTO experiment_worker_assignments_history
           (pioreactor_unit, experiment, assigned_at, unassigned_at, model_name, model_version, software_version)
           VALUES (:unit, :experiment, :assigned_at, :unassigned_at, :model_name, :model_version, :software_version)
           ON CONFLICT (pioreactor_unit, experiment, assigned_at) DO UPDATE SET
             unassigned_at = excluded.unassigned_at, model_name = excluded.model_name,
             model_version = excluded.model_version, software_version = excluded.software_version
           WHERE (unassigned_at, model_name, model_version, software_version) IS NOT
                 (excluded.unassigned_at, excluded.model_name, excluded.model_version, excluded.software_version)""",
        ({"unit": history.pioreactor_unit, **asdict(a)} for a in history.assignments),
    )
