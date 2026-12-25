# -*- coding: utf-8 -*-
"""
Huey background tasks used by the web API, including calibration actions invoked
from `core/pioreactor/web/unit_calibration_sessions_api.py` via the session executor.
This module also hosts the calibration action registry that maps action names
to Huey tasks so unit API handlers can dispatch without hardcoded strings.
"""
# -*- coding: utf-8 -*-
import configparser
import grp
import json
import logging
import os
import pwd
import shutil
import socket
import sqlite3
import stat
import zipfile
from collections.abc import Callable
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from shlex import join
from subprocess import check_call
from subprocess import DEVNULL
from subprocess import Popen
from subprocess import run
from subprocess import TimeoutExpired
from tempfile import mkdtemp
from tempfile import TemporaryFile
from time import monotonic
from time import sleep
from typing import Any
from typing import cast
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

import huey.api as huey_api
from huey import chord as huey_chord
from huey import Error
from huey import SKIPPED
from huey.exceptions import HueyException
from huey.exceptions import ResultTimeout
from msgspec import DecodeError
from msgspec import to_builtins
from msgspec.json import decode as json_decode
from msgspec.json import encode as json_encode
from pioreactor import exc
from pioreactor import types as pt
from pioreactor import whoami
from pioreactor.bioreactor import get_bioreactor_variable_definitions
from pioreactor.calibrations.structured_session import CalibrationSession
from pioreactor.calibrations.structured_session import finish_calibration_cleanup
from pioreactor.camera import camera_auto_capture_is_enabled
from pioreactor.camera import CameraCaptureError
from pioreactor.camera import CameraStillMetadata
from pioreactor.camera import CameraUnavailableError
from pioreactor.camera import capture_camera_focus_preview
from pioreactor.camera import capture_camera_still
from pioreactor.camera import delete_camera_focus_preview
from pioreactor.camera import delete_camera_stills_for_experiment
from pioreactor.camera import get_camera_detection_status
from pioreactor.camera import get_camera_status
from pioreactor.camera import list_camera_still_metadata
from pioreactor.camera import start_camera_warmer
from pioreactor.camera import stop_camera_warmer
from pioreactor.cli.pio import is_staged_release_archive
from pioreactor.cluster_management import get_workers_in_inventory
from pioreactor.cluster_membership import configured_leader
from pioreactor.cluster_membership import standalone_config_path
from pioreactor.config import config as pioreactor_config
from pioreactor.config import get_leader_hostname
from pioreactor.config import uses_local_mqtt_bridge
from pioreactor.experiment_assignments import apply_history
from pioreactor.experiment_assignments import WorkerHistory
from pioreactor.http_response import decode_unit_api_error_payload
from pioreactor.logging import create_logger
from pioreactor.mureq import HTTPErrorStatus
from pioreactor.mureq import HTTPException
from pioreactor.mureq import Response
from pioreactor.paths import get_dot_pioreactor_path
from pioreactor.paths import get_run_pioreactor_path
from pioreactor.plugin_management import get_plugins
from pioreactor.plugin_management.utils import get_package_plugin_display_name
from pioreactor.plugin_management.utils import get_plugin_artifact_display_name
from pioreactor.plugin_management.utils import get_plugin_display_name
from pioreactor.plugin_management.utils import get_python_plugin_file_display_name
from pioreactor.pubsub import delete_from_unit
from pioreactor.pubsub import get_from_leader
from pioreactor.pubsub import get_from_unit
from pioreactor.pubsub import patch_into_unit
from pioreactor.pubsub import post_into_unit
from pioreactor.pubsub import prune_retained_messages
from pioreactor.pubsub import publish
from pioreactor.structs import CalibrationBase
from pioreactor.structs import EstimatorBase
from pioreactor.structs import subclass_union
from pioreactor.utils import local_persistent_storage
from pioreactor.utils import usb as usb_utils
from pioreactor.utils.files import write_file_atomically
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.networking import cp_file_across_cluster
from pioreactor.utils.networking import MAX_PARALLEL_COPIES
from pioreactor.utils.networking import resolve_to_address
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.web.config import huey
from pioreactor.web.db import delete_experiment_records
from pioreactor.web.db import get_database_space_stats
from pioreactor.web.db import open_app_database_connection
from pioreactor.whoami import get_unit_name

CalibrationActionHandler = tuple[
    Any,
    str,
    Callable[[Any], dict[str, Any]],
]
FanoutResult = dict[str, Any]
UnitApiMethod = Literal["GET", "POST", "PATCH", "DELETE"]

# Registry of calibration action -> handler that returns a Huey task, label, and normalizer.
calibration_actions: dict[str, Callable[[dict[str, Any]], CalibrationActionHandler]] = {}
MINIMUM_EXPORT_FREE_BYTES = 64 * 1024 * 1024
periodic_task = getattr(huey, "periodic_task")
on_shutdown = getattr(huey, "on_shutdown")
crontab = getattr(huey_api, "crontab")


def _format_usb_partition_for_log(partition: usb_utils.UsbPartition) -> str:
    return f"{partition.display_name} ({partition.device})"


@huey.task(priority=20)
def get_camera_status_task(unit: str, experiment: str | None = None) -> dict[str, Any]:
    status = get_camera_status(unit, experiment=experiment)
    status["snapshot_interval_minutes"] = camera_snapshot_interval_minutes()
    return status


@huey.task(priority=10)
def publish_latest_camera_still_task(
    unit: str,
    experiment: str,
    latest_still: dict[str, Any] | None,
) -> None:
    try:
        publish(
            f"pioreactor/{unit}/{experiment}/camera/latest_still",
            json_encode(latest_still) if latest_still is not None else None,
            retries=1,
            retain=True,
        )
    except ConnectionRefusedError:
        logger.debug(f"Unable to publish the latest camera still for `{unit}` in experiment `{experiment}`.")


def enqueue_latest_camera_still_publication(
    unit: str,
    experiment: str,
    latest_still: CameraStillMetadata | None,
) -> None:
    publish_latest_camera_still_task(
        unit,
        experiment,
        to_builtins(latest_still) if latest_still is not None else None,
    )


@huey.task(priority=20)
@huey.lock_task("camera-lock")
def capture_camera_still_task(
    unit: str,
    experiment: str | None,
) -> dict[str, Any]:
    metadata = capture_camera_still(
        unit,
        experiment=experiment,
        capture_reason="manual",
    )
    logger.debug(
        f"User requested a manual camera snapshot {metadata.image_id} on `{unit}` "
        f"for experiment `{experiment}`."
    )
    if experiment is not None:
        enqueue_latest_camera_still_publication(unit, experiment, metadata)
    return to_builtins(metadata)


@huey.task(priority=20)
@huey.lock_task("camera-lock")
def capture_camera_focus_preview_task(
    unit: str,
    session_id: str,
) -> dict[str, bool | int | None]:
    _, focus_score = capture_camera_focus_preview(unit, session_id)
    logger.debug(f"User requested a manual-focus camera preview on `{unit}` for session `{session_id}`.")
    return {"captured": True, "focus_score": focus_score}


@huey.task(priority=20)
def delete_camera_focus_preview_task(unit: str, session_id: str) -> dict[str, bool]:
    deleted = delete_camera_focus_preview(session_id)
    if deleted:
        logger.debug(f"Deleted the manual-focus camera preview on `{unit}` for session `{session_id}`.")
    return {"deleted": deleted}


def camera_snapshot_interval_minutes() -> int:
    interval_minutes = pioreactor_config.getint("camera", "snapshot_interval_minutes", fallback=1)
    if interval_minutes < 0:
        raise ValueError("camera.snapshot_interval_minutes must be 0 or a positive integer")
    return interval_minutes


def camera_snapshot_is_due(unit: str, experiment: str, interval_minutes: int) -> bool:
    recent_stills = list_camera_still_metadata(unit, experiment=experiment, limit=1)
    if not recent_stills:
        return True

    current_scheduler_minute = current_utc_datetime().replace(second=0, microsecond=0)
    latest_capture_minute = recent_stills[0].captured_at.replace(second=0, microsecond=0)
    return current_scheduler_minute - latest_capture_minute >= timedelta(minutes=interval_minutes)


@periodic_task(crontab(minute="*"), priority=20)
@huey.lock_task("camera-lock")
def capture_camera_still_periodic_task() -> dict[str, Any]:
    interval_minutes = camera_snapshot_interval_minutes()
    if interval_minutes == 0 or not camera_auto_capture_is_enabled():
        return {"captured": False, "reason": "disabled"}

    unit = get_unit_name()
    if not whoami.is_active(unit):
        return {"captured": False, "reason": "inactive"}

    # Check the camera before asking the leader for the experiment, so a unit without a camera doesn't
    # ask the leader every minute. Definitive detection results are cached, so this probes once per process.
    if get_camera_detection_status() == "configured_camera_not_detected":
        return {"captured": False, "reason": "camera_unavailable"}

    try:
        experiment = whoami.get_assigned_experiment_name(unit)
    except (exc.NotAssignedAnExperimentError, HTTPException):
        return {"captured": False, "reason": "no_assigned_experiment"}

    if not camera_snapshot_is_due(unit, experiment, interval_minutes):
        return {"captured": False, "reason": "not_due"}

    try:
        metadata = capture_camera_still(
            unit,
            experiment=experiment,
            capture_reason="scheduled",
        )
    except CameraUnavailableError:
        return {"captured": False, "reason": "camera_unavailable"}
    except CameraCaptureError as error:
        logger.debug(f"Scheduled camera capture failed on `{unit}`: {error}")
        return {"captured": False, "reason": "capture_failed", "error": str(error)}

    enqueue_latest_camera_still_publication(unit, experiment, metadata)
    return {"captured": True, "still": to_builtins(metadata)}


def register_calibration_action(
    action: str,
    handler: Callable[[dict[str, Any]], CalibrationActionHandler],
) -> None:
    calibration_actions[action] = handler


