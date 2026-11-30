# -*- coding: utf-8 -*-
"""
Protocol session structures used by calibrator/estimator workflows.
"""
from typing import Any
from typing import cast
from typing import Literal

from msgspec import Struct
from msgspec.json import decode as json_decode
from msgspec.json import encode as json_encode
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.sqlite_cache import cache
from pioreactor.utils.timing import current_utc_timestamp

SessionStatus = Literal["in_progress", "complete", "failed", "aborted"]
StepType = Literal["info", "confirm", "form", "action", "wait", "result"]
FieldType = Literal["string", "float", "int", "bool", "float_list", "choice", "data_table"]
ABORT_MESSAGE = "Calibration aborted by user."


class CalibrationStepField(Struct, kw_only=True):
    name: str
    label: str
    field_type: FieldType
    required: bool = True
    default: Any | None = None
    options: list[str] | None = None
    minimum: float | None = None
    maximum: float | None = None
    min_error_msg: str | None = None
    max_error_msg: str | None = None
    help_text: str | None = None
    # data_table only: [{"key": ..., "label": ..., "editable": bool, "minimum": float | None}]
    columns: list[dict[str, Any]] | None = None


class CalibrationStep(Struct, kw_only=True):
    step_id: str
    step_type: StepType
    title: str | None = None
    body: str | None = None
    fields: list[CalibrationStepField] = []
    metadata: dict[str, Any] = {}
    # Wait steps perform short checks automatically; they never accept user input.
    poll_interval_s: float = 5.0


class CalibrationSession(Struct, kw_only=True, frozen=False):
    session_id: str
    protocol_name: str
    target_device: str
    status: SessionStatus
    step_id: str
    data: dict[str, Any]
    created_at: str
    updated_at: str
    result: dict[str, Any] | None = None
    error: str | None = None


def utc_iso_timestamp() -> str:
    return current_utc_timestamp()


def save_calibration_session(session: CalibrationSession) -> None:
    payload = json_encode(session)
    with local_persistent_storage("calibration_sessions") as store:
        store[session.session_id] = payload


def _read_session(store: cache, session_id: str) -> CalibrationSession | None:
    payload = cast(bytes | str | None, store.get(session_id))
    if payload is None:
        return None
    return json_decode(payload, type=CalibrationSession)


def load_calibration_session(session_id: str) -> CalibrationSession | None:
    with local_persistent_storage("calibration_sessions") as store:
        return _read_session(store, session_id)


def save_calibration_step(session: CalibrationSession) -> CalibrationSession:
    """Commit a finished step unless the user aborted while it was running."""
    payload = json_encode(session)
    with local_persistent_storage("calibration_sessions") as store, store.transaction():
        current = _read_session(store, session.session_id)
        if current is None:
            raise ValueError("Calibration session not found.")
        if current.status == "aborted":
            return current
        store[session.session_id] = payload
    return session


def abort_calibration_session(session_id: str) -> CalibrationSession | None:
    """Mark the latest snapshot aborted so cleanup sees every step that committed before it."""
    with local_persistent_storage("calibration_sessions") as store, store.transaction():
        session = _read_session(store, session_id)
        if session is None:
            return None
        if session.status != "aborted":
            session.status = "aborted"
            session.error = ABORT_MESSAGE
            session.updated_at = utc_iso_timestamp()
            store[session_id] = json_encode(session)
        return session


def finish_calibration_cleanup(aborted: CalibrationSession, error: str | None = None) -> CalibrationSession:
    with local_persistent_storage("calibration_sessions") as store, store.transaction():
        session_id = aborted.session_id
        session = _read_session(store, session_id)
        if session is None:
            raise ValueError("Calibration session not found.")
        if error is None:
            # A successful retry can clear its own prior error. Keep a concurrent failure.
            if session.error != aborted.error or session.error == ABORT_MESSAGE:
                return session
            session.error = ABORT_MESSAGE
        else:
            detail = f"Cleanup failed: {error}"
            if (session.error or "").endswith(detail):
                return session
            session.error = f"{session.error or ABORT_MESSAGE} {detail}"
        session.updated_at = utc_iso_timestamp()
        store[session_id] = json_encode(session)
        return session