def get_calibration_action(action: str) -> Callable[[dict[str, Any]], CalibrationActionHandler]:
    handler = calibration_actions.get(action)
    if handler is None:
        raise ValueError(f"Unknown calibration action: {action}")
    return handler


logger = create_logger(
    "background_tasks",
    source="huey",
    experiment="$experiment",
    log_file_location=pioreactor_config["logging"]["ui_log_file"],
)

logger.setLevel(logging.DEBUG)

# NOTE: we use logger.debug here else the UI's log tables can get filled with red errors.

PIO_EXECUTABLE = os.environ["PIO_EXECUTABLE"]
PIOS_EXECUTABLE = os.environ["PIOS_EXECUTABLE"]

ALLOWED_ENV = (
    "EXPERIMENT",
    "JOB_SOURCE",
    "TESTING",
    "HOSTNAME",
    "HARDWARE",
    "FIRMWARE",
    "DEBUG",
    "MODEL_NAME",
    "MODEL_VERSION",
    "SKIP_PLUGINS",
    "DOT_PIOREACTOR",
    "GLOBAL_CONFIG",
    "LOCAL_CONFIG",
    "HAT_PRESENT",
)


def _with_units(command: list[str], units: list[str]) -> list[str]:
    command_with_units = list(command)
    for unit in units:
        command_with_units.extend(["--units", unit])
    return command_with_units


def _safe_zip_members(members: list[zipfile.ZipInfo]) -> None:
    for member in members:
        filename = member.filename
        if filename.startswith("/"):
            raise ValueError("Archive contains absolute paths, aborting import.")
        path = Path(filename)
        if ".." in path.parts:
            raise ValueError("Archive contains path traversal, aborting import.")
        is_symlink = member.external_attr >> 16 & 0o120000 == 0o120000
        if is_symlink:
            raise ValueError("Archive contains symbolic links, aborting import.")


def _apply_ownership(target: Path, user: str, group: str) -> None:
    try:
        uid = pwd.getpwnam(user).pw_uid
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        logger.error(f"Unable to resolve ownership for {user}:{group}")
        return

    for root, dirs, files in os.walk(target):
        _chown_directory(Path(root), uid, gid)
        for name in dirs:
            _chown_directory(Path(root) / name, uid, gid)
        for name in files:
            _chown_path(Path(root) / name, uid, gid)


def _chown_path(path: Path, uid: int, gid: int) -> None:
    try:
        os.chown(path, uid, gid)
    except PermissionError:
        logger.error(f"Failed to set ownership on {path}")


def _chown_directory(path: Path, uid: int, gid: int) -> None:
    try:
        os.chown(path, uid, gid)
    except PermissionError:
        logger.error(f"Failed to set ownership on {path}")
        return

    try:
        mode = path.stat().st_mode
        if not mode & stat.S_ISGID:
            os.chmod(path, mode | stat.S_ISGID)
    except PermissionError:
        logger.error(f"Failed to apply setgid on {path}")


def validate_dot_pioreactor_archive(
    archive_path: str | Path, expected_hostname: str
) -> dict[str, Any] | None:
    """
    Performs validation on a zipped DOT_PIOREACTOR archive.
    Returns parsed metadata (if available) after enforcing hostname constraints.
    Raises ValueError on validation failures.
    """
    path = Path(archive_path)
    with zipfile.ZipFile(path, "r") as zf:
        _safe_zip_members(zf.infolist())
        try:
            metadata_bytes = zf.read("pioreactor_export_metadata.json")
        except KeyError:
            return None
        try:
            metadata = json.loads(metadata_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Archive metadata invalid") from exc

        exported_name = metadata.get("name")
        if exported_name and exported_name != expected_hostname:
            raise ValueError(f"Archive prepared for {exported_name}, cannot import into {expected_hostname}")
        return metadata


def filter_to_allowed_env(env: Mapping[str, str | None]) -> dict[str, str]:
    """
    Filter the environment dictionary to only include allowed keys.
    This is used to prevent passing sensitive or unnecessary environment variables.
    """
    merged_env: dict[str, str | None] = dict(os.environ)
    merged_env.update(env)
    return {
        k: v for k, v in merged_env.items() if k in ALLOWED_ENV and v is not None and v != "" and v != "None"
    }


def fanout_success(unit: str, value: Any) -> FanoutResult:
    """Wrap a successful per-unit fanout value.

    Current invariant: fanout aggregation never unwraps these envelopes. Edge
    consumers that need domain data read ``value`` after checking ``ok``.
    """
    return {
        "ok": True,
        "unit": unit,
        "value": normalize_fanout_success_value(value),
    }


def normalize_fanout_success_value(value: Any) -> Any:
    if not isinstance(value, dict) or value.get("status") != "success":
        return value

    value_without_status = {key: item for key, item in value.items() if key != "status"}
    return value_without_status or {}


def fanout_failure(
    unit: str,
    error_kind: str,
    message: str,
    *,
    retryable: bool,
    status_code: int | None = None,
    cause: str | None = None,
    remediation: str | None = None,
) -> FanoutResult:
    """Wrap a failed per-unit fanout result without aborting the aggregate fanout."""
    error: dict[str, Any] = {
        "kind": error_kind,
        "message": message,
    }
    if cause:
        error["cause"] = cause
    if remediation:
        error["remediation"] = remediation

    return {
        "ok": False,
        "unit": unit,
        "error": error,
        "status_code": status_code,
        "retryable": retryable,
    }


def unknown_operation_result(result: FanoutResult, task: dict[str, Any] | None = None) -> FanoutResult:
    """An unobserved outcome never authorizes resubmitting the original operation."""
    result = result | {"retryable": False, "outcome": "unknown", "recovery_action": "check_state"}
    result["error"] = result["error"] | {
        "remediation": "The operation may still complete. Check unit state before taking further action; do not resubmit it."
    }
    if task is not None:
        operation = {key: task[key] for key in ("task_id", "result_url_path") if key in task}
        if operation:
            result["operation"] = {"unit": result["unit"]} | operation
        if "result_url_path" in operation:
            result["recovery_action"] = "poll_task"
            result["error"]["remediation"] = (
                "The operation may still complete. "
                "GET operation.result_url_path on operation.unit; do not resubmit it."
            )
    return result


def fanout_result_succeeded(value: Any) -> bool:
    return isinstance(value, dict) and value.get("ok") is True and "value" in value


def fanout_result_failed(value: Any) -> bool:
    return isinstance(value, dict) and value.get("ok") is False and "error" in value


def _fanout_failure_from_response(
    unit: str,
    response: Response | None,
    *,
    fallback_kind: str,
    fallback_message: str,
    retryable: bool,
) -> FanoutResult:
    payload = decode_unit_api_error_payload(response)
    status_code = response.status_code if response is not None else None

    if payload is None:
        return fanout_failure(
            unit,
            fallback_kind,
            fallback_message,
            retryable=retryable,
            status_code=status_code,
        )

    return fanout_failure(
        unit,
        fallback_kind,
        payload.error,
        retryable=retryable,
        status_code=status_code,
        cause=payload.cause,
        remediation=payload.remediation,
    )


def _process_json_response(
    unit: str,
    response: Response,
    data: dict[str, Any],
) -> tuple[str, Any]:
    if 200 <= response.status_code < 300:
        if "task_id" in data:
            if data.get("status") == "succeeded":
                return unit, fanout_success(unit, data.get("result"))
            if data.get("status") == "failed":
                return unit, fanout_failure(
                    unit,
                    "task_failed",
                    data.get("error") or "Unit task failed.",
                    retryable=False,
                    status_code=response.status_code,
                    cause=data.get("cause"),
                    remediation=data.get("remediation"),
                )
            return unit, unknown_operation_result(
                fanout_failure(
                    unit,
                    "task_incomplete",
                    f"Unit task status is {data.get('status') or 'unknown'}.",
                    retryable=False,
                    status_code=response.status_code,
                ),
                data,
            )
        return unit, fanout_success(unit, data)
    return unit, fanout_failure(
        unit,
        "http_error",
        f"Unit returned HTTP {response.status_code}.",
        retryable=response.status_code >= 500,
        status_code=response.status_code,
    )


def _unit_connection_message(address: str | None, error: HTTPException, fallback: str) -> str:
    if address is None:
        return fallback
    if isinstance(error.__cause__, socket.gaierror):
        return (
            f"The leader could not resolve {address}. Check hostname resolution on the leader "
            "or set the worker’s IP in [cluster.addresses]."
        )
    if address.lower().rstrip(".").endswith(".local"):
        return (
            f"{fallback} The leader tried {address}. Check that the hostname resolves on the leader "
            "or set the worker’s IP in [cluster.addresses]."
        )
    return fallback


def _process_delayed_json_response(
    unit: str,
    address: str,
    response: Response,
    *,
    max_attempts: int | None,
    timeout: float,
    retry_sleep_s: float = 0.25,
) -> tuple[str, Any]:
    """
    Handle delayed HTTP responses (202 with result_url_path) and immediate 2xx responses.
    Poll once immediately, then wait between subsequent pending polls. The wait starts at 50 ms and
    doubles up to retry_sleep_s, since most unit tasks finish within ~100 ms of being accepted.
    Returns the unit and the appropriate JSON data or result value.
    """
    data = response.json()
    deadline = monotonic() + timeout
    retried = False
    remaining_attempts = max_attempts
    pending_sleep_s = min(0.05, retry_sleep_s)
    task_metadata: dict[str, Any] = {}

    while response.status_code == 202 and "result_url_path" in data:
        task_metadata.update({key: data[key] for key in ("task_id", "result_url_path") if key in data})
        remaining_time = deadline - monotonic()
        if remaining_attempts == 0 or remaining_time <= 0:
            return unit, unknown_operation_result(
                fanout_failure(
                    unit,
                    "task_timeout",
                    "Timed out waiting for unit task result.",
                    retryable=False,
                    status_code=response.status_code,
                ),
                task_metadata,
            )

        endpoint = data["result_url_path"]
        if remaining_attempts is not None:
            remaining_attempts -= 1

        delayed_response: Response | None = None
        try:
            delayed_response = get_from_unit(unit, endpoint, address=address, timeout=remaining_time)
            delayed_response.raise_for_status()
            response = delayed_response
            data = response.json()
        except (HTTPErrorStatus, HTTPException) as e:
            logger.debug(
                f"Could not get from `{unit}`'s {address=}, {endpoint=}, sent json=None and returned {e}."
                f"{_summarize_unit_api_error(delayed_response)}"
            )
            if (
                not retried
                and remaining_attempts != 0
                and (delayed_response is None or delayed_response.status_code in (502, 503, 504))
            ):
                retried = True
                continue

            message = f"Could not GET from {unit}'s {endpoint}."
            if delayed_response is None:
                message = _unit_connection_message(address, e, message)
            return unit, unknown_operation_result(
                _fanout_failure_from_response(
                    unit,
                    delayed_response,
                    fallback_kind="http_error" if delayed_response is not None else "connection_error",
                    fallback_message=message,
                    retryable=False,
                ),
                task_metadata,
            )
        except DecodeError:
            logger.debug(
                f"Could not decode response from `{unit}`'s {endpoint=}, sent json=None and returned {_response_body_for_logging(delayed_response)}."
            )
            return unit, unknown_operation_result(
                fanout_failure(
                    unit,
                    "decode_error",
                    f"Could not decode response from {unit}'s {endpoint}.",
                    retryable=False,
                    status_code=delayed_response.status_code if delayed_response is not None else None,
                ),
                task_metadata,
            )

        if response.status_code == 202 and "result_url_path" in data:
            sleep(min(pending_sleep_s, max(0.0, deadline - monotonic())))
            pending_sleep_s = min(2 * pending_sleep_s, retry_sleep_s)

    return _process_json_response(unit, response, data)


@huey.on_startup()
def initialized() -> None:
    logger.debug("Starting Huey consumer...")
    try:
        plugins = get_plugins()
        for plugin in plugins:
            logger.debug(f"Loading plugin `{plugin}`")
        start_camera_warmer()
    except Exception:
        raise


@on_shutdown()
def clean_up_camera_warmer() -> None:
    stop_camera_warmer()


@huey.task(priority=50)
def pio_run(
    *args: str,
    env: dict[str, str] | None = None,
    config_overrides: tuple[str, ...] = (),
    grace_s: float = 1.00,  # how long to watch for "fast-fail"
) -> dict[str, Any]:
    command = (PIO_EXECUTABLE, "run") + config_overrides + args

    env = filter_to_allowed_env(env or {})

    logger.debug(f"Executing `{join(command)}`, {env=}")

    result: dict[str, Any] = {
        "ok": False,
        "argv": list(command),
    }

    stdio = TemporaryFile(mode="w+b")
    try:
        proc = Popen(
            command,
            start_new_session=True,  # detach from our session
            env=env,
            stdin=DEVNULL,
            stdout=stdio,
            stderr=stdio,
            close_fds=True,
        )
    except Exception as exc:
        stdio.close()
        logger.error("Failed to spawn %r", command)
        result["error"] = str(exc) or "Failed to spawn process."
        return result

    # If it exits during the grace window, it probably failed fast (e.g., bad args).
    try:
        proc.wait(timeout=grace_s)
    except TimeoutExpired:
        # Still running after the grace window: treat as "started successfully".
        stdio.close()
        return {"ok": True}
    else:
        stdio.seek(0)
        process_output = stdio.read().decode("utf-8", errors="replace").strip()
        stdio.close()

        if proc.returncode == 0:
            return {"ok": True}

        result["error"] = f"Command exited during startup grace window. Exit code {proc.returncode}."
        if process_output:
            result["error"] += f" {process_output.splitlines()[-1]}"
        raise RuntimeError(result["error"])


@huey.task()
@huey.lock_task("inventory-lock")
def add_new_pioreactor(
    new_pioreactor_name: str, version: str, model: str, address: str | None = None
) -> bool:
    command = [PIO_EXECUTABLE, "workers", "add", new_pioreactor_name, "-v", version, "-m", model]
    if address:
        command.extend(["--address", address])
    logger.debug(f"Executing `{join(command)}`")
    result = run(command, capture_output=True, text=True)
    if result.returncode != 0:
        # `pio workers add` ends with `Error: <reason>`; the full output is in its logs. Fall back
        # to the last line of output, e.g. a traceback's, or the exit code if there is none.
        lines = result.stderr.strip().splitlines() or result.stdout.strip().splitlines()
        error_lines = [line for line in lines if line.startswith("Error: ")]
        if error_lines:
            raise RuntimeError(error_lines[-1].removeprefix("Error: "))
        raise RuntimeError(lines[-1] if lines else f"`pio workers add` exited with code {result.returncode}.")
    return True


@huey.task(priority=10)
def check_model_hardware(model_name: str, model_version: str) -> dict[str, str]:
    from pioreactor.unit_model import check_model_hardware as _check_model_hardware

    return _check_model_hardware(model_name, model_version)


@huey.task(priority=10)
def report_active_to_leader(is_active: bool) -> bool:
    # A task, not inline, so the caller doesn't wait on the leader: up to the timeout when the
    # leader is down, and inside the leader's own timeout when it forwarded the change.
    from pioreactor.config import leader_address
    from pioreactor.unit_active import report_active_to_leader as _report_active_to_leader

    return _report_active_to_leader(leader_address, is_active)


@huey.task()
def update_app_across_cluster(units: str = "$broadcast") -> bool:
    # CPU heavy / IO heavy
    if units == "$broadcast":
        logger.debug("Updating app on leader")
        leader_update_command = [PIO_EXECUTABLE, "update", "app", "--defer-web-restart"]
        check_call(leader_update_command)

        workers = [unit for unit in get_workers_in_inventory() if unit != get_leader_hostname()]
        if workers:
            logger.debug(f"Updating app on non-leader workers: {workers}")
            worker_update_command = _with_units([PIOS_EXECUTABLE, "update", "app", "-y"], workers)
            run(worker_update_command)
        else:
            logger.debug("No non-leader workers to update")

        sleep(2)
        logger.debug("Restarting pioreactor-web.target after cluster update")
        check_call(["sudo", "systemctl", "restart", "pioreactor-web.target"])
        return True

    logger.debug(f"Updating app on unit {units}")
    specific_unit_update_command = [PIOS_EXECUTABLE, "update", "app", "-y", "--units", units]
    run(specific_unit_update_command)
    return True


def queue_archive_update(archive_location: str, units: str) -> "huey_api.Result[Any]":
    update = update_app_from_release_archive_across_cluster.s(archive_location, units)
    if units in ("$broadcast", get_leader_hostname()):
        # Restarting the web target also stops Huey. Its pipeline stores the update result
        # before dispatching the restart, so polling survives the service restart.
        update.then(_restart_web_after_archive_update)
    huey.enqueue(update)
    return huey_api.Result(huey, update)


@huey.task()
def _restart_web_after_archive_update(archive_update: dict[str, Any]) -> None:
    logger.info(
        "Restarting the web service after the release update. Unit outcomes: %s", archive_update["units"]
    )
    sleep(2)
    check_call(["sudo", "systemctl", "restart", "pioreactor-web.target"])


@huey.task()
def update_app_from_release_archive_across_cluster(archive_location: str, units: str) -> dict[str, Any]:
    try:
        return _update_app_from_release_archive_across_cluster(archive_location, units)
    finally:
        # This task owns the staged archive: the leader keeps it available while workers copy it.
        if is_staged_release_archive(archive_location):
            Path(archive_location).unlink(missing_ok=True)


def _update_app_from_release_archive_across_cluster(archive_location: str, units: str) -> dict[str, Any]:
    leader = get_leader_hostname()
    update_leader = units in ("$broadcast", leader)
    outcomes: dict[str, str] = {}
    if update_leader:
        logger.debug(f"Updating app on leader from {archive_location}")
        check_call([PIO_EXECUTABLE, "update", "app", "--source", archive_location, "--defer-web-restart"])
        outcomes[leader] = "installed"

    if units == "$broadcast":
        workers = [unit for unit in get_workers_in_inventory() if unit != leader]
    else:
        workers = [] if units == leader else [units]

    if workers:
        worker_archive_location = f"/tmp/{Path(archive_location).name}"
        with ThreadPoolExecutor(max_workers=min(len(workers), MAX_PARALLEL_COPIES)) as executor:
            submissions = executor.map(
                lambda unit: _copy_release_archive_and_update(
                    unit, archive_location, worker_archive_location
                ),
                workers,
            )
            outcomes.update(zip(workers, submissions, strict=True))

    failures = [
        f"{unit}: {outcome.replace('_', ' ')}"
        for unit, outcome in outcomes.items()
        if outcome not in {"installed", "submitted"}
    ]
    # Keep the stored result portable across software versions during the leader restart.
    if failures:
        return {
            "archive_update": {
                "status": "failed",
                "result": False,
                "units": outcomes,
                "error": "Release update failed on " + ", ".join(failures) + ".",
                "remediation": "Check the affected units' logs and versions before retrying.",
            }
        }
    return {"archive_update": {"status": "succeeded", "result": True, "units": outcomes}}


def _copy_release_archive_and_update(unit: str, archive_location: str, worker_archive_location: str) -> str:
    # The worker update is accepted asynchronously, so a successful submission does not confirm installation.
    commands = (
        (
            "copy_failed",
            [PIOS_EXECUTABLE, "cp", archive_location, worker_archive_location, "-y", "--units", unit],
        ),
        (
            "submission_failed",
            [PIOS_EXECUTABLE, "update", "app", "--source", worker_archive_location, "-y", "--units", unit],
        ),
    )
    for failure, command in commands:
        try:
            if run(command).returncode != 0:
                return failure
        except OSError as error:
            logger.error(f"Could not start {command[0]} {command[1]} for {unit}: {error}")
            return failure
    return "submitted"


@huey.task()
def pio(*args: str, env: dict[str, str] | None = None) -> bool:
    env = filter_to_allowed_env(env or {})
    logger.debug(f'Executing `{join(("pio",) + args)}`, {env=}')
    result = run(
        (PIO_EXECUTABLE,) + args,
        env=env,
        stdout=DEVNULL,
        stderr=DEVNULL,
    )
    return result.returncode == 0


@huey.task()
def list_plugins_installed() -> tuple[bool, str]:
    from pioreactor.plugin_management.list_plugins import list_plugins_as_json

    try:
        return True, list_plugins_as_json()
    except Exception as exc:
        logger.debug(str(exc))
        return False, str(exc)


@huey.task()
def calibration_execute_pump(pump_device: str, duration_s: float, hz: float, dc: float) -> bool:
    from pioreactor.calibrations.protocols.pump_duration_based import _build_transient_calibration
    from pioreactor.calibrations.protocols.pump_duration_based import _get_execute_pump_for_device
    from pioreactor.whoami import get_testing_experiment_name

    logger.debug(
        "Starting pump calibration action: device=%s duration_s=%s hz=%s dc=%s",
        pump_device,
        duration_s,
        hz,
        dc,
    )
    execute_pump = _get_execute_pump_for_device(pump_device)
    calibration = _build_transient_calibration(hz=hz, dc=dc, unit=get_unit_name())
    execute_pump(
        duration=duration_s,
        source_of_event="pump_calibration",
        unit=get_unit_name(),
        experiment=get_testing_experiment_name(),
        calibration=calibration,
    )
    return True


@huey.task()
def calibration_measure_standard(
    rpm: float,
    channel_angle_map: dict[str, str],
    experiment: str,
) -> dict[str, float]:
    from pioreactor.calibrations.protocols.od_standards import _measure_standard

    logger.debug(
        "Starting OD standards measurement: rpm=%s channels=%s",
        rpm,
        sorted(channel_angle_map.keys()),
    )
    typed_map = {
        cast(pt.PdChannel, channel): cast(pt.PdAngle, angle) for channel, angle in channel_angle_map.items()
    }
    voltages = _measure_standard(
        rpm=rpm,
        channel_angle_map=typed_map,
        experiment=experiment,
    )
    logger.debug("Finished OD standards measurement: rpm=%s", rpm)
    return {str(channel): float(voltage) for channel, voltage in voltages.items()}


@huey.task()
def calibration_fusion_standard_observation(
    od_value: float,
    rpm: float,
    repeats: int = 1,
) -> dict[str, object]:
    from pioreactor.calibrations.protocols.od_fusion_standards import _measure_fusion_standard_samples

    logger.debug(
        "Starting fusion OD observation: od_value=%s rpm=%s",
        od_value,
        rpm,
    )
    samples = _measure_fusion_standard_samples(
        rpm=rpm,
        repeats=repeats,
    )
    serialized_samples = [{str(angle): float(value) for angle, value in sample.items()} for sample in samples]
    logger.debug(
        "Finished fusion OD observation: od_value=%s rpm=%s",
        od_value,
        rpm,
    )
    return {"samples": serialized_samples}


@huey.task()
def calibration_run_stirring(min_dc: float | None, max_dc: float | None) -> dict[str, object]:
    from pioreactor.calibrations.protocols.stirring_dc_based import collect_stirring_measurements

    logger.debug("Starting stirring calibration: min_dc=%s max_dc=%s", min_dc, max_dc)
    dcs, rpms = collect_stirring_measurements(min_dc=min_dc, max_dc=max_dc)
    logger.debug(
        "Finished stirring calibration: min_dc=%s max_dc=%s steps=%s",
        min_dc,
        max_dc,
        len(dcs),
    )
    return {"dcs": dcs, "rpms": rpms}


@huey.task()
def update_calibration_measurements(
    device: str,
    calibration_name: str,
    included: list[bool],
    y_values: list[float] | None = None,
    x_values: list[float] | None = None,
) -> dict[str, Any]:
    from pioreactor.calibrations import load_calibration
    from pioreactor.calibrations.refit import refit_calibration

    calibration = load_calibration(device, calibration_name)
    candidate = refit_calibration(calibration, included, y_values, x_values)
    candidate.save_to_disk_for_device(device)
    result = to_builtins(candidate)
    result["is_active"] = candidate.is_active(device)
    result["pioreactor_unit"] = whoami.get_unit_name()
    return result


@huey.task()
def update_worker_calibration_measurements(
    unit: str,
    device: str,
    calibration_name: str,
    included: list[bool],
    y_values: list[float] | None = None,
    x_values: list[float] | None = None,
) -> dict[str, Any]:
    from pioreactor.web.cache import invalidate_calibrations_cache

    _, result = _request_unit(
        "PATCH",
        unit,
        f"/unit_api/calibrations/{quote(device, safe='')}/{quote(calibration_name, safe='')}",
        json={"included": included, "y_values": y_values, "x_values": x_values},
        timeout=30.0,
    )
    # Invalidate after worker completion, including uncertain outcomes after network errors.
    invalidate_calibrations_cache(unit)
    return {unit: result}


@huey.task()
def save_uploaded_calibration(path: str, raw_yaml: str) -> bool:
    write_file_atomically(Path(path), raw_yaml.encode("utf-8"))
    return True


@huey.task()
def calibration_save_calibration(device: str, calibration_payload: dict[str, object]) -> dict[str, str]:
    logger.debug(
        "Starting calibration save: device=%s payload_keys=%s",
        device,
        sorted(calibration_payload.keys()),
    )
    all_calibrations = subclass_union(CalibrationBase)
    calibration = json_decode(json_encode(calibration_payload), type=all_calibrations)
    path = calibration.save_to_disk_for_device(device)
    calibration.set_as_active_calibration_for_device(device)
    logger.debug(
        "Finished calibration save: device=%s calibration_name=%s path=%s",
        device,
        calibration.calibration_name,
        path,
    )
    return {"path": path, "device": device, "calibration_name": calibration.calibration_name}


@huey.task()
def estimator_save_estimator(device: str, estimator_payload: dict[str, object]) -> dict[str, str]:

    logger.debug(
        "Starting estimator save: device=%s payload_keys=%s",
        device,
        sorted(estimator_payload.keys()),
    )
    all_estimators = subclass_union(EstimatorBase)
    estimator = json_decode(json_encode(estimator_payload), type=all_estimators)
    path = estimator.save_to_disk_for_device(device)
    estimator.set_as_active_calibration_for_device(device)
    logger.debug(
        "Finished estimator save: device=%s estimator_name=%s path=%s",
        device,
        estimator.estimator_name,
        path,
    )
    return {"path": path, "device": device, "estimator_name": estimator.estimator_name}


@huey.task()
def calibration_read_voltage() -> float:
    from pioreactor.hardware import voltage_in_aux

    voltage = float(voltage_in_aux())
    return voltage


def _dict_or_empty_normalizer(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    return {}


def _voltage_normalizer(result: Any) -> dict[str, Any]:
    return {"voltage": float(result)}


def _voltages_normalizer(result: Any) -> dict[str, Any]:
    return {"voltages": result}


def _register_core_calibration_actions() -> None:
    register_calibration_action(
        "pump",
        lambda payload: (
            calibration_execute_pump(
                payload["pump_device"],
                float(payload["duration_s"]),
                float(payload["hz"]),
                float(payload["dc"]),
            ),
            "Pump action",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "od_standards_measure",
        lambda payload: (
            calibration_measure_standard(
                float(payload["rpm"]),
                payload["channel_angle_map"],
                payload["experiment"],
            ),
            "OD measurement",
            _voltages_normalizer,
        ),
    )
    register_calibration_action(
        "od_fusion_standard_observation",
        lambda payload: (
            calibration_fusion_standard_observation(
                float(payload["od_value"]),
                float(payload["rpm"]),
                int(payload.get("repeats", 1)),
            ),
            "Fusion OD observation",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "stirring_calibration",
        lambda payload: (
            calibration_run_stirring(
                float(payload["min_dc"]) if (payload.get("min_dc") is not None) else None,
                float(payload["max_dc"]) if (payload.get("max_dc") is not None) else None,
            ),
            "Stirring calibration",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "camera_focus_capture",
        lambda payload: (
            capture_camera_focus_preview_task(
                str(payload["unit"]),
                str(payload["session_id"]),
            ),
            "Camera focus preview",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "camera_focus_cleanup",
        lambda payload: (
            delete_camera_focus_preview_task(
                str(payload["unit"]),
                str(payload["session_id"]),
            ),
            "Camera focus preview cleanup",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "read_aux_voltage",
        lambda payload: (
            calibration_read_voltage(),
            "Aux voltage read",
            _voltage_normalizer,
        ),
    )
    register_calibration_action(
        "save_calibration",
        lambda payload: (
            calibration_save_calibration(
                payload["device"],
                payload["calibration"],
            ),
            "Saving calibration",
            _dict_or_empty_normalizer,
        ),
    )
    register_calibration_action(
        "save_estimator",
        lambda payload: (
            estimator_save_estimator(
                payload["device"],
                payload["estimator"],
            ),
            "Saving estimator",
            _dict_or_empty_normalizer,
        ),
    )


_register_core_calibration_actions()


def execute_calibration_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    from huey.exceptions import HueyException
    from huey.exceptions import TaskException

    handler = get_calibration_action(action)
    task, error_label, normalize = handler(payload)
    try:
        result = task(blocking=True, timeout=300)
    except TaskException as exc:
        raise ValueError(f"{error_label} failed: {exc}") from exc
    except HueyException as exc:
        raise ValueError(f"{error_label} timed out.") from exc
    return normalize(result)


@huey.task()
def advance_calibration_session_task(
    session_id: str, inputs: dict[str, Any], expected_step_id: str | None = None
) -> dict[str, Any]:
    """
    Advance a calibration session by one step and return {"session", "step"}.

    Steps can wait minutes on hardware actions, which are Huey tasks themselves, so
    this needs a consumer with at least two workers.
    """
    from pioreactor.calibrations.registry import get_protocol_for_session
    from pioreactor.calibrations.session_flow import advance_session
    from pioreactor.calibrations.session_flow import get_session_step
    from pioreactor.calibrations.structured_session import load_calibration_session
    from pioreactor.calibrations.structured_session import save_calibration_step

    session = load_calibration_session(session_id)
    if session is None:
        raise ValueError("Calibration session not found.")
    protocol = get_protocol_for_session(session)
    step_registry = getattr(protocol, "step_registry", None)
    if step_registry is None:
        raise ValueError("Protocol does not define a step registry.")

    # A retried wait check must not submit inputs to the form that follows it.
    if session.status != "in_progress" or (
        expected_step_id is not None and session.step_id != expected_step_id
    ):
        step = get_session_step(step_registry, session)
        return {"session": to_builtins(session), "step": to_builtins(step)}

    def clean_aborted_step(advanced: CalibrationSession, aborted: CalibrationSession) -> CalibrationSession:
        try:
            protocol.on_session_abort(advanced, executor=execute_calibration_action)
        except Exception as exc:
            logger.exception("Calibration abort cleanup failed for session %s", session_id)
            return finish_calibration_cleanup(aborted, error=str(exc))
        return load_calibration_session(session_id) or aborted

    advanced = advance_session(step_registry, session, inputs, executor=execute_calibration_action)
    session = save_calibration_step(advanced)
    if session.status == "aborted":
        session = clean_aborted_step(advanced, session)

    step = get_session_step(step_registry, session)
    return {"session": to_builtins(session), "step": to_builtins(step) if step is not None else None}


def require_export_disk_space(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(output_dir).free

    if free_bytes < MINIMUM_EXPORT_FREE_BYTES:
        free_mb = free_bytes // (1024 * 1024)
        required_mb = MINIMUM_EXPORT_FREE_BYTES // (1024 * 1024)
        raise OSError(
            f"Not enough free space to export datasets. {required_mb} MB required, {free_mb} MB available."
        )


@huey.task()
@huey.lock_task("export-data-lock")
def export_experiment_data_task(
    experiment: str,
    dataset_names: list[str],
    output: str,
    start_time: str | None = None,
    end_time: str | None = None,
    partition_by_unit: bool = False,
) -> dict[str, bool | str]:
    from pioreactor.actions.leader.export_experiment_data import cleanup_stale_export_artifacts
    from pioreactor.actions.leader.export_experiment_data import export_experiment_data

    logger.debug(
        "Exporting experiment data. Parameters: %s",
        json.dumps(
            {
                "experiment": experiment,
                "dataset_names": dataset_names,
                "output": output,
                "start_time": start_time,
                "end_time": end_time,
                "partition_by_unit": partition_by_unit,
            },
            separators=(",", ":"),
        ),
    )
    try:
        if not output:
            raise ValueError("Missing output")
        if not output.endswith(".zip"):
            raise ValueError("output should end with .zip")
        if not dataset_names:
            raise ValueError("At least one dataset name must be provided.")

        output_path = Path(output)
        cleanup_stale_export_artifacts(output_path.parent, logger)
        require_export_disk_space(output_path.parent)
        export_experiment_data(
            experiment,
            dataset_names,
            output,
            start_time=start_time,
            end_time=end_time,
            partition_by_unit=partition_by_unit,
        )
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
        logger.error(f"Exporting experiment data failed: {error}", exc_info=True)
        raise

    return {"result": True, "filename": output_path.name, "msg": "Finished"}


@huey.task()
@huey.lock_task("usb-lock")
def mount_usb_task(device: str | None = None) -> dict[str, Any]:
    partition = usb_utils.choose_usb_partition(device)
    logger.debug(f"Mounting USB {_format_usb_partition_for_log(partition)}.")
    mountpoint = usb_utils.mount_usb_partition(partition)
    logger.debug(f"Mounted USB {_format_usb_partition_for_log(partition)} at {mountpoint}.")
    return {
        "result": True,
        "device": partition.device,
        "display_name": partition.display_name,
        "mountpoint": str(mountpoint),
        "msg": "Mounted",
    }


@huey.task()
@huey.lock_task("usb-lock")
def eject_usb_task(device: str | None = None) -> dict[str, Any]:
    partition = usb_utils.choose_usb_partition(device, require_mounted=True)
    display_name = partition.display_name
    logger.debug(f"Ejecting USB {_format_usb_partition_for_log(partition)}.")
    usb_utils.eject_usb_partition(partition)
    logger.debug(f"Ejected USB {_format_usb_partition_for_log(partition)}.")
    return {
        "result": True,
        "device": partition.device,
        "display_name": display_name,
        "msg": "Ejected",
    }


@huey.task()
@huey.lock_task("export-data-lock")
@huey.lock_task("usb-lock")
def export_experiment_data_to_usb_task(
    experiment: str,
    dataset_names: list[str],
    filename: str,
    start_time: str | None = None,
    end_time: str | None = None,
    partition_by_unit: bool = False,
) -> dict[str, bool | str]:
    from pioreactor.actions.leader.export_experiment_data import cleanup_stale_export_artifacts
    from pioreactor.actions.leader.export_experiment_data import export_experiment_data

    if not filename:
        raise ValueError("Missing filename.")
    if Path(filename).name != filename:
        raise ValueError("filename must not include directories.")
    if not filename.endswith(".zip"):
        raise ValueError("filename should end with .zip")
    if not dataset_names:
        raise ValueError("At least one dataset name must be provided.")

    output_dir = usb_utils.get_usb_export_directory()
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / filename
    logger.debug(f"Exporting experiment data to USB {output_dir}.")

    try:
        cleanup_stale_export_artifacts(output_dir, logger)
        export_experiment_data(
            experiment,
            dataset_names,
            output_path.as_posix(),
            start_time=start_time,
            end_time=end_time,
            partition_by_unit=partition_by_unit,
        )
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__
        logger.error(f"Exporting experiment data to USB {output_dir} failed: {error}", exc_info=True)
        raise

    return {
        "result": True,
        "filename": output_path.name,
        "path": output_path.as_posix(),
        "msg": "Finished",
    }


def clear_experiment_caches(experiment: str) -> None:
    with local_persistent_storage("bioreactor") as cache, cache.transaction():
        for variable in get_bioreactor_variable_definitions():
            del cache[(experiment, variable)]
    for name in ("od_blank", "od_normalization_mean", "ir_led_reference_normalization"):
        with local_persistent_storage(name) as cache:
            del cache[experiment]


def stop_experiment_jobs(experiment: str) -> None:
    # Run inline so the membership check and stop share the worker's leave lock.
    try:
        kill_jobs_task.call_local(experiment=experiment)
    except (OSError, sqlite3.Error) as error:
        logger.warning(f"Unable to stop jobs for experiment `{experiment}`: {error}")


def delete_local_experiment(
    experiment: str, created_at: str, *, is_leader: bool
) -> dict[str, int | float] | None:
    """Only a matching local run authorizes cleanup of state keyed by name alone."""
    if not experiment or experiment == whoami.UNIVERSAL_EXPERIMENT or any(c in experiment for c in "+#/"):
        raise ValueError("Expected a single named experiment for deletion.")
    if not is_leader and (not uses_local_mqtt_bridge() or not standalone_config_path().exists()):
        # Workers without replication still run jobs, but have no local run to delete.
        stop_experiment_jobs(experiment)
        return None

    unit = get_unit_name()
    topics = [f"pioreactor/{'+' if is_leader else unit}/{experiment}/#"]
    with closing(open_app_database_connection()) as conn, conn:
        if not conn.execute(
            "SELECT 1 FROM experiments WHERE experiment = ? AND created_at = ?", (experiment, created_at)
        ).fetchone():
            return None
        stop_experiment_jobs(experiment)
        if is_leader:
            # These retained topics live outside the experiment prefix. Capture
            # only current assignments before the foreign key cascade removes them.
            topics.extend(
                f"pioreactor/{assigned_unit}/$experiment/assignment"
                for (assigned_unit,) in conn.execute(
                    "SELECT pioreactor_unit FROM experiment_worker_assignments WHERE experiment = ?",
                    (experiment,),
                )
            )
        if not delete_experiment_records(conn, experiment, created_at):
            return None
        database_space = get_database_space_stats(conn)

    # These stores are independent of the app database. A failed cleanup must
    # not prevent the remaining stores or other units from getting their turn.
    try:
        clear_experiment_caches(experiment)
    except sqlite3.Error as error:
        logger.warning(f"Unable to clear caches for experiment `{experiment}`: {error}")
    try:
        delete_camera_stills_for_experiment(unit, experiment)
    except (OSError, sqlite3.Error, ValueError) as error:
        logger.warning(f"Unable to clear camera stills for experiment `{experiment}`: {error}")
    try:
        prune_retained_messages(topics)
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning(f"Unable to clear retained messages for experiment `{experiment}`: {error}")
    return database_space


@huey.task()
@huey.lock_task("delete-experiment-lock")
def delete_experiment_task(experiment: str, created_at: str, units: list[str]) -> dict[str, Any]:
    # Cleanup also clears the per-unit assignment topic after the DB commit.
    # A new assignment must not be published until that cleanup has finished.
    with local_file_lock("experiment-assignments.lock"):
        database_space = delete_local_experiment(experiment, created_at, is_leader=True)
    if database_space is None:
        raise ValueError(f"Experiment {experiment} not found.")

    # Commit first so a worker refreshing its assignments cannot fetch the deleted run again.
    leader = get_unit_name()
    endpoint = f"/unit_api/cluster/experiments/{quote(experiment, safe='')}"
    for unit in units:
        if unit == leader:
            continue
        try:
            request_unit_task("DELETE", unit, endpoint, json={"leader": leader, "created_at": created_at})
        except (HueyException, sqlite3.Error) as error:
            logger.warning(f"Unable to queue deletion of experiment `{experiment}` on `{unit}`: {error}")

    return {
        "result": True,
        "experiment": experiment,
        "database_space": database_space,
        "msg": "Deleted experiment",
    }


@huey.task(priority=100)
def kill_jobs_task(
    job_name: str | None = None,
    experiment: str | None = None,
    job_source: str | None = None,
    job_id: int | None = None,
    all_jobs: bool = False,
) -> bool:
    if not any((job_name, experiment, job_source, job_id, all_jobs)):
        logger.debug("No job filters provided for kill.")
        return False

    from pioreactor.utils.job_manager import JobManager

    # A stop failure raises, so the task result names the job that could not be stopped.
    with JobManager() as jm:
        count = jm.kill_jobs(
            all_jobs=all_jobs,
            job_name=job_name,
            experiment=experiment,
            job_source=job_source,
            job_id=job_id,
        )
    logger.debug(f"Requested stop for {count} job{'s' if count != 1 else ''}.")
    return True


@huey.task()
@huey.lock_task("plugins-lock")
def install_plugin_task(name: str, source: str | None = None, version: str | None = None) -> bool:
    from pioreactor.plugin_management.install_plugin import install_plugin

    logger.debug(f"Installing plugin `{get_package_plugin_display_name(name)}`.")
    try:
        install_plugin(name, source=source, version=version)
        return True
    except Exception as exc:
        logger.debug(str(exc))
        return False


@huey.task()
@huey.lock_task("plugins-lock")
@huey.lock_task("usb-lock")
def install_plugin_from_usb_task(filepath: str) -> bool:
    return _install_plugin_from_usb(filepath)


def _install_plugin_from_usb(filepath: str) -> bool:
    from pioreactor.plugin_management.install_plugin import install_plugin

    plugin_path = usb_utils.resolve_usb_plugin_artifact(filepath)
    display_name = get_plugin_artifact_display_name(plugin_path)
    logger.debug(f"Installing plugin `{display_name}` from USB.")
    try:
        if plugin_path.suffix == ".whl":
            plugin_name, _version = usb_utils.parse_wheel_name(plugin_path.name)
            install_plugin(plugin_name, source=plugin_path.as_posix())
        else:
            plugin_name = install_python_plugin_file(plugin_path)
        clear_plugin_cache()
        return True
    except Exception as exc:
        logger.debug(f"Installing plugin `{display_name}` from USB failed: {exc}")
        return False


def _install_plugin_from_leader_usb_on_worker(unit: pt.Unit, filepath: str) -> dict[str, Any]:
    plugin_path = usb_utils.resolve_usb_plugin_artifact(filepath)
    remote_source = f"/tmp/{plugin_path.name}"
    display_name = get_plugin_artifact_display_name(plugin_path)

    logger.debug(f"Copying plugin `{display_name}` from USB to `{unit}`.")
    cp_file_across_cluster(unit, plugin_path.as_posix(), remote_source, timeout=60)

    if plugin_path.suffix == ".whl":
        plugin_name, _version = usb_utils.parse_wheel_name(plugin_path.name)
        payload = {"args": [plugin_name], "options": {"source": remote_source}}
        install_endpoint = "/unit_api/plugins/install"
    else:
        plugin_name = plugin_path.stem
        payload = {"filename": plugin_path.name}
        install_endpoint = "/unit_api/plugins/install-python-file-from-leader-copy"

    logger.debug(f"Installing plugin `{display_name}` from USB on `{unit}`.")
    response = post_into_unit(unit, install_endpoint, json=payload, timeout=60)
    response.raise_for_status()

    return {
        "success": True,
        "unit": unit,
        "plugin": plugin_name,
        "source": remote_source,
        "install_response": response.json(),
    }


@huey.task()
@huey.lock_task("plugins-lock")
@huey.lock_task("usb-lock")
def install_plugin_from_leader_usb_across_units_task(
    units: list[str],
    filepath: str,
    leader: str,
) -> dict[str, Any]:
    if not units:
        return _reduce_multicast_results(units, False, [])

    # only for log messages; each unit validates the path itself, so don't fail the whole task here.
    display_name = get_plugin_artifact_display_name(Path(filepath))
    ordered_results: list[Any] = []
    for unit in units:
        try:
            if unit == leader:
                ordered_results.append(_install_plugin_from_usb(filepath))
            else:
                ordered_results.append(_install_plugin_from_leader_usb_on_worker(unit, filepath))
        except Exception as exc:
            logger.debug(
                f"Installing plugin `{display_name}` from USB on `{unit}` failed: {exc}", exc_info=True
            )
            ordered_results.append(exc)

    return _reduce_multicast_results(units, False, ordered_results)


def install_plugin_from_leader_usb_across_units(units: list[str], filepath: str, leader: str) -> Any:
    return install_plugin_from_leader_usb_across_units_task(units, filepath, leader)


@huey.task()
@huey.lock_task("plugins-lock")
def install_python_plugin_file_from_leader_copy_task(filename: str) -> bool:
    filename = Path(filename).name
    if not usb_utils.is_valid_python_plugin_filename(filename):
        return False

    plugin_path = Path("/tmp") / filename
    if not plugin_path.exists() or not plugin_path.is_file():
        return False

    try:
        install_python_plugin_file(plugin_path)
        clear_plugin_cache()
        return True
    except Exception as exc:
        logger.debug(
            f"Installing plugin `{get_python_plugin_file_display_name(plugin_path)}` from USB failed: {exc}"
        )
        return False


def install_python_plugin_file(source: Path) -> str:
    plugin_dir = get_dot_pioreactor_path() / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / source.name
    shutil.copy2(source, target)
    return source.stem


def clear_plugin_cache() -> None:
    cache_clear = getattr(get_plugins, "cache_clear", None)
    if cache_clear is not None:
        cache_clear()


@huey.task()
@huey.lock_task("plugins-lock")
def uninstall_plugin_task(name: str) -> bool:
    from pioreactor.plugin_management.uninstall_plugin import uninstall_plugin

    logger.debug(f"Uninstalling plugin `{get_plugin_display_name(name)}`.")
    try:
        uninstall_plugin(name)
        return True
    except Exception as exc:
        logger.debug(str(exc))
        return False


@huey.task()
@huey.lock_task("clock-lock")
def update_clock(new_time: str) -> bool:
    # iso8601 format
    if whoami.is_testing_env():
        return True
    r = run(["sudo", "date", "-s", new_time])
    if r.returncode != 0:
        raise RuntimeError(f"Could not set the system clock (date exited with code {r.returncode}).")
    # Persist the corrected time immediately instead of waiting for the periodic
    # fake-hwclock save timer (up to ~15 min). Without an RTC, fake-hwclock is the
    # only thing that carries the clock across a power cycle; if the unit reboots
    # before the timer fires, the just-set time is lost and the clock reverts to a
    # stale value. Non-fatal if the save unit is unavailable.
    run(["sudo", "systemctl", "start", "fake-hwclock-save.service"])
    return True


@huey.task()
@huey.lock_task("clock-lock")
def sync_clock() -> bool:
    if whoami.is_testing_env():
        return True
    check_call(["sudo", "systemctl", "stop", "chrony"])
    try:
        check_call(["sudo", "chronyd", "-q"])
    finally:
        check_call(["sudo", "systemctl", "start", "chrony"])
    return True


@huey.task()
@huey.lock_task("import-dot-pioreactor-lock")
def import_dot_pioreactor_archive(uploaded_zip_path: str) -> bool:
    hostname = get_unit_name()
    archive_path = Path(uploaded_zip_path)
    base_dir = get_dot_pioreactor_path().resolve()
    extraction_root = Path(mkdtemp(prefix="dot_pioreactor_import_"))
    backup_dir = Path(os.environ["TMPDIR"]) / f"{hostname}_dot_pioreactor_backup_{current_utc_timestamp()}"

    def log(level: str, message: str) -> None:
        getattr(logger, level.lower())(message)

    def restore_from_backup() -> None:
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            if backup_dir.exists():
                for item in backup_dir.iterdir():
                    shutil.move(str(item), base_dir / item.name)
            log("info", "Restored DOT_PIOREACTOR contents from backup.")
        except Exception as exc:  # pragma: no cover - best-effort logging
            log("error", f"Failed to restore DOT_PIOREACTOR from backup: {exc}")
            raise

    if whoami.is_testing_env():
        log("debug", "Testing environment detected, skipping import.")
        return True

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(extraction_root)
        log("debug", f"Extracted archive into {extraction_root}")
    except zipfile.BadZipFile:
        log("error", "Uploaded file is not a valid zip archive")
        raise
    except Exception as e:
        log("error", str(e))
        raise

    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
        if base_dir.exists():
            for item in base_dir.iterdir():
                shutil.move(str(item), backup_dir / item.name)
        log("debug", f"Backup completed at {backup_dir}")
    except Exception as exc:
        log("error", f"Failed to backup existing DOT_PIOREACTOR: {exc}")
        raise RuntimeError("Failed to backup existing DOT_PIOREACTOR") from exc

    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        for item in extraction_root.iterdir():
            shutil.move(str(item), base_dir / item.name)

        # hardcode a change =(
        config_path = base_dir / "config.ini"
        if config_path.exists():
            cfg = configparser.ConfigParser()
            cfg.read(config_path)
            cfg.setdefault("storage", {})
            cfg["storage"]["temporary_cache"] = str(
                get_run_pioreactor_path() / "cache" / "local_intermittent_pioreactor_metadata.sqlite"
            )
            with config_path.open("w") as fh:
                cfg.write(fh, space_around_delimiters=False)

        for required_dirs in ["ui", "hardware"]:
            required_dir_path = base_dir / required_dirs
            if not required_dir_path.exists():
                backup_required_dir_path = backup_dir / required_dirs
                if backup_required_dir_path.exists():
                    shutil.move(str(backup_required_dir_path), required_dir_path)
                    log("debug", f"{required_dirs} directory missing from import; restored from backup")
                else:
                    log(
                        "error",
                        f"{required_dirs} directory missing from import and no backup copy is available",
                    )

        log("debug", "DOT_PIOREACTOR contents moved into place")
    except Exception as exc:
        log("error", f"Failed to write new DOT_PIOREACTOR contents: {exc}")
        try:
            restore_from_backup()
        except Exception:
            pass
        raise RuntimeError("Failed to write new DOT_PIOREACTOR contents") from exc

    _apply_ownership(base_dir, "pioreactor", "www-data")
    reboot(wait=2)
    log("debug", "Reboot task enqueued.")
    log("info", "Import finished successfully.")
    return True


@huey.task()
@huey.rate_limit("update-app", limit=1, per=10, retry=False)
@huey.lock_task("update-lock")
def pio_update_app(*args: str, env: dict[str, str] | None = None) -> bool:
    env = filter_to_allowed_env(env or {})
    # Launch via systemd-run so the update continues even if the Huey service restarts (separate cgroup).
    unit_name = f"pio-update-{get_unit_name()}-{uuid4().hex}"
    systemd_run_command = [
        "sudo",
        "systemd-run",
        f"--unit={unit_name}",
        "--collect",
        "--property=User=pioreactor",
        "--property=WorkingDirectory=/home/pioreactor",
        "--property=EnvironmentFile=/etc/pioreactor.env",
    ]
    for key, value in sorted(env.items()):
        systemd_run_command.append(f"--setenv={key}={value}")
    systemd_run_command += [PIO_EXECUTABLE, "update", "app", *args]

    logger.debug(f"Executing `{join(systemd_run_command)}`")
    result = run(systemd_run_command)
    return result.returncode == 0


@huey.task()
def rm(path: str) -> bool:
    """
    Delete a validated path.

    This is a low-level sink. Callers must first constrain the path to the
    intended root; this task deliberately does not infer containment.
    """
    logger.debug(f"Deleting {path}.")
    if whoami.is_testing_env():
        return True
    result = run(["rm", path])
    return result.returncode == 0


@huey.task()
@huey.rate_limit("power-actions", limit=1, per=15, retry=False)
@huey.lock_task("power-lock")
def shutdown() -> bool:
    logger.debug("Shutting down now")
    if whoami.is_testing_env():
        return True
    result = run(["sudo", "shutdown", "-h", "now"])
    return result.returncode == 0


@huey.task()
@huey.rate_limit("power-actions", limit=1, per=15, retry=False)
@huey.lock_task("power-lock")
def reboot(wait: int = 0) -> bool:
    sleep(wait)
    logger.debug("Rebooting now")
    if whoami.is_testing_env():
        return True
    result = run(["sudo", "reboot"])
    return result.returncode == 0


@huey.task()
def delete_experiment_replica(experiment: str, created_at: str, leader: str) -> bool:
    with local_file_lock("worker-experiments.lock"):
        if not leader or leader == get_unit_name() or configured_leader() != leader:
            return False
        return delete_local_experiment(experiment, created_at, is_leader=False) is not None


@periodic_task(crontab(minute="*/5"))
def reconcile_experiments() -> None:
    sync_experiments.call_local(periodic=True)


@huey.task()
def sync_experiments(*, periodic: bool = False) -> bool:
    """Refresh on a leader notification and recover missed changes after reconnect."""
    if not uses_local_mqtt_bridge() or not standalone_config_path().exists():
        return False

    unit = get_unit_name()
    leader = get_leader_hostname()
    # Serialize the read as well as the write so an older response cannot win.
    with local_file_lock("worker-experiments.lock"):
        if configured_leader() != leader:
            return False
        try:
            response = get_from_leader(f"/api/workers/{quote(unit, safe='')}/experiment_history", timeout=3)
            response.raise_for_status()
        except HTTPException as error:
            logger.debug(f"Keeping local experiment assignments while sync is unavailable: {error}")
            return False
        history = json_decode(response.content, type=WorkerHistory)
        if history.leader != leader or history.pioreactor_unit != unit:
            raise ValueError("Experiment history belongs to a different leader or worker.")
        conflicts = apply_history(history)
        log_conflict = logger.debug if periodic else logger.warning
        for experiment in conflicts:
            log_conflict(
                f"Experiment `{experiment}` has a different local creation time. "
                "Keeping local metadata. Exports may mix readings from both experiments."
            )
        return not conflicts


@huey.task()
def leave_cluster_and_reboot(stop_activities: bool) -> bool:
    from pioreactor.cluster_membership import leave_cluster

    if not leave_cluster(stop_activities=stop_activities):
        return False
    logger.info(f"{get_unit_name()} left the cluster.")
    return reboot.call_local()


@huey.task()
@huey.rate_limit("web-restart", limit=1, per=15, retry=False)
@huey.lock_task("web-restart-lock")
def restart_pioreactor_web_target() -> bool:
    logger.debug("Restarting pioreactor-web.target")
    if whoami.is_testing_env():
        return True
    result = run(["sudo", "systemctl", "restart", "pioreactor-web.target"])
    return result.returncode == 0


@huey.task()
@huey.lock_task("repair-system-lock")
def repair_system() -> dict[str, Any]:
    logger.debug("Repairing system permissions and checking status")
    repair_result = run(
        [PIO_EXECUTABLE, "repair"],
        capture_output=True,
        text=True,
    )
    status_result = run(
        [PIO_EXECUTABLE, "status", "--json"],
        capture_output=True,
        text=True,
    )

    if repair_result.returncode != 0:
        logger.warning(
            "System repair command failed with return code %s. stdout: %s stderr: %s",
            repair_result.returncode,
            (repair_result.stdout or "").strip()[:2000],
            (repair_result.stderr or "").strip()[:2000],
        )

    if status_result.returncode != 0:
        logger.warning(
            "System status check after repair failed with return code %s. stdout: %s stderr: %s",
            status_result.returncode,
            (status_result.stdout or "").strip()[:2000],
            (status_result.stderr or "").strip()[:2000],
        )

    if status_result.returncode == 0 and repair_result.returncode == 0:
        logger.debug(
            "Repair task finished successfully. %s",
            (status_result.stdout or "").strip()[:2000],
        )
    return {
        "success": repair_result.returncode == 0 and status_result.returncode == 0,
        "repair": {
            "returncode": repair_result.returncode,
            "stdout": repair_result.stdout,
            "stderr": repair_result.stderr,
        },
        "status": {
            "returncode": status_result.returncode,
            "stdout": status_result.stdout,
            "stderr": status_result.stderr,
            "payload": json.loads(status_result.stdout),
        },
    }


@huey.task()
def pios(*args: str, env: dict[str, str] | None = None) -> bool:
    env = filter_to_allowed_env(env or {})
    logger.debug(f'Executing `{join(("pios",) + args + ("-y",))}`, {env=}')
    result = run(
        (PIOS_EXECUTABLE,) + args + ("-y",),
        env=env,
    )
    return result.returncode == 0


@huey.task()
def save_file(path: str, content: str) -> bool:
    """
    Write to a validated path.

    This is a low-level sink. Callers must first constrain the path to the
    intended root and validate filename components where user input is involved.
    """
    try:
        with open(path, "w") as f:
            f.write(content)
        return True
    except Exception as e:
        logger.debug(e)
        return False


@huey.task()
@huey.rate_limit("config-sync", limit=1, per=10, retry=False)
@huey.lock_task("config-sync-lock")
def write_config_and_sync(
    config_path: str, text: str, units: str, flags: tuple[str, ...] = (), env: dict[str, str] | None = None
) -> tuple[bool, str]:
    env = filter_to_allowed_env(env or {})
    try:
        with open(config_path, "w") as f:
            f.write(text)

        logger.debug(
            f'Executing `{join((PIOS_EXECUTABLE, "sync-configs", "--units", units) + flags)}`, {env=}'
        )

        run(
            (PIOS_EXECUTABLE, "sync-configs", "--units", units) + flags,
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return (True, "")

    except Exception as e:
        logger.debug(str(e))
        return (False, "Could not sync configs to all Pioreactors.")


def _reduce_multicast_results(
    units: list[str],
    sort_results: bool,
    ordered_results: list[Any],
) -> dict[str, Any]:
    results_by_unit: dict[str, Any] = {}

    for unit, result in zip(units, ordered_results):
        # Chord callbacks receive Error/SKIPPED; individual result reads below
        # can still produce exceptions or None when a fanout times out.
        if isinstance(result, Error):
            results_by_unit[unit] = unknown_operation_result(
                fanout_failure(
                    unit,
                    "task_exception",
                    result.metadata["error"],
                    retryable=False,
                )
            )
            continue

        if result is SKIPPED:
            results_by_unit[unit] = fanout_failure(
                unit,
                "task_skipped",
                "Task was skipped.",
                retryable=False,
            )
            continue

        if isinstance(result, Exception):
            results_by_unit[unit] = unknown_operation_result(
                fanout_failure(
                    unit,
                    "task_exception",
                    str(result) or result.__class__.__name__,
                    retryable=False,
                )
            )
            continue

        if result is None:
            results_by_unit[unit] = unknown_operation_result(
                fanout_failure(
                    unit,
                    "missing_result",
                    "No result returned for unit.",
                    retryable=False,
                )
            )
            continue

        if isinstance(result, tuple) and len(result) == 2:
            _, result = result

        if fanout_result_succeeded(result) or fanout_result_failed(result):
            results_by_unit[unit] = result
        else:
            results_by_unit[unit] = fanout_success(unit, result)

    if sort_results:
        return dict(sorted(results_by_unit.items()))

    return results_by_unit


@huey.task(priority=10)
def reduce_multicast_results(
    units: list[str],
    sort_results: bool,
    ordered_results: list[Any],
    *,
    child_task_ids: list[str],
) -> dict[str, Any]:
    reduced_results = _reduce_multicast_results(units, sort_results, ordered_results)

    for task_id in child_task_ids:
        huey.storage.delete_data(task_id)

    return reduced_results


def _enqueue_multicast_chord(task_signatures: list[Any], units: list[str], sort_results: bool) -> Any:
    return huey.enqueue(
        huey_chord(
            task_signatures,
            reduce_multicast_results.s(
                units,
                sort_results,
                child_task_ids=[task_signature.id for task_signature in task_signatures],
            ),
        )
    )


def clear_multicast_get_cache(cache_namespace: str, endpoint: str, units: list[str]) -> None:
    # Keep this import lazy so plugins can import the calibration action registry without importing web.app.
    from pioreactor.web import cache

    cache.clear_multicast_get_cache(cache_namespace, endpoint, units)


def _summarize_unit_api_error(response: Response | None) -> str:
    payload = decode_unit_api_error_payload(response)
    if payload is None:
        return ""

    details: list[str] = []

    if payload.error.strip():
        details.append(f"error={payload.error.strip()!r}")

    if payload.cause is not None and payload.cause.strip():
        details.append(f"cause={payload.cause.strip()!r}")

    if payload.remediation is not None and payload.remediation.strip():
        details.append(f"remediation={payload.remediation.strip()!r}")

    if not details:
        return ""

    return f" Response details: {', '.join(details)}."


def _response_body_for_logging(response: Response | None) -> str:
    if response is None:
        return "<no response body>"

    try:
        return response.body.decode()
    except UnicodeDecodeError:
        return repr(response.body)


def _send_to_unit(
    method: UnitApiMethod,
    unit: str,
    endpoint: str,
    *,
    address: str,
    json: dict[str, Any] | None,
    params: dict[str, Any] | None,
    timeout: float,
) -> Response:
    if method == "GET":
        return get_from_unit(unit, endpoint, address=address, json=json, params=params, timeout=timeout)
    elif method == "POST":
        return post_into_unit(unit, endpoint, json=json, params=params, address=address, timeout=timeout)
    elif method == "PATCH":
        return patch_into_unit(unit, endpoint, json=json, params=params, address=address, timeout=timeout)
    else:
        return delete_from_unit(unit, endpoint, address=address, json=json, params=params, timeout=timeout)


def _request_unit(
    method: UnitApiMethod,
    unit: str,
    endpoint: str,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 5.0,
    return_raw: bool = False,
    max_attempts: int | None = None,
) -> tuple[str, Any]:
    """
    Send one request to a unit's /unit_api and wrap the outcome in a fanout envelope. A 202 delayed task result is
    polled until it finishes or `timeout` seconds of polling have passed.
    """
    r: Response | None = None
    address: str | None = None
    try:
        address = resolve_to_address(unit)
        # A mutation is accepted quickly (usually as a delayed task), so only a GET waits the full timeout up front.
        r = _send_to_unit(
            method,
            unit,
            endpoint,
            address=address,
            json=json,
            params=params,
            timeout=timeout if method == "GET" else 2.0,
        )
        r.raise_for_status()

        if return_raw:
            # return_raw places the HTTP response body in the fanout envelope's value.
            # Callers that need bytes unwrap at the route edge after checking ok.
            return unit, fanout_success(unit, r.content or None)

        if not r.content:
            return unit, fanout_success(unit, None)

        return _process_delayed_json_response(
            unit,
            address,
            r,
            max_attempts=max_attempts,
            timeout=timeout,
        )

    except (HTTPErrorStatus, HTTPException) as e:
        logger.debug(
            f"Could not {method} `{unit}`'s {address=}, {endpoint=}, sent {json=} and returned {e}."
            f"{_summarize_unit_api_error(r)}"
        )
        message = f"Could not {method} {unit}'s {endpoint}."
        if r is None:
            message = _unit_connection_message(address, e, message)
        failure = _fanout_failure_from_response(
            unit,
            r,
            fallback_kind="http_error" if r is not None else "connection_error",
            fallback_message=message,
            retryable=method == "GET" and (r is None or r.status_code >= 500),
        )
        if method != "GET" and (r is None or r.status_code >= 500):
            failure = unknown_operation_result(failure)
        return unit, failure
    except DecodeError:
        logger.debug(
            f"Could not decode response from `{unit}`'s {endpoint=}, sent {json=} and returned {_response_body_for_logging(r)}."
        )
        failure = fanout_failure(
            unit,
            "decode_error",
            f"Could not decode response from {unit}'s {endpoint}.",
            retryable=False,
            status_code=r.status_code if r is not None else None,
        )
        return unit, unknown_operation_result(failure) if method != "GET" else failure


@huey.task(priority=10)
def request_unit_task(
    method: UnitApiMethod,
    unit: str,
    endpoint: str,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 30.0,
    return_raw: bool = False,
) -> tuple[str, Any]:
    return _request_unit(
        method, unit, endpoint, json=json, params=params, timeout=timeout, return_raw=return_raw
    )


def _multicast_signatures(
    method: UnitApiMethod,
    endpoint: str,
    units: list[str],
    json: dict[str, Any] | list[dict[str, Any] | None] | None,
    params: dict[str, Any] | list[dict[str, Any] | None] | None,
    timeout: float | None,
    return_raw: bool,
) -> list[Any]:
    assert endpoint.startswith("/unit_api")
    if timeout is None:
        timeout = 5.0 if method == "GET" else 30.0
    jsons = json if isinstance(json, list) else [json] * len(units)
    params_per_unit = params if isinstance(params, list) else [params] * len(units)
    # PATCHes (job setting changes) jump ahead of queued reads and other mutations.
    priority = 50 if method == "PATCH" else None
    return [
        request_unit_task.s(
            method, unit, endpoint, unit_json, unit_params, timeout, return_raw, priority=priority
        )
        for unit, unit_json, unit_params in zip(units, jsons, params_per_unit)
    ]


def multicast(
    method: UnitApiMethod,
    endpoint: str,
    units: list[str],
    json: dict[str, Any] | list[dict[str, Any] | None] | None = None,
    params: dict[str, Any] | list[dict[str, Any] | None] | None = None,
    timeout: float | None = None,
    return_raw: bool = False,
) -> Any:
    """
    Send a request to each unit's /unit_api in parallel. json and params can be one value for every unit, or a
    list with one entry per unit. The Huey result maps each unit to a fanout envelope; GET results are sorted by unit.

    timeout defaults to 5s for GET and 30s for mutations, which may wait on a delayed task result.
    """
    sort_results = method == "GET"

    if not units:
        return reduce_multicast_results(units, sort_results, [], child_task_ids=[])

    return _enqueue_multicast_chord(
        _multicast_signatures(method, endpoint, units, json, params, timeout, return_raw),
        units,
        sort_results,
    )


def _multicast_get_uncached(
    endpoint: str,
    units: list[str],
    json: dict[str, Any] | list[dict[str, Any] | None] | None = None,
    timeout: float = 5.0,
    return_raw: bool = False,
) -> dict[str, Any]:
    if not units:
        return {}

    result = _enqueue_multicast_chord(
        _multicast_signatures("GET", endpoint, units, json, None, timeout, return_raw),
        units,
        True,
    )
    try:
        # Give the aggregate Huey result a small amount of headroom beyond the per-unit
        # request timeout so offline workers can resolve to `None` instead of turning
        # the whole fanout into a ResultTimeout.
        # A request is waiting on this, so recheck every 20 ms: Huey's default first sleeps 50 ms
        # and then backs off, which adds up to ~50 ms to a fanout that takes ~30 ms.
        return result.get(blocking=True, timeout=timeout + 1.0, max_delay=0.02)
    except ResultTimeout:
        ordered_results: list[Any] = []
        for child_result in result.results:
            try:
                ordered_results.append(child_result.get(blocking=False, preserve=True))
            except Exception as exc:
                ordered_results.append(exc)

        return _reduce_multicast_results(units, True, ordered_results)


def finished_task_result(value: Any) -> "huey_api.Result[Any]":
    """Store a value that is already known as a finished task's result, so routes keep the task contract."""
    result: "huey_api.Result[Any]" = huey_api.Result(huey, huey_api.Task())
    huey.put_result(result.id, value)
    return result


@huey.task(priority=10)
def reduce_and_cache_multicast_get_results(
    units: list[str],
    ordered_results: list[Any],
    *,
    child_task_ids: list[str],
    cache_namespace: str,
    endpoint: str,
    cached_results: dict[str, Any],
) -> dict[str, Any]:
    # Keep this import lazy so plugins can import the calibration action registry without importing web.app.
    from pioreactor.web import cache

    fetched_results = reduce_multicast_results.call_local(
        units, True, ordered_results, child_task_ids=child_task_ids
    )
    return cache.merge_and_cache_fetched_results(cache_namespace, endpoint, cached_results, fetched_results)


def multicast_get_and_cache(
    cache_namespace: str,
    endpoint: str,
    units: list[str],
    cached_results: dict[str, Any],
    timeout: float = 5.0,
) -> Any:
    assert endpoint.startswith("/unit_api")
    assert units

    task_signatures = _multicast_signatures("GET", endpoint, units, None, None, timeout, False)
    return huey.enqueue(
        huey_chord(
            task_signatures,
            reduce_and_cache_multicast_get_results.s(
                units,
                child_task_ids=[task_signature.id for task_signature in task_signatures],
                cache_namespace=cache_namespace,
                endpoint=endpoint,
                cached_results=cached_results,
            ),
        )
    )


@huey.task()
def change_pump(action: str, pump_id: str, values: dict[str, str | None]) -> str:
    from pioreactor.pump_registry import update_registry

    try:
        update_registry(action, pump_id, values)
    except ValueError as error:
        return str(error)
    return ""
