# -*- coding: utf-8 -*-
import ast
import configparser
import json
import os
import shutil
import zipfile
from functools import wraps
from io import BytesIO
from pathlib import Path
from subprocess import run
from tempfile import NamedTemporaryFile
from typing import Any
from typing import Callable
from typing import cast
from typing import NoReturn
from typing import SupportsFloat

from click import BadParameter
from flask import after_this_request
from flask import Blueprint
from flask import jsonify
from flask import request
from flask import Response
from flask import send_file
from flask.typing import ResponseReturnValue
from huey.exceptions import HueyException
from huey.exceptions import TaskException
from msgspec import to_builtins
from msgspec.yaml import decode as yaml_decode
from pioreactor import exc
from pioreactor import structs
from pioreactor import whoami
from pioreactor.actions.led_intensity import read_led_intensities
from pioreactor.background_jobs.base import format_with_optional_units
from pioreactor.bioreactor import get_all_bioreactor_values
from pioreactor.bioreactor import get_bioreactor_value
from pioreactor.bioreactor import publish_bioreactor_value
from pioreactor.bioreactor import set_bioreactor_values
from pioreactor.calibrations import CALIBRATION_PATH
from pioreactor.calibrations.registry import get_calibration_protocols as get_calibration_protocols_registry
from pioreactor.camera import camera_auto_capture_is_enabled
from pioreactor.camera import camera_focus_preview_path
from pioreactor.camera import CAMERA_STILL_CONTENT_TYPE
from pioreactor.camera import camera_still_filename
from pioreactor.camera import camera_still_image_path
from pioreactor.camera import CAMERA_STILLS_RELATIVE_DIR
from pioreactor.camera import camera_storage_name_is_safe
from pioreactor.camera import CameraStillAlreadyExistsError
from pioreactor.camera import delete_camera_still
from pioreactor.camera import delete_camera_stills_for_experiment
from pioreactor.camera import list_camera_still_metadata
from pioreactor.camera import load_camera_still_metadata
from pioreactor.camera import load_latest_camera_still_metadata
from pioreactor.camera import rename_camera_still
from pioreactor.camera import set_camera_auto_capture_enabled
from pioreactor.cli.pio import validate_git_ref
from pioreactor.cli.pio import validate_git_sha
from pioreactor.cli.pio import validate_github_repo
from pioreactor.cluster_membership import check_can_leave
from pioreactor.config import build_config
from pioreactor.config import ConfigParserMod
from pioreactor.config import get_leader_address
from pioreactor.config import get_leader_hostname
from pioreactor.config import normalize_ini_text
from pioreactor.estimators import ESTIMATOR_PATH
from pioreactor.hardware import get_pwm_to_pin_map
from pioreactor.logging import create_logger
from pioreactor.models import get_registered_models
from pioreactor.paths import get_dot_pioreactor_path
from pioreactor.pubsub import create_client
from pioreactor.pubsub import TARGET_UNIT_HEADER
from pioreactor.pump_registry import calibration_device_info
from pioreactor.pump_registry import device_label
from pioreactor.structs import CalibrationBase
from pioreactor.structs import subclass_union
from pioreactor.unit_active import is_locally_active
from pioreactor.unit_active import save_local_active
from pioreactor.unit_model import get_local_model
from pioreactor.unit_model import save_local_model
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils import usb as usb_utils
from pioreactor.utils.clock import is_clock_synchronized
from pioreactor.utils.networking import get_ip
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.version import __version__
from pioreactor.web import tasks
from pioreactor.web.app import get_all_workers
from pioreactor.web.app import HOSTNAME
from pioreactor.web.app import logger
from pioreactor.web.app import publish_to_error_log
from pioreactor.web.app import publish_to_log
from pioreactor.web.app import query_temp_local_metadata_db
from pioreactor.web.config import huey
from pioreactor.web.config_secrets import CONFIG_FILENAMES
from pioreactor.web.config_secrets import redact_config
from pioreactor.web.config_secrets import restore_config
from pioreactor.web.plugin_registry import registered_unit_api_routes
from pioreactor.web.unit_calibration_sessions_api import register_calibration_session_routes
from pioreactor.web.utils import abort_with
from pioreactor.web.utils import attach_cache_control
from pioreactor.web.utils import create_task_response
from pioreactor.web.utils import decode_request_body
from pioreactor.web.utils import DelayedResponseReturnValue
from pioreactor.web.utils import is_rate_limited
from pioreactor.web.utils import is_valid_unix_filename
from pioreactor.web.utils import load_automation_descriptors
from pioreactor.web.utils import load_background_job_descriptors
from pioreactor.web.utils import load_settings_collection_descriptors
from pioreactor.web.utils import read_requested_clock_time
from pioreactor.web.utils import wait_for_bool_task_result
from werkzeug.exceptions import HTTPException

AllCalibrations = subclass_union(CalibrationBase)
AllEstimators = subclass_union(structs.EstimatorBase)

unit_api_bp = Blueprint("unit_api", __name__, url_prefix="/unit_api")


@unit_api_bp.before_request
def check_mutation_target() -> None:
    """Reject misaddressed commands before handlers perform or queue any side effects."""
    if request.method not in {"POST", "PATCH", "PUT", "DELETE"}:
        return

    expected_hostname = request.headers.get(TARGET_UNIT_HEADER)
    # Direct API clients may omit the header; cluster callers use the pubsub *_unit helpers, which send it.
    if expected_hostname is not None and expected_hostname != HOSTNAME:
        abort_with(
            409,
            "Worker hostname mismatch",
            cause=f"This unit is {HOSTNAME}, not {expected_hostname!r}.",
            remediation="Check the worker address in the leader's cluster configuration.",
        )


# Register calibration session routes here to keep unit_api_bp ownership in this module.
register_calibration_session_routes(unit_api_bp)


def _validate_storage_path_component(value: str, field: str) -> None:
    # Current invariant: calibration and estimator path values are valid single
    # filename components before any filesystem path is constructed.
    if not value or not is_valid_unix_filename(value):
        readable_field = field.replace("_", " ")
        abort_with(
            400,
            description=f"Missing or invalid '{field}'.",
            cause=f"{readable_field.capitalize()} is missing or contains invalid characters.",
            remediation=(
                f"Provide a valid {field} using letters, digits, spaces, dots, dashes, or underscores."
            ),
        )


@unit_api_bp.route("/usb", methods=["GET"])
def get_usb_status() -> ResponseReturnValue:
    return jsonify(usb_utils.get_usb_status().as_dict())


@unit_api_bp.route("/usb/mount", methods=["POST"])
def mount_usb() -> DelayedResponseReturnValue:
    body = decode_request_body(structs.UsbDeviceRequest) if request.data else structs.UsbDeviceRequest()
    task = tasks.mount_usb_task(body.device)
    return create_task_response(task)


@unit_api_bp.route("/usb/eject", methods=["POST"])
def eject_usb() -> DelayedResponseReturnValue:
    body = decode_request_body(structs.UsbDeviceRequest) if request.data else structs.UsbDeviceRequest()
    task = tasks.eject_usb_task(body.device)
    return create_task_response(task)


@unit_api_bp.route("/usb/artifacts", methods=["GET"])
def get_usb_artifacts() -> ResponseReturnValue:
    try:
        scan = usb_utils.scan_usb_mount(usb_utils.choose_usb_mountpoint())
    except (OSError, ValueError) as exc:
        abort_with(400, str(exc))

    return jsonify(scan.as_dict())


for rule, options, view_func in registered_unit_api_routes():
    unit_api_bp.add_url_rule(rule, view_func=view_func, **options)


# Basic health check for workers exposing only unit_api
@unit_api_bp.route("/health", methods=["GET"])
def health_check() -> ResponseReturnValue:
    payload = {
        "status": "ok",
        "pioreactor_unit": HOSTNAME,
        "utc_time": current_utc_timestamp(),
        # Only the leader serves /api, so other units' web UI redirects to this address.
        "leader_address": None if whoami.am_I_leader() else get_leader_address(),
        # Discovery uses these to skip units that are already in another cluster.
        "leader_hostname": get_leader_hostname(),
        "has_workers": whoami.am_I_leader() and any(worker != HOSTNAME for worker in get_all_workers()),
    }
    return attach_cache_control(jsonify(payload), max_age=0)


@unit_api_bp.route("/system/ipv4", methods=["GET"])
def get_system_ipv4() -> ResponseReturnValue:
    return attach_cache_control(jsonify({"ipv4_address": get_ip()}), max_age=0)


@unit_api_bp.route("/model", methods=["GET"])
def get_unit_model() -> ResponseReturnValue:
    model = get_local_model()
    if model is None:
        abort_with(404, "No model assigned to this unit.")
    model_name, model_version = model
    # The unit's registry is authoritative, so include its definition for the leader's mirror.
    definition = get_registered_models().get((model_name, model_version))
    return {
        **(to_builtins(definition) if definition is not None else {}),
        "model_name": model_name,
        "model_version": model_version,
    }, 200


@unit_api_bp.route("/model", methods=["PUT"])
def set_unit_model() -> ResponseReturnValue:
    body = decode_request_body(structs.ChangeWorkerModelRequest)
    try:
        save_local_model(body.model_name, body.model_version)
    except exc.UnknownModelAssignedError as error:
        abort_with(400, str(error))
    except RuntimeError as error:
        abort_with(409, str(error))
    tasks.check_model_hardware(body.model_name, body.model_version)
    publish_to_log(
        f"Set `{HOSTNAME}` to {body.model_name}, {body.model_version}.",
        task="worker_model",
        level="INFO",
    )
    return {"model_name": body.model_name, "model_version": body.model_version}, 200


@unit_api_bp.route("/active", methods=["GET"])
def get_unit_active() -> ResponseReturnValue:
    return {"is_active": int(is_locally_active())}, 200


@unit_api_bp.route("/active", methods=["PUT"])
def set_unit_active() -> ResponseReturnValue:
    body = decode_request_body(structs.ChangeWorkerStatusRequest)
    if body.is_active not in (0, 1):
        abort_with(400, "Invalid status. Status must be integer 0 or 1.")
    is_active = bool(body.is_active)
    save_local_active(is_active, stop_activities=False)
    if not is_active:
        # Stopping LEDs runs a `pio` command, too slow to wait for here.
        tasks.kill_jobs_task(all_jobs=True)
    tasks.report_active_to_leader(is_active)
    publish_to_log(
        f"Set `{HOSTNAME}` to {'Active' if is_active else 'Inactive'}.",
        task="worker_status",
        level="INFO",
    )
    return {"is_active": int(is_active)}, 200


@unit_api_bp.route("/hardware/check", methods=["POST", "PATCH"])
def check_hardware_for_model() -> DelayedResponseReturnValue:
    """
    Check whether this unit's hardware supports a model.

    JSON body:
    {
      "model_name": "pioreactor_40ml",
      "model_version": "1.0"
    }
    """
    body = decode_request_body(structs.CheckHardwareForModelRequest)
    model_name = body.model_name
    model_version = body.model_version
    if (model_name, model_version) not in get_registered_models():
        abort_with(
            400,
            "Model name or version not found in available models.",
            cause=f"Unknown model '{model_name}' with version '{model_version}'.",
            remediation="Use a model_name and model_version from the registered models list.",
        )

    task = tasks.check_model_hardware(model_name, model_version)
    return create_task_response(task)


def get_camera_status_response(experiment: str) -> ResponseReturnValue:
    task = tasks.get_camera_status_task(HOSTNAME, experiment)

    try:
        status = task.get(blocking=True, timeout=10) if hasattr(task, "get") else task
    except (HueyException, TaskException):
        abort_with(
            500,
            "Timed out fetching camera status.",
            cause="Timed out waiting for the local camera status task.",
            remediation="Retry the request and check the Huey service.",
        )

    return attach_cache_control(jsonify(status), max_age=0)


def _abort_invalid_camera_image_id() -> NoReturn:
    abort_with(
        404,
        "Camera still image was not found.",
        cause="The requested camera still image id is not valid.",
        remediation="Choose an image from the experiment camera stills list.",
    )


@unit_api_bp.route("/camera/settings", methods=["PATCH"])
def update_camera_settings() -> ResponseReturnValue:
    body = decode_request_body(structs.UpdateCameraSettingsRequest)
    previous_enabled = camera_auto_capture_is_enabled()
    updated_enabled = set_camera_auto_capture_enabled(body.auto_capture_enabled)
    logger.debug(
        f"User {'enabled' if updated_enabled else 'disabled'} automatic camera snapshots on `{HOSTNAME}` "
        f"(was {'enabled' if previous_enabled else 'disabled'})."
    )
    return jsonify(
        {
            "unit": HOSTNAME,
            "auto_capture_enabled": updated_enabled,
        }
    )


@unit_api_bp.route("/camera/experiments/<experiment>/status", methods=["GET"])
def get_camera_status_for_experiment(experiment: str) -> ResponseReturnValue:
    return get_camera_status_response(experiment)


@unit_api_bp.route("/camera/experiments/<experiment>/stills", methods=["GET"])
def list_camera_stills_for_experiment(experiment: str) -> ResponseReturnValue:
    metadata = list_camera_still_metadata(HOSTNAME, experiment=experiment, sort_order="asc")
    return attach_cache_control(
        jsonify(
            {
                "unit": HOSTNAME,
                "experiment": experiment,
                "stills": to_builtins(metadata),
            }
        ),
        max_age=0,
    )


@unit_api_bp.route("/camera/experiments/<experiment>/stills", methods=["DELETE"])
def delete_camera_stills_for_experiment_route(experiment: str) -> ResponseReturnValue:
    deleted_stills = delete_camera_stills_for_experiment(HOSTNAME, experiment)
    tasks.enqueue_latest_camera_still_publication(HOSTNAME, experiment, None)
    return jsonify(
        {
            "unit": HOSTNAME,
            "experiment": experiment,
            "deleted_image_ids": [still.image_id for still in deleted_stills],
        }
    )


@unit_api_bp.route("/camera/experiments/<experiment>/stills", methods=["POST"])
def capture_camera_still_for_experiment(experiment: str) -> DelayedResponseReturnValue:
    if experiment != whoami.get_assigned_experiment_name(HOSTNAME):
        abort_with(
            409,
            "Camera snapshot experiment does not match this worker.",
            cause=f"Worker '{HOSTNAME}' is not currently assigned to experiment '{experiment}'.",
            remediation="Refresh the experiment page before taking another camera snapshot.",
        )

    return create_task_response(tasks.capture_camera_still_task(HOSTNAME, experiment))


@unit_api_bp.route("/camera/focus_sessions/<session_id>/preview.jpg", methods=["GET"])
def get_camera_focus_preview(session_id: str) -> ResponseReturnValue:
    try:
        preview_path = camera_focus_preview_path(session_id)
    except ValueError:
        abort_with(
            404,
            "Camera focus preview was not found.",
            cause="The requested camera focus session id is not valid.",
            remediation="Return to the manual camera focus session and take another snapshot.",
        )

    if not preview_path.exists():
        abort_with(
            404,
            "Camera focus preview was not found.",
            cause="No preview image exists for this manual camera focus session.",
            remediation="Take another snapshot in the manual camera focus session.",
        )

    return send_file(
        preview_path,
        mimetype=CAMERA_STILL_CONTENT_TYPE,
        download_name="camera-focus-preview.jpg",
    )


@unit_api_bp.route("/camera/experiments/<experiment>/stills/<image_id>.jpg", methods=["GET"])
def get_camera_still_for_experiment(experiment: str, image_id: str) -> ResponseReturnValue:
    try:
        metadata = load_camera_still_metadata(HOSTNAME, experiment, image_id)
    except ValueError:
        _abort_invalid_camera_image_id()

    if metadata is None:
        abort_with(
            404,
            "Camera still image was not found.",
            cause="No stored camera still matches this unit, experiment, and image id.",
            remediation="Choose an image from the experiment camera stills list.",
        )

    return send_file(
        camera_still_image_path(metadata),
        mimetype=CAMERA_STILL_CONTENT_TYPE,
        download_name=camera_still_filename(metadata.image_id),
    )


@unit_api_bp.route("/camera/experiments/<experiment>/stills/<image_id>.jpg", methods=["DELETE"])
def delete_camera_still_for_experiment(experiment: str, image_id: str) -> ResponseReturnValue:
    try:
        metadata = delete_camera_still(HOSTNAME, experiment, image_id)
    except ValueError:
        _abort_invalid_camera_image_id()

    if metadata is None:
        abort_with(
            404,
            "Camera still image was not found.",
            cause="No stored camera still matches this unit, experiment, and image id.",
            remediation="Refresh the experiment camera stills list.",
        )

    logger.debug(f"User deleted camera snapshot {image_id} on `{HOSTNAME}` for experiment `{experiment}`.")
    tasks.enqueue_latest_camera_still_publication(
        HOSTNAME,
        experiment,
        load_latest_camera_still_metadata(HOSTNAME, experiment=experiment),
    )
    return jsonify(to_builtins(metadata))


@unit_api_bp.route("/camera/experiments/<experiment>/stills/<image_id>.jpg", methods=["PATCH"])
def rename_camera_still_for_experiment(experiment: str, image_id: str) -> ResponseReturnValue:
    new_image_id = decode_request_body(structs.RenameCameraStillRequest).new_image_id
    if not camera_storage_name_is_safe(new_image_id) or new_image_id.lower().endswith(".jpg"):
        abort_with(
            400,
            "Invalid camera image name.",
            cause="Photo names may contain only letters, digits, dots, dashes, and underscores.",
            remediation="Choose a photo name without spaces or the .jpg extension.",
        )

    try:
        metadata = rename_camera_still(HOSTNAME, experiment, image_id, new_image_id)
    except CameraStillAlreadyExistsError:
        abort_with(
            409,
            "A camera image with that name already exists.",
            cause=f"The photo name '{new_image_id}' is already in use on this Pioreactor.",
            remediation="Choose a different photo name.",
        )
    except ValueError:
        _abort_invalid_camera_image_id()

    if metadata is None:
        abort_with(
            404,
            "Camera still image was not found.",
            cause="No stored camera still matches this unit, experiment, and image id.",
            remediation="Refresh the experiment camera stills list.",
        )

    logger.debug(
        f"User renamed camera snapshot {image_id} to {new_image_id} on `{HOSTNAME}` "
        f"for experiment `{experiment}`."
    )
    tasks.enqueue_latest_camera_still_publication(
        HOSTNAME,
        experiment,
        load_latest_camera_still_metadata(HOSTNAME, experiment=experiment),
    )
    return jsonify(to_builtins(metadata))


@unit_api_bp.route("/camera/experiments/<experiment>/stills.zip", methods=["GET"])
def get_zipped_camera_stills_for_experiment(experiment: str) -> ResponseReturnValue:
    metadata = list_camera_still_metadata(HOSTNAME, experiment=experiment, sort_order="asc")
    logger.debug(
        f"User requested all camera snapshots on `{HOSTNAME}` for experiment `{experiment}` to be downloaded."
    )
    archive_file = NamedTemporaryFile(
        prefix=f"{HOSTNAME}_camera_stills_",
        suffix=".zip",
        delete=False,
        dir=os.environ.get("PIOREACTOR_LARGE_TMPDIR"),
    )
    archive_path = Path(archive_file.name)
    archive_file.close()

    try:
        number_of_stills_in_archive = 0
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as zip_file:
            zip_file.writestr(
                "camera_stills_manifest.json",
                json.dumps(
                    {
                        "unit": HOSTNAME,
                        "experiment": experiment,
                        "stills": to_builtins(metadata),
                    },
                    indent=2,
                ),
            )
            for still in metadata:
                image_path = camera_still_image_path(still)
                if image_path.exists():
                    zip_file.write(image_path, arcname=camera_still_filename(still.image_id))
                    number_of_stills_in_archive += 1

        logger.debug(
            f"Sending {number_of_stills_in_archive} camera snapshot"
            f"{'s' if number_of_stills_in_archive != 1 else ''} from `{HOSTNAME}` "
            f"for experiment `{experiment}`."
        )

        @after_this_request
        def cleanup_camera_stills_archive(response: Response) -> Response:
            archive_path.unlink(missing_ok=True)
            return response

        return send_file(
            archive_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"{HOSTNAME}_{experiment}_camera_stills.zip",
        )
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise


# Endpoint to check the status of a background task. unit_api is required to ping workers (who only expose unit_api)
@unit_api_bp.route("/task_results/<task_id>", methods=["GET"])
def get_task_status(task_id: str) -> ResponseReturnValue:
    """
    Poll the state of an async task previously returned by `create_task_response(...)`.

    Contract:
    - `202` with `status: "pending"` while no result is available yet
    - `202` with `status: "running"` when the task is known to still be executing
    - `200` with `status: "succeeded"` and `result` once the task completes successfully
    - `200` with `status: "failed"` and error details once the task reaches a terminal failure

    The HTTP status describes the polling request itself. Terminal task failures are
    reported in the JSON payload instead of using HTTP `5xx`, so callers should branch
    on the payload `status` field after a `200` response.
    """
    response_metadata = {"task_id": task_id, "result_url_path": "/unit_api/task_results/" + task_id}
    if not huey.storage.has_data_for_key(task_id):
        return jsonify(response_metadata | {"status": "pending"}), 202

    try:
        task = huey.result(task_id, preserve=True)
    except TaskException as e:
        if "TaskLockedException" in str(e):
            # A lock rejection means this task did not run, not that it is still running.
            return (
                jsonify(
                    response_metadata
                    | {
                        "status": "failed",
                        "error": "Another operation is in progress. Wait for it to finish, then try again.",
                        "cause": "Task could not acquire its lock and did not run.",
                        "remediation": "Wait for the other operation to finish, then retry.",
                    }
                ),
                200,
            )

        return (
            jsonify(
                response_metadata
                | {
                    "status": "failed",
                    "error": _normalize_task_error_message(str(e)),
                    "cause": "Huey task failed with an exception.",
                    "remediation": "Check logs and retry.",
                }
            ),
            200,
        )
    if isinstance(task, Exception):
        return (
            jsonify(
                response_metadata
                | {
                    "status": "failed",
                    "error": _normalize_task_error_message(str(task)),
                    "cause": "Huey task failed with an exception.",
                    "remediation": "Check logs and retry.",
                }
            ),
            200,
        )

    # A normal fanout result may also have a worker named "archive_update".
    match task:
        case {
            "archive_update": {"status": "succeeded" | "failed", "units": dict(), "result": bool()} as update
        }:
            return jsonify(response_metadata | update), 200
    return jsonify(response_metadata | {"status": "succeeded", "result": task}), 200


def _normalize_task_error_message(message: str) -> str:
    if not message:
        return message

    if message.startswith("RateLimitExceeded("):
        return "Too many requests for this operation. Wait a moment, then try again."

    exception_name, open_paren, remainder = message.partition("(")
    if not open_paren or not remainder.endswith(")"):
        return message

    if not exception_name.endswith("Error") and not exception_name.endswith("Exception"):
        return message

    try:
        inner_message = ast.literal_eval(remainder[:-1])
    except (SyntaxError, ValueError):
        return message

    return inner_message if isinstance(inner_message, str) else message


def _format_protocol_text(value: str, device: str) -> str:
    if not value:
        return value
    return value.replace("{device}", device)


def _build_calibration_protocol_payloads() -> list[dict[str, Any]]:
    from pioreactor.pump_registry import dosing_pumps

    names = {p.id: p.device_label for p in dosing_pumps()}
    protocols: list[dict[str, Any]] = []
    for device, device_protocols in get_calibration_protocols_registry().items():
        for protocol_name, protocol in device_protocols.items():
            if not hasattr(protocol, "step_registry"):
                continue
            title = getattr(protocol, "title", "") or f"{protocol_name.replace('_', ' ').title()} calibration"
            label = names.get(device, device.replace("_", " "))
            if device in names and protocol_name == "duration_based":
                title = f"Calibrate {label}"
            description = getattr(protocol, "description", "")
            requirements = list(getattr(protocol, "requirements", ()))
            priority = int(protocol.priority)
            protocols.append(
                {
                    "id": f"{device}_{protocol_name}",
                    "target_device": device,
                    **({"device_label": label} if device in names else {}),
                    "protocol_name": protocol_name,
                    "priority": priority,
                    "title": _format_protocol_text(title, label),
                    "description": _format_protocol_text(description, label),
                    "requirements": [
                        _format_protocol_text(requirement, label) for requirement in requirements
                    ],
                }
            )
    return sorted(protocols, key=lambda item: (item["target_device"], item["priority"], item["title"]))


def require_leader(view_func: Callable[..., ResponseReturnValue]) -> Callable[..., ResponseReturnValue]:
    @wraps(view_func)
    def _wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if HOSTNAME != get_leader_hostname():
            abort_with(403, "This endpoint is only available on the leader.")
        return view_func(*args, **kwargs)

    return _wrapped


def _task_is_locked(lock_name: str) -> bool:
    return huey.lock_task(lock_name).is_locked()


def _locked_task_response(lock_name: str) -> DelayedResponseReturnValue:
    return cast(
        DelayedResponseReturnValue,
        (
            jsonify(
                {
                    "status": "running",
                    "lock": lock_name,
                    "retry_after_s": 1,
                    "remediation": "Wait for the running operation to finish, then retry.",
                }
            ),
            202,
        ),
    )


def build_pio_update_app_args(body: structs.ArgsOptionsEnvs) -> tuple[str, ...]:
    commands: tuple[str, ...] = tuple(body.args)
    for option, value in body.options.items():
        if option in ("branch", "repo", "sha") and value is None:
            abort_with(400, f"Option '{option}' requires a value.")

        try:
            if option == "branch":
                value = validate_git_ref(str(value))
            elif option == "repo":
                value = validate_github_repo(str(value))
            elif option == "sha":
                value = validate_git_sha(str(value))
        except (BadParameter, ValueError) as exc:
            abort_with(400, str(exc))

        commands += (f"--{option.replace('_', '-')}",)
        if value is not None:
            commands += (str(value),)

    return commands


def _get_shared_config_path() -> Path:
    return get_dot_pioreactor_path() / "config.ini"


def _get_unit_specific_config_path() -> Path:
    return get_dot_pioreactor_path() / "unit_config.ini"


def _read_config_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _validate_ini_text(code: str) -> str:
    normalized = normalize_ini_text(code)
    parser = ConfigParserMod()
    parser.read_string(normalized)
    return normalized


def _render_merged_config_from_disk(specific_config_text: str | None = None) -> dict[str, dict[str, str]]:
    shared_config_text = _read_config_text(_get_shared_config_path())
    if not shared_config_text.strip():
        raise FileNotFoundError("config.ini is missing on this unit.")

    effective_specific_text = (
        specific_config_text
        if specific_config_text is not None
        else _read_config_text(_get_unit_specific_config_path())
    )
    merged = build_config(redact_config(shared_config_text), redact_config(effective_specific_text))
    if specific_config_text is None:
        from pioreactor.pump_registry import apply_pump_assignments

        apply_pump_assignments(merged)
    return merged.as_dict()


### SYSTEM


@unit_api_bp.route("/config/merged", methods=["GET"])
def get_merged_config() -> ResponseReturnValue:
    try:
        return jsonify(_render_merged_config_from_disk()), 200
    except Exception as e:
        publish_to_error_log(str(e), "get_merged_config")
        abort_with(
            500,
            "Failed to read merged config",
            cause=str(e),
            remediation="Check config.ini and unit_config.ini on this unit, then retry.",
        )


@unit_api_bp.route("/config/specific", methods=["GET"])
def get_specific_config() -> ResponseReturnValue:
    return attach_cache_control(
        Response(
            response=redact_config(_read_config_text(_get_unit_specific_config_path())),
            headers={"X-Pioreactor-Masked-Config": "1"},
            status=200,
            mimetype="text/plain",
        ),
        max_age=0,
    )


@unit_api_bp.route("/config/specific", methods=["PUT", "POST", "PATCH"])
def update_specific_config() -> ResponseReturnValue:
    """
    Replace this unit's unit-specific config text.

    JSON body:
    {
      "code": "[section]\\nkey = value\\n"
    }
    """
    try:
        body = decode_request_body(structs.CodePatch)
        code = _validate_ini_text(body.code)
        from pioreactor.pump_registry import installed, validate_ports

        merged = _render_merged_config_from_disk(specific_config_text=code)
        validate_ports(merged.get("PWM", {}), installed())
        code = restore_config(code, _get_unit_specific_config_path())
    except configparser.DuplicateSectionError as e:
        abort_with(400, f"Duplicate section [{e.section}] was found. Please fix and try again.")
    except configparser.DuplicateOptionError as e:
        abort_with(
            400,
            f"Duplicate option, `{e.option}`, was found in section [{e.section}]. Please fix and try again.",
        )
    except configparser.ParsingError:
        abort_with(400, "Incorrect syntax. Please fix and try again.")
    except (configparser.NoSectionError, configparser.NoOptionError, KeyError) as e:
        abort_with(400, f"Missing required field(s): {e}")
    except ValueError as e:
        abort_with(400, str(e))
    except Exception as e:
        publish_to_error_log(str(e), "update_specific_config")
        abort_with(
            500,
            "Failed to validate merged config",
            cause=str(e),
            remediation="Check shared and unit-specific configuration values, then retry.",
        )

    try:
        _get_unit_specific_config_path().write_text(code, encoding="utf-8")
    except Exception as e:
        publish_to_error_log(str(e), "update_specific_config")
        abort_with(
            500,
            "Failed to write unit-specific config",
            cause=str(e),
            remediation="Check filesystem permissions and retry.",
        )

    return {"status": "success"}, 200


@unit_api_bp.route("/system/update/<target>", methods=["POST", "PATCH"])
def update_software_target(target: str) -> DelayedResponseReturnValue:
    """
    Update one software target on this unit.

    JSON body:
    {
      "options": {"branch": "main"},
      "args": [],
      "env": {}
    }
    """
    if _task_is_locked("update-lock"):
        return _locked_task_response("update-lock")

    # Cluster updates currently support the application target only.
    if target not in ("app",):
        abort_with(404, description="Invalid target")

    body = decode_request_body(structs.ArgsOptionsEnvs)

    commands = build_pio_update_app_args(body)

    task = tasks.pio_update_app(*commands)
    return create_task_response(task)


@unit_api_bp.route("/system/update", methods=["POST", "PATCH"])
def update_software() -> DelayedResponseReturnValue:
    """
    Update the Pioreactor app on this unit.

    JSON body:
    {
      "options": {"branch": "main"},
      "args": [],
      "env": {}
    }
    """
    if _task_is_locked("update-lock"):
        return _locked_task_response("update-lock")

    body = decode_request_body(structs.ArgsOptionsEnvs)

    commands = build_pio_update_app_args(body)

    task = tasks.pio_update_app(*commands)
    return create_task_response(task)


@unit_api_bp.route("/system/reboot", methods=["POST", "PATCH"])
def reboot_system() -> DelayedResponseReturnValue:
    """
    Reboot this unit.

    No request body is required.
    """
    if _task_is_locked("power-lock"):
        return _locked_task_response("power-lock")

    # Don't reboot the leader right away; keep the HTTP handler responsive so
    # cluster fan-out callers can receive the queued task response.
    task = tasks.reboot(wait=5 if HOSTNAME == get_leader_hostname() else 0)
    return create_task_response(task)


@unit_api_bp.route("/system/shutdown", methods=["POST", "PATCH"])
def shutdown_system() -> DelayedResponseReturnValue:
    """
    Shut down this unit.

    No request body is required.
    """
    if _task_is_locked("power-lock"):
        return _locked_task_response("power-lock")

    task = tasks.shutdown()
    return create_task_response(task)


@unit_api_bp.route("/system/web_server/status", methods=["GET"])
@require_leader
def get_web_server_status() -> ResponseReturnValue:
    services_to_check = ("lighttpd.service", "huey.service")

    if whoami.is_testing_env():
        status_text = "active"
        return attach_cache_control(
            jsonify(
                {
                    "service": ",".join(services_to_check),
                    "state": "ready",
                    "raw_status": status_text,
                }
            ),
            max_age=0,
        )

    raw_status_parts = []
    is_active = True
    for service in services_to_check:
        result = run(
            ["systemctl", "is-active", service],
            capture_output=True,
            text=True,
        )
        status_text = (result.stdout or result.stderr).strip()
        raw_status_parts.append(f"{service}={status_text}")
        is_active = is_active and (result.returncode == 0 and status_text == "active")

    status_text = ", ".join(raw_status_parts)
    state = "ready" if is_active else "disconnected"
    return attach_cache_control(
        jsonify(
            {
                "service": ",".join(services_to_check),
                "state": state,
                "raw_status": status_text,
            }
        ),
        max_age=3,
    )


@unit_api_bp.route("/system/web_server/restart", methods=["POST", "PATCH"])
@require_leader
def restart_web_server() -> DelayedResponseReturnValue:
    """
    Restart the Pioreactor web server target on the leader.

    No request body is required.
    """
    if _task_is_locked("web-restart-lock"):
        return _locked_task_response("web-restart-lock")

    task = tasks.restart_pioreactor_web_target()
    return create_task_response(task)


@unit_api_bp.route("/system/repair", methods=["POST", "PATCH"])
def repair_system() -> DelayedResponseReturnValue:
    """
    Repair this unit's Pioreactor filesystem permissions.

    No request body is required.
    """
    if _task_is_locked("repair-system-lock"):
        return _locked_task_response("repair-system-lock")

    task = tasks.repair_system()
    return create_task_response(task)


@unit_api_bp.route("/system/disk_space", methods=["GET"])
def get_disk_space() -> ResponseReturnValue:
    """
    Return this unit's root filesystem disk space.
    """
    usage = shutil.disk_usage("/")
    return attach_cache_control(
        jsonify(
            {
                "available_bytes": usage.free,
                "total_bytes": usage.total,
            }
        ),
        max_age=10,
    )


@unit_api_bp.route("/system/memory", methods=["GET"])
def get_memory() -> ResponseReturnValue:
    """
    Return this unit's memory availability.
    """
    available_bytes, total_bytes = read_memory_stats()
    return attach_cache_control(
        jsonify(
            {
                "available_bytes": available_bytes,
                "total_bytes": total_bytes,
            }
        ),
        max_age=10,
    )


def read_memory_stats(meminfo_path: Path = Path("/proc/meminfo")) -> tuple[int, int]:
    if meminfo_path.exists():
        meminfo = _read_meminfo(meminfo_path)
        if "MemAvailable" in meminfo and "MemTotal" in meminfo:
            return meminfo["MemAvailable"], meminfo["MemTotal"]

    page_size = os.sysconf("SC_PAGE_SIZE")
    total_pages = os.sysconf("SC_PHYS_PAGES")
    total_bytes = total_pages * page_size

    available_pages = get_available_memory_pages_from_sysconf()
    if available_pages is not None:
        return available_pages * page_size, total_bytes

    available_bytes = read_available_memory_bytes_from_vm_stat()
    if available_bytes is not None:
        return available_bytes, total_bytes

    return total_bytes, total_bytes


def get_available_memory_pages_from_sysconf() -> int | None:
    if "SC_AVPHYS_PAGES" not in os.sysconf_names:
        return None

    try:
        return os.sysconf("SC_AVPHYS_PAGES")
    except ValueError:
        return None


def read_available_memory_bytes_from_vm_stat() -> int | None:
    try:
        result = run(["vm_stat"], capture_output=True, text=True)
    except FileNotFoundError:
        return None

    if result.returncode != 0:
        return None

    page_size = None
    available_pages = 0

    for line in result.stdout.splitlines():
        if line.startswith("Mach Virtual Memory Statistics:"):
            _, _, page_size_text = line.partition("page size of ")
            page_size = int(page_size_text.split()[0]) if page_size_text else None
            continue

        key, _, value = line.partition(":")
        if key not in {"Pages free", "Pages inactive", "Pages speculative"}:
            continue
        available_pages += int(value.strip().rstrip("."))

    if page_size is None or available_pages == 0:
        return None

    return available_pages * page_size


def _read_meminfo(meminfo_path: Path) -> dict[str, int]:
    meminfo: dict[str, int] = {}

    for line in meminfo_path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition(":")
        parts = value.strip().split()
        if len(parts) < 2 or parts[1] != "kB":
            continue
        meminfo[key] = int(parts[0]) * 1024

    return meminfo


@unit_api_bp.route("/system/remove_file", methods=["POST", "PATCH"])
def remove_file() -> DelayedResponseReturnValue:
    """
    Remove a file under this unit's `DOT_PIOREACTOR` tree.

    JSON body:
    {
      "filepath": "plugins/example.py"
    }
    """
    task_name = "remove_file"
    disallow_file = get_dot_pioreactor_path() / "DISALLOW_UI_FILE_SYSTEM"
    if disallow_file.is_file():
        publish_to_error_log(f"Delete blocked because {disallow_file} is present", task_name)
        abort_with(
            403,
            "DISALLOW_UI_FILE_SYSTEM is present",
            cause="File system operations are disabled on this unit.",
            remediation="Remove DISALLOW_UI_FILE_SYSTEM or run the action locally via SSH.",
        )

    filepath = decode_request_body(structs.RemoveFileRequest).filepath

    base_dir = get_dot_pioreactor_path().resolve()
    candidate_path = Path(filepath).expanduser()
    if not candidate_path.is_absolute():
        candidate_path = (base_dir / candidate_path).resolve()
    else:
        candidate_path = candidate_path.resolve()
    try:
        candidate_path.relative_to(base_dir)
    except ValueError:
        abort_with(
            403,
            "Access to this path is not allowed",
            cause="Requested path is outside the .pioreactor directory.",
            remediation="Provide a path within the .pioreactor directory.",
        )

    task = tasks.rm(str(candidate_path))
    return create_task_response(task)


@unit_api_bp.route("/cluster/sync_experiments", methods=["POST"])
def sync_experiments() -> DelayedResponseReturnValue:
    body = decode_request_body(structs.SyncExperimentsRequest)
    if whoami.am_I_leader() or body.leader != get_leader_hostname():
        abort_with(409, "Only this worker's current leader can request a refresh.")
    return create_task_response(tasks.sync_experiments())


@unit_api_bp.route("/cluster/experiments/<experiment>", methods=["DELETE"])
def delete_experiment_replica(experiment: str) -> DelayedResponseReturnValue:
    body = decode_request_body(structs.DeleteExperimentReplicaRequest)
    if whoami.am_I_leader() or body.leader != get_leader_hostname():
        abort_with(409, "Only this worker's current leader can request deletion.")
    return create_task_response(tasks.delete_experiment_replica(experiment, body.created_at, body.leader))


@unit_api_bp.route("/cluster/leave", methods=["POST"])
def leave_cluster() -> DelayedResponseReturnValue:
    """
    Leave this unit's cluster, then reboot. See `pio cluster leave`.

    Optional JSON body: {"stop_activities": true} stops running activities; without it,
    they must be stopped first.
    """
    disallow_file = get_dot_pioreactor_path() / "DISALLOW_UI_FILE_SYSTEM"
    if disallow_file.is_file():
        abort_with(
            403,
            "DISALLOW_UI_FILE_SYSTEM is present",
            cause="File system operations are disabled on this unit.",
            remediation="Remove DISALLOW_UI_FILE_SYSTEM or run the action locally via SSH.",
        )

    body = decode_request_body(structs.LeaveClusterRequest) if request.data else structs.LeaveClusterRequest()
    try:
        check_can_leave(body.stop_activities, body.leader)
    except RuntimeError as error:
        abort_with(409, str(error))

    return create_task_response(tasks.leave_cluster_and_reboot(body.stop_activities))


# GET clock time
@unit_api_bp.route("/system/utc_clock", methods=["GET"])
def get_clock_time() -> ResponseReturnValue:
    try:
        current_time = current_utc_timestamp()
        return (
            jsonify(
                {"status": "success", "clock_time": current_time, "synchronized": is_clock_synchronized()}
            ),
            200,
        )
    except Exception as e:
        abort_with(
            500,
            "Failed to read clock time",
            cause=str(e),
            remediation="Check system clock availability and server logs, then retry.",
        )


# POST sets the clock; PATCH remains as a compatibility alias.
@unit_api_bp.route("/system/utc_clock", methods=["POST", "PATCH"])
def set_clock_time() -> DelayedResponseReturnValue:
    """
    Set or sync this unit's UTC clock.

    On the leader, send JSON body:
    {
      "utc_clock_time": "2025-01-31T12:34:56Z"
    }

    On workers, no request body is required; the unit syncs from chrony.
    """
    if _task_is_locked("clock-lock"):
        return _locked_task_response("clock-lock")

    if HOSTNAME == get_leader_hostname():
        t = tasks.update_clock(read_requested_clock_time())
        return create_task_response(t)
    else:
        # sync using chrony
        t = tasks.sync_clock()
        return create_task_response(t)


#### DIR
@unit_api_bp.route("/system/path/", defaults={"req_path": ""})
@unit_api_bp.route("/system/path/<path:req_path>")
def list_system_path(req_path: str) -> ResponseReturnValue:
    if (get_dot_pioreactor_path() / "DISALLOW_UI_FILE_SYSTEM").is_file():
        abort_with(
            403,
            "DISALLOW_UI_FILE_SYSTEM is present",
            cause="File system browsing is disabled on this unit.",
            remediation="Remove DISALLOW_UI_FILE_SYSTEM or browse locally via SSH.",
        )

    base_dir = get_dot_pioreactor_path().resolve()
    requested_path = base_dir / req_path

    # Check if the path actually exists
    if not requested_path.exists():
        abort_with(
            404,
            "Path not found.",
            cause=f"Path does not exist: {req_path}",
            remediation="Check the path and try again.",
        )

    requested_path = requested_path.resolve()
    # Current invariant: every filesystem path served by this endpoint resolves
    # inside the resolved DOT_PIOREACTOR root.
    if not requested_path.is_relative_to(base_dir):
        abort_with(
            403,
            "Access to this path is not allowed",
            cause="Requested path is outside the .pioreactor directory.",
            remediation="Provide a path within the .pioreactor directory.",
        )

    # If it's a file, serve the file
    if requested_path.is_file():
        if requested_path.name.endswith((".sqlite", ".sqlite.backup", ".sqlite-shm", ".sqlite-wal")):
            abort_with(
                403,
                "Access to downloading sqlite files is restricted.",
                cause="SQLite files are blocked from download via the API.",
                remediation="Access the database directly on the device.",
            )

        if requested_path.name.lower() in CONFIG_FILENAMES or Path(req_path).name.lower() in CONFIG_FILENAMES:
            return Response(redact_config(_read_config_text(requested_path)), mimetype="text/plain")

        return send_file(requested_path, mimetype="text/plain")

    # Show directory contents
    current, dirs, files = next(os.walk(requested_path))

    return attach_cache_control(
        jsonify(
            {
                "current": current,
                "dirs": sorted([d for d in dirs if not d == "__pycache__"]),
                "files": sorted(files),
            }
        )
    )


## RUNNING JOBS CONTROL


@unit_api_bp.route("/jobs/run/job_name/<job_name>", methods=["POST", "PATCH"])
def run_job(job_name: str) -> DelayedResponseReturnValue:
    """
    Run a job on this unit.

    JSON body, with all fields optional:
    {
      "options": {
        "option1": "value1",
        "option2": "value2"
      },
      "env": {
        "EXPERIMENT": "test",
        "JOB_SOURCE": "user"
      },
      "args": ["arg1", "arg2"],
      "config_overrides": [["stirring.config", "pwm_hz", "100"]]
    }
    """
    if is_rate_limited(job_name):
        abort_with(429, "Too many requests, please try again later.")

    json = decode_request_body(structs.ArgsOptionsEnvsConfigOverrides)
    args = json.args
    options = json.options
    env = json.env | {
        "TESTING": str(int(whoami.is_testing_env())),
    }
    config_overrides = json.config_overrides

    # check for bad pumping ideas
    if is_manual_dosing_volume_unsafe(job_name, args, options, env):
        abort_with(
            400,
            "Requested dose would meet or exceed the reactor safety threshold.",
            remediation="Reduce the requested volume or remove waste before dosing again.",
        )

    config_overrides_as_flags: tuple[str, ...] = sum(
        [("--config-override",) + tuple(_args) for _args in config_overrides], tuple()
    )

    commands: tuple[str, ...] = (job_name,)
    commands += tuple(args)
    for option, value in options.items():
        # Pump profiles use trailing underscores to distinguish repeated steps.
        flag = option if job_name == "pumps" else option.replace("_", "-")
        commands += (f"--{flag}",)
        if value is not None:
            commands += (str(value),)

    task = tasks.pio_run(*commands, env=env, config_overrides=config_overrides_as_flags)
    return create_task_response(task)


def is_manual_dosing_volume_unsafe(
    job_name: str,
    args: list[str],
    options: dict[str, object],
    env: dict[str, str],
) -> bool:
    if job_name == "pump":
        from pioreactor.pump_registry import dosing_pumps

        if len(args) != 1:
            abort_with(400, "Provide exactly one pump name in args.")
        if not any(p.name == args[0] and p.tracking == "inflow" for p in dosing_pumps()):
            return False
    elif job_name in {"add_media", "add_alt_media"}:
        from pioreactor.pump_registry import missing_roles

        if missing_roles((job_name.removeprefix("add_"),)):
            return False  # The worker skips this action before touching hardware.
    else:
        return False

    ml = options.get("ml")
    if ml is None:
        return False

    experiment = env.get("EXPERIMENT")
    if not experiment:
        return False

    addition_ml = float(cast(SupportsFloat, ml))
    if addition_ml < 0:
        return False

    try:
        safety_threshold_ml = whoami.get_pioreactor_model().reactor_max_fill_volume_ml
    except (exc.NoModelAssignedError, exc.UnknownModelAssignedError, exc.NoWorkerFoundError) as error:
        abort_with(
            400,
            "Unknown Pioreactor model.",
            cause=str(error),
            remediation="Assign a model available on this worker before dosing.",
        )

    current_volume_ml = get_bioreactor_value(experiment, "current_volume_ml")

    return (current_volume_ml + addition_ml) >= safety_threshold_ml


@unit_api_bp.route("/jobs/stop/all", methods=["POST", "PATCH"])
def stop_all_jobs() -> DelayedResponseReturnValue:
    """
    Stop all jobs running on this unit.

    No request body is required.
    """
    task = tasks.kill_jobs_task(all_jobs=True)
    return create_task_response(task)


@unit_api_bp.route("/jobs/stop", methods=["POST", "PATCH"])
def stop_jobs() -> DelayedResponseReturnValue:
    """
    Stop jobs matching at least one filter.

    JSON body:
    {
      "job_name": "stirring",
      "experiment": "experiment-name",
      "job_source": "user",
      "job_id": "e12d9312-515f-461b-8fc5-22e336b05cf8"
    }
    """
    request_payload = decode_request_body(structs.StopJobsRequest)
    job_name = request_payload.job_name
    experiment = request_payload.experiment
    job_source = request_payload.job_source
    job_id = request_payload.job_id
    if not any((job_name, experiment, job_source, job_id)):
        return abort_with(400, "No job filter specified")

    task = tasks.kill_jobs_task(
        job_name=job_name,
        experiment=experiment,
        job_source=job_source,
        job_id=job_id,
    )
    return create_task_response(task)


@unit_api_bp.route("/jobs", methods=["GET"])
def get_jobs() -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db(
        """
        SELECT
            job_id,
            job_name,
            experiment,
            job_source,
            unit,
            started_at,
            ended_at
        FROM pio_job_metadata
        ORDER BY started_at DESC, rowid DESC
        """
    )
    return jsonify(jobs)


@unit_api_bp.route("/jobs/running/experiments/<experiment>", methods=["GET"])
def get_running_jobs_for_experiment(experiment: str) -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db(
        """SELECT * FROM pio_job_metadata where is_running=1 and experiment = (?)""",
        (experiment,),
    )

    return jsonify(jobs)


@unit_api_bp.route("/jobs/running", methods=["GET"])
def get_all_running_jobs() -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db("SELECT * FROM pio_job_metadata where is_running=1")

    return jsonify(jobs)


@unit_api_bp.route("/jobs/running/<job_name>", methods=["GET"])
def get_running_job(job_name: str) -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db(
        "SELECT * FROM pio_job_metadata where is_running=1 and job_name=?", (job_name,)
    )
    return jsonify(jobs)


@unit_api_bp.route("/long_running_jobs/running", methods=["GET"])
def get_all_long_running_jobs() -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db(
        "SELECT * FROM pio_job_metadata where is_running=1 and is_long_running_job=1"
    )
    return jsonify(jobs)


### SETTINGS


def decode_job_setting(value: Any) -> Any:
    """SQLite holds structured settings as JSON alongside plain strings and numbers."""
    if isinstance(value, (str, bytes)):
        try:
            if isinstance(value, bytes):
                value = value.decode()
            return json.loads(value)
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    return value


@unit_api_bp.get("/experiments/<experiment>/jobs/<job_name>")
def get_experiment_job(experiment: str, job_name: str) -> ResponseReturnValue:
    """Return the latest invocation, even before its first setting or after shutdown."""
    rows = query_temp_local_metadata_db(
        """
        SELECT m.job_id, m.is_running, s.setting, s.value
        FROM pio_job_metadata m
        LEFT JOIN pio_job_published_settings s ON s.job_id = m.job_id
            AND (m.is_running = 1 OR s.setting = '$state')
        WHERE m.job_id = (
            SELECT job_id FROM pio_job_metadata
            WHERE experiment = ? AND job_name = ?
            ORDER BY started_at DESC, rowid DESC LIMIT 1
        )
        """,
        (experiment, job_name),
    )
    assert isinstance(rows, list)
    if not rows:
        abort_with(404, f"No record of job `{job_name}` in experiment `{experiment}`.")

    job = rows[0]
    settings = {
        row["setting"]: decode_job_setting(row["value"]) for row in rows if row["setting"] is not None
    }
    state = settings.pop("$state", None)
    # A process can disappear before it publishes a terminal state.
    if not job["is_running"] and state not in ("disconnected", "lost"):
        state = None
    return jsonify(job_name=job_name, job_id=job["job_id"], state=state, settings=settings)


@unit_api_bp.get("/leds/intensity")
def get_led_intensity_setting() -> ResponseReturnValue:
    """LED intensity belongs to the unit and is available between jobs."""
    with local_intermittent_storage("leds") as led_cache:
        return jsonify({"intensity": read_led_intensities(led_cache)})


@unit_api_bp.get("/pwms/channel_dc")
def get_pwm_duty_cycle_setting() -> ResponseReturnValue:
    channels = {}
    with local_intermittent_storage("pwm_dc") as cache:
        for channel, pin in get_pwm_to_pin_map().items():
            duty_cycle = cache.getfloat(pin, fallback=0.0)
            if duty_cycle:
                channels[channel] = duty_cycle
    return jsonify({"channel_dc": {"channels": channels}})


@unit_api_bp.route("/bioreactor/experiments/<experiment>", methods=["GET"])
def get_bioreactor_values(experiment: str) -> ResponseReturnValue:
    try:
        return jsonify({"values": get_all_bioreactor_values(experiment)})
    except ValueError as e:
        abort_with(409, str(e), remediation="Correct the invalid value with a PATCH to this endpoint.")


@unit_api_bp.route("/bioreactor/experiments/<experiment>", methods=["PATCH"])
def update_bioreactor_values(experiment: str) -> ResponseReturnValue:

    BIOREACTOR_VARIABLE_UNITS = {
        "current_volume_ml": "mL",
        "efflux_tube_volume_ml": "mL",
        "cumulative_media_added_ml": "mL",
        "cumulative_alt_media_added_ml": "mL",
        "cumulative_waste_removed_ml": "mL",
    }

    values = decode_request_body(structs.UpdateBioreactorValuesRequest).values
    if not values:
        abort_with(
            400,
            "Missing bioreactor values.",
            cause="Expected a JSON object under `values` with one or more bioreactor settings.",
            remediation='Submit a payload like {"values": {"current_volume_ml": 12.5}}.',
        )

    try:
        with create_client() as mqtt_client:
            logger = create_logger(
                f"bioreactor.{experiment}",
                unit=HOSTNAME,
                experiment=experiment,
                source="ui",
                task="bioreactor",
                pub_client=mqtt_client,
            )
            try:
                changes = set_bioreactor_values(experiment, values)
                for variable_name, (previous_value, updated_value) in changes.items():
                    publish_bioreactor_value(mqtt_client, HOSTNAME, experiment, variable_name, updated_value)
                    units = BIOREACTOR_VARIABLE_UNITS.get(variable_name)
                    previous = (
                        format_with_optional_units(previous_value, units)
                        if previous_value is not None
                        else "an invalid value"
                    )
                    logger.info(
                        f"Updated {variable_name} from {previous} to {format_with_optional_units(updated_value, units)}."
                    )
            finally:
                logger.clean_up()
    except Exception as e:
        publish_to_error_log(str(e), "update_bioreactor_values")
        abort_with(400, str(e))

    return jsonify({"status": "success"})


@unit_api_bp.route("/capabilities", methods=["GET"])
def get_capabilities() -> ResponseReturnValue:
    from pioreactor.utils.capabilities import collect_capabilities

    return jsonify(collect_capabilities())


@unit_api_bp.route("/jobs/descriptors", methods=["GET"])
def get_job_descriptors() -> ResponseReturnValue:
    """
    Return this unit's background-job UI descriptors.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/jobs/` for built-ins and
    `DOT_PIOREACTOR/plugins/ui/jobs/` for plugin-provided jobs.
    """
    try:
        descriptors = load_background_job_descriptors(
            get_dot_pioreactor_path(),
            report_error=lambda message: publish_to_error_log(message, "unit_api.get_job_descriptors"),
        )
        return attach_cache_control(jsonify(descriptors))
    except Exception as e:
        publish_to_error_log(str(e), "unit_api.get_job_descriptors")
        abort_with(400, str(e))


@unit_api_bp.route("/settings/descriptors", methods=["GET"])
def get_settings_descriptors() -> ResponseReturnValue:
    """
    Return this unit's settings UI descriptors.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/settings/` for built-ins and
    `DOT_PIOREACTOR/plugins/ui/settings/` for plugin-provided settings collections.
    """
    descriptors = load_settings_collection_descriptors(
        get_dot_pioreactor_path(),
        report_error=lambda message: publish_to_error_log(message, "unit_api.get_settings_descriptors"),
    )
    return attach_cache_control(jsonify(to_builtins(descriptors)))


### PLUGINS


def _require_plugin_installs_enabled() -> None:
    if (get_dot_pioreactor_path() / "DISALLOW_UI_INSTALLS").is_file():
        abort_with(
            403,
            "DISALLOW_UI_INSTALLS is present",
            cause="Plugin installs are disabled on this unit.",
            remediation="Remove DISALLOW_UI_INSTALLS or install via SSH.",
        )


@unit_api_bp.route("/plugins/installed", methods=["GET"])
def get_installed_plugins() -> ResponseReturnValue:
    result = tasks.list_plugins_installed()
    try:
        status, msg = result(blocking=True, timeout=10)
    except HueyException:
        status, msg = False, "Timed out."

    if not status:
        abort_with(404, msg)
    else:
        # sometimes an error from a plugin will be printed. We just want to last line, the json bit.
        _, _, plugins_as_json = msg.rpartition("\n")
        return attach_cache_control(
            Response(
                response=plugins_as_json,
                status=200,
                mimetype="application/json",
            )
        )


@unit_api_bp.route("/plugins/installed/<filename>", methods=["GET"])
def get_installed_plugin(filename: str) -> ResponseReturnValue:
    """get a specific Python file in the .pioreactor/plugin folder"""
    # security bit: strip out any paths that may be attached, ex: ../../../root/bad
    file = Path(filename).name

    try:
        if Path(file).suffix != ".py":
            raise IOError("must provide a .py file")

        specific_plugin_path = get_dot_pioreactor_path() / "plugins" / file
        return attach_cache_control(
            Response(
                response=specific_plugin_path.read_text(),
                status=200,
                mimetype="text/plain",
            )
        )
    except IOError:
        abort_with(
            404,
            "must provide a .py file",
            cause="Requested plugin filename is not a .py file.",
            remediation="Request a specific plugin file ending with .py.",
        )
    except Exception:
        abort_with(
            500,
            "server error",
            cause="Failed to load the requested plugin file.",
            remediation="Check file permissions and server logs.",
        )


@unit_api_bp.route("/plugins/install", methods=["POST", "PATCH"])
def install_plugin() -> DelayedResponseReturnValue:
    """
    Install one plugin by running `pio plugin install`.

    JSON body:
    {
      "options": {"source": "path-to-file-or-url", "version": "1.2.3"},
      "args": ["my_plugin_name"]
    }
    """

    # there is a security problem here. See https://github.com/Pioreactor/pioreactor/issues/421
    _require_plugin_installs_enabled()

    body = decode_request_body(structs.ArgsOptionsEnvs)

    if not body.args:
        abort_with(
            400,
            "Plugin name is required",
            cause="No plugin name provided in args.",
            remediation="Provide a single plugin name in args.",
        )
    if len(body.args) > 1:
        abort_with(
            400,
            "Install one plugin at a time via the API",
            cause=f"Received {len(body.args)} plugin arguments.",
            remediation="Provide exactly one plugin name in args.",
        )

    source = body.options.get("source")
    version = body.options.get("version")
    if source and version:
        abort_with(
            400,
            "Plugin source and version cannot be used together",
            cause="Both source and version were provided.",
            remediation="Provide either source or version, not both.",
        )

    task = tasks.install_plugin_task(body.args[0], source=source, version=version)
    return create_task_response(task)


@unit_api_bp.route("/plugins/install-from-usb", methods=["POST", "PATCH"])
def install_plugin_from_usb() -> DelayedResponseReturnValue:
    """
    Install one plugin artifact from a Pioreactor-managed USB mount.

    JSON body:
    {
      "filepath": "/run/pioreactor/usb/.../pioreactor_foo-1.0.0-py3-none-any.whl"
    }
    """
    _require_plugin_installs_enabled()

    filepath = decode_request_body(structs.InstallPluginFromUsbRequest).filepath
    task = tasks.install_plugin_from_usb_task(filepath)
    return create_task_response(task)


@unit_api_bp.route("/plugins/install-python-file-from-leader-copy", methods=["POST", "PATCH"])
def install_python_plugin_file_from_leader_copy() -> DelayedResponseReturnValue:
    """
    Install one Python file plugin copied by the leader to /tmp.

    JSON body:
    {
      "filename": "my_plugin.py"
    }
    """
    _require_plugin_installs_enabled()

    filename = Path(decode_request_body(structs.InstallPluginFromLeaderCopyRequest).filename).name
    if not usb_utils.is_valid_python_plugin_filename(filename):
        abort_with(
            400,
            "Invalid Python plugin filename",
            cause="The copied plugin filename is not a valid Python module file.",
            remediation="Use a .py filename with a valid Python module name, for example my_plugin.py.",
        )

    task = tasks.install_python_plugin_file_from_leader_copy_task(filename)
    return create_task_response(task)


@unit_api_bp.route("/plugins/uninstall", methods=["POST", "PATCH"])
def uninstall_plugin() -> DelayedResponseReturnValue:
    """
    Uninstall one plugin by running `pio plugin uninstall`.

    JSON body:
    {
      "options": {},
      "args": ["my_plugin_name"]
    }
    """
    _require_plugin_installs_enabled()

    body = decode_request_body(structs.ArgsOptionsEnvs)

    if len(body.args) != 1:
        abort_with(
            400,
            "Uninstall one plugin at a time via the API",
            cause=f"Received {len(body.args)} plugin arguments.",
            remediation="Provide exactly one plugin name in args.",
        )

    task = tasks.uninstall_plugin_task(body.args[0])
    return create_task_response(task)


@unit_api_bp.route("/automations/descriptors/<automation_type>", methods=["GET"])
def get_automation_descriptors(automation_type: str) -> ResponseReturnValue:
    """
    Return this unit's automation UI descriptors for one automation family.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/automations/<automation_type>/`
    for built-ins and `DOT_PIOREACTOR/plugins/ui/automations/<automation_type>/`
    for plugin-provided automations.
    """
    if automation_type not in {"temperature", "dosing", "led"}:
        abort_with(
            400, "Not a valid automation type", remediation="choose one of 'temperature', 'dosing', 'led'"
        )

    try:
        descriptors = load_automation_descriptors(
            get_dot_pioreactor_path(),
            automation_type,
            report_error=lambda message: publish_to_error_log(message, "unit_get_automation_descriptors"),
        )
        return attach_cache_control(jsonify(descriptors))
    except Exception as e:
        publish_to_error_log(str(e), "unit_get_automation_descriptors")
        abort_with(400, str(e))


### VERSIONS


@unit_api_bp.route("/versions/app", methods=["GET"])
def get_app_version() -> ResponseReturnValue:
    return attach_cache_control(jsonify({"version": __version__}), max_age=30)


### CALIBRATIONS


@unit_api_bp.route("/calibration_protocols", methods=["GET"])
def get_calibration_protocols() -> ResponseReturnValue:
    return attach_cache_control(jsonify(_build_calibration_protocol_payloads()), max_age=10)


def _label_calibration(cal: dict, device: str) -> None:
    label, removed = calibration_device_info(device)
    if label != device:
        cal["device_label"] = label
    if removed:
        cal["device_removed"] = True


def _require_calibration_directory() -> Path:
    calibration_dir = CALIBRATION_PATH

    if not calibration_dir.exists():
        abort_with(
            404,
            "Calibration directory does not exist.",
            cause="Calibration storage directory is missing on disk.",
            remediation="Create the calibration directory or restore from backup.",
        )
    return calibration_dir


@unit_api_bp.route("/calibrations/<device>", methods=["POST"])
def create_calibration(device: str) -> ResponseReturnValue:
    """
    Create a new calibration for the specified device.

    JSON body:
    {
      "calibration_data": "<calibration YAML>",
      "set_as_active": true
    }
    """
    # calibration_dir = CALIBRATION_PATH / device
    # if folder does not exist, users should make it with mkdir -p ... && chown -R pioreactor:www-data ...

    try:
        payload = decode_request_body(structs.CreateCalibrationRequest)
        raw_yaml = payload.calibration_data
        set_as_active = payload.set_as_active

        calibration_data = yaml_decode(raw_yaml, type=AllCalibrations)
        calibration_name = calibration_data.calibration_name

        _validate_storage_path_component(device, "device")
        _validate_storage_path_component(calibration_name, "calibration_name")

        if isinstance(calibration_data, structs.ODCalibration):
            expected_device = f"od{calibration_data.angle}"
            if device != expected_device:
                abort_with(
                    400,
                    f"Use device `{expected_device}` for this {calibration_data.angle}° OD calibration.",
                )
        elif device == "od":
            abort_with(400, "`od` is a protocol target, not a calibration storage device.")

        path = calibration_data.path_on_disk_for_device(device)
        save_result = tasks.save_uploaded_calibration(str(path), raw_yaml)

        if not wait_for_bool_task_result(save_result):
            abort_with(
                500,
                description="Failed to create calibration.",
                cause="Unable to save calibration file.",
                remediation="Check file permissions and server logs.",
            )

        if set_as_active:
            with local_persistent_storage("active_calibrations") as c:
                c[device] = calibration_name

        # Respond with success and the created calibration details
        response = jsonify({"msg": "Calibration created successfully.", "path": str(path)})
        response.status_code = 201
        return response

    except HTTPException:
        raise
    except Exception as e:
        publish_to_error_log(f"Error creating calibration: {e}", "create_calibration")
        abort_with(
            500,
            description="Failed to create calibration.",
            cause="Unable to save calibration file.",
            remediation="Check file permissions and server logs.",
        )


@unit_api_bp.route("/calibrations/<device>/<calibration_name>", methods=["PATCH"])
def update_calibration_measurements(device: str, calibration_name: str) -> DelayedResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(calibration_name, "calibration_name")
    body = decode_request_body(structs.UpdateCalibrationMeasurementsRequest)
    return create_task_response(
        tasks.update_calibration_measurements(
            device, calibration_name, body.included, body.y_values, body.x_values
        )
    )


@unit_api_bp.route("/calibrations/<device>/<calibration_name>", methods=["DELETE"])
def delete_calibration(device: str, calibration_name: str) -> ResponseReturnValue:
    """
    Delete a specific calibration for a given device.
    """
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(calibration_name, "calibration_name")
    calibration_path = CALIBRATION_PATH / device / f"{calibration_name}.yaml"

    if not calibration_path.exists():
        abort_with(
            404,
            description=f"Calibration '{calibration_name}' not found for device '{device_label(device)}'.",
            cause="Calibration file is missing from disk.",
            remediation="List available calibrations for this device and retry.",
        )

    try:
        calibration_path.unlink()
        with local_persistent_storage("active_calibrations") as cache:
            if cache.get(device) == calibration_name:
                cache.pop(device)

        response = jsonify(
            {
                "msg": f"Calibration '{calibration_name}' for device '{device_label(device)}' deleted successfully."
            }
        )
        response.status_code = 200
        return response

    except Exception as e:
        publish_to_error_log(f"Error deleting calibration: {e}", "delete_calibration")
        abort_with(
            500,
            description="Failed to delete calibration.",
            cause="Unable to delete calibration file.",
            remediation="Check file permissions and server logs.",
        )


@unit_api_bp.route("/calibrations", methods=["GET"])
def get_all_calibrations() -> ResponseReturnValue:
    calibration_dir = _require_calibration_directory()

    all_calibrations: dict[str, list[dict[str, Any]]] = {}
    # Keep each device's active selection consistent throughout this response.
    active_names: dict[str, object] = {}

    with local_persistent_storage("active_calibrations") as cache:
        for file in sorted(calibration_dir.glob("*/*.yaml")):
            try:
                device = file.parent.name
                cal = to_builtins(yaml_decode(file.read_bytes(), type=AllCalibrations))
                if device not in active_names:
                    active_names[device] = cache.get(device)
                cal["is_active"] = active_names[device] == cal["calibration_name"]
                cal["pioreactor_unit"] = HOSTNAME
                _label_calibration(cal, device)
                if device in all_calibrations:
                    all_calibrations[device].append(cal)
                else:
                    all_calibrations[device] = [cal]
            except Exception as e:
                publish_to_error_log(
                    f"Error reading {device_label(device)} calibration `{file.stem}`: {e}",
                    "get_all_calibrations",
                )

    return attach_cache_control(jsonify(all_calibrations), max_age=10)


@unit_api_bp.route("/active_calibrations", methods=["GET"])
def get_all_active_calibrations() -> ResponseReturnValue:
    calibration_dir = _require_calibration_directory()

    all_calibrations: dict[str, dict[str, Any]] = {}

    with local_persistent_storage("active_calibrations") as cache:
        for device_ in cache.iterkeys():
            device = cast(str, device_)
            cal_name = str(cache[device])
            cal_file_path = calibration_dir / device / f"{cal_name}.yaml"
            try:
                cal = to_builtins(yaml_decode(cal_file_path.read_bytes(), type=AllCalibrations))
                cal["is_active"] = True
                cal["pioreactor_unit"] = HOSTNAME
                _label_calibration(cal, device)
                all_calibrations[device] = cal
            except Exception as e:
                publish_to_error_log(
                    f"Error reading {device_label(device)} calibration `{cal_file_path.stem}`: {e}",
                    "get_all_active_calibrations",
                )

    return attach_cache_control(jsonify(all_calibrations), max_age=10)


@unit_api_bp.route("/active_estimators", methods=["GET"])
def get_all_active_estimators() -> ResponseReturnValue:
    estimator_dir = ESTIMATOR_PATH

    if not estimator_dir.exists():
        return attach_cache_control(jsonify({}), max_age=10)

    all_estimators: dict[str, dict[str, Any]] = {}

    with local_persistent_storage("active_estimators") as cache:
        for device_ in cache.iterkeys():
            device = cast(str, device_)
            estimator_name = str(cache[device])
            estimator_file_path = estimator_dir / device / f"{estimator_name}.yaml"
            if not estimator_file_path.exists():
                continue
            try:
                estimator = to_builtins(yaml_decode(estimator_file_path.read_bytes(), type=AllEstimators))
                estimator["is_active"] = True
                estimator["pioreactor_unit"] = HOSTNAME
                all_estimators[device] = estimator
            except Exception as e:
                publish_to_error_log(
                    f"Error reading estimator `{estimator_file_path.stem}`: {e}", "get_all_active_estimators"
                )

    return attach_cache_control(jsonify(all_estimators), max_age=10)


def _abort_missing_estimator(device: str, estimator_name: str) -> NoReturn:
    abort_with(
        404,
        description=f"Estimator '{estimator_name}' not found for device '{device}'.",
        cause="Estimator file is missing from disk.",
        remediation="List available estimators for this device and retry.",
    )


@unit_api_bp.route("/estimators", methods=["GET"])
def get_all_estimators() -> ResponseReturnValue:
    estimator_dir = ESTIMATOR_PATH

    if not estimator_dir.exists():
        return attach_cache_control(jsonify({}), max_age=10)

    all_estimators: dict[str, list[dict[str, Any]]] = {}
    # Keep each device's active selection consistent throughout this response.
    active_names: dict[str, object] = {}

    with local_persistent_storage("active_estimators") as cache:
        for file in sorted(estimator_dir.glob("*/*.yaml")):
            try:
                device = file.parent.name
                estimator = to_builtins(yaml_decode(file.read_bytes(), type=AllEstimators))
                if device not in active_names:
                    active_names[device] = cache.get(device)
                estimator["is_active"] = active_names[device] == estimator.get("estimator_name")
                estimator["pioreactor_unit"] = HOSTNAME
                estimator["device"] = device
                if device in all_estimators:
                    all_estimators[device].append(estimator)
                else:
                    all_estimators[device] = [estimator]
            except Exception as e:
                publish_to_error_log(f"Error reading estimator `{file.stem}`: {e}", "get_all_estimators")

    return attach_cache_control(jsonify(all_estimators), max_age=10)


@unit_api_bp.route("/zipped_calibrations", methods=["GET"])
def get_zipped_calibrations() -> ResponseReturnValue:
    calibration_dir = _require_calibration_directory()

    buffer = BytesIO()

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for file_path in sorted(calibration_dir.rglob("*.yaml")):
            if file_path.is_file():
                arc_name = file_path.relative_to(calibration_dir)
                zip_file.write(str(file_path), arcname=str(arc_name))

    # Move the cursor to the beginning of the buffer
    buffer.seek(0)

    # Return the file using send_file
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"{HOSTNAME}_calibrations.zip",  # Name shown to the user
        mimetype="application/zip",
    )


@unit_api_bp.route("/zipped_dot_pioreactor", methods=["GET"])
def get_zipped_dot_pioreactor() -> ResponseReturnValue:
    """Create and return a ZIP of the entire DOT_PIOREACTOR directory.

    Notes:
    - Respects DISALLOW_UI_FILE_SYSTEM flag for parity with directory browsing.
    - Uses a temp file on disk to avoid holding large zips in memory.
    - Zips all contents recursively with paths relative to DOT_PIOREACTOR.
    """
    if (get_dot_pioreactor_path() / "DISALLOW_UI_FILE_SYSTEM").is_file():
        abort_with(
            403,
            "DISALLOW_UI_FILE_SYSTEM is present",
            cause="File system access is disabled on this unit.",
            remediation="Remove DISALLOW_UI_FILE_SYSTEM or export files locally via SSH.",
        )

    base_dir = get_dot_pioreactor_path().resolve()

    tmp = NamedTemporaryFile(prefix=f"{HOSTNAME}_dot_pioreactor_", suffix=".zip", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()  # will write to this path below

    exported_at = current_utc_timestamp()
    leader_hostname = ""
    try:
        leader_hostname = get_leader_hostname()
    except Exception:
        # avoid failing the export if the leader hostname can't be resolved
        leader_hostname = "unknown"

    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            # Skip database backups: this unit's own, and copies from its leaders.
            storage_dir = base_dir / "storage"
            for path in sorted(base_dir.rglob("*")):
                if not path.exists():
                    continue
                # Current invariant: exports never include content reached
                # through a symlink that escapes DOT_PIOREACTOR.
                if not path.resolve().is_relative_to(base_dir):
                    continue
                if path.parent == storage_dir and path.name.endswith(".sqlite.backup"):
                    continue
                # Store paths inside the archive relative to DOT_PIOREACTOR
                arcname = path.relative_to(base_dir)
                is_camera_jpeg = arcname.suffix.lower() in (".jpg", ".jpeg") and arcname.is_relative_to(
                    CAMERA_STILLS_RELATIVE_DIR
                )
                try:
                    zf.write(path, arcname, compress_type=zipfile.ZIP_STORED if is_camera_jpeg else None)
                except Exception as e:
                    publish_to_error_log(f"Failed to add {path} to zip: {e}", "zipped_dot_pioreactor")

            metadata = {
                "metadata_version": 1,
                "name": HOSTNAME,
                "leader_hostname": leader_hostname,
                "is_leader": HOSTNAME == leader_hostname,
                "app_version": __version__,
                "exported_at_utc": exported_at,
            }
            zf.writestr("pioreactor_export_metadata.json", json.dumps(metadata))

        @after_this_request
        def cleanup_temp_file(response: Response) -> Response:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            return response

        return send_file(
            str(tmp_path),
            as_attachment=True,
            download_name=f"{HOSTNAME}_dot_pioreactor.zip",
            mimetype="application/zip",
        )
    finally:
        pass


@unit_api_bp.route("/import_zipped_dot_pioreactor", methods=["POST"])
def import_dot_pioreactor_from_zip() -> ResponseReturnValue:
    """
    Import a zipped `DOT_PIOREACTOR` archive into this unit.

    Multipart form-data body:
    - `archive`: zip file created by the zipped DOT_PIOREACTOR export endpoint.
    """
    task_name = "import_zipped_dot_pioreactor"
    publish_to_log("Starting import of zipped DOT_PIOREACTOR archive", task_name, "INFO")

    if whoami.is_testing_env():
        return Response(status=202)

    disallow_file = get_dot_pioreactor_path() / "DISALLOW_UI_FILE_SYSTEM"
    if disallow_file.is_file():
        publish_to_error_log(f"Import blocked because {disallow_file} is present", task_name)
        abort_with(
            403,
            "DISALLOW_UI_FILE_SYSTEM is present",
            cause="File system operations are disabled on this unit.",
            remediation="Remove DISALLOW_UI_FILE_SYSTEM or run the import locally via SSH.",
        )

    if _task_is_locked("import-dot-pioreactor-lock"):
        return _locked_task_response("import-dot-pioreactor-lock")

    uploaded = request.files.get("archive")
    if uploaded is None or uploaded.filename == "":
        publish_to_error_log("No archive uploaded in import request", task_name)
        abort_with(
            400,
            "No archive uploaded",
            cause="Missing 'archive' file in multipart form-data.",
            remediation="Upload a zip file using the 'archive' field.",
        )

    tmp = NamedTemporaryFile(prefix="import_dot_pioreactor_", suffix=".zip", delete=False)
    tmp_path = Path(tmp.name)
    publish_to_log(f"Saving uploaded archive to temporary file {tmp_path}", task_name, "DEBUG")
    uploaded.save(tmp_path)
    tmp.close()
    try:
        tmp_path.chmod(0o640)
    except OSError as exc:
        publish_to_error_log(f"Failed to set permissions on {tmp_path}: {exc}", task_name)

    try:
        metadata = tasks.validate_dot_pioreactor_archive(tmp_path, HOSTNAME)
    except ValueError as exc:
        publish_to_error_log(f"Zip validation failed: {exc}", task_name)
        tmp_path.unlink(missing_ok=True)
        abort_with(
            400,
            str(exc),
            cause="Zip archive failed validation.",
            remediation="Ensure the archive is a valid Pioreactor export and retry.",
        )
    except zipfile.BadZipFile:
        publish_to_error_log("Uploaded file is not a valid zip archive", task_name)
        tmp_path.unlink(missing_ok=True)
        abort_with(
            400,
            "Uploaded file is not a valid zip archive",
            cause="Archive could not be read as a zip file.",
            remediation="Upload a valid .zip file.",
        )
    except Exception as exc:
        publish_to_error_log(f"Failed to inspect uploaded archive: {exc}", task_name)
        tmp_path.unlink(missing_ok=True)
        abort_with(
            500,
            "Failed to inspect uploaded archive",
            cause="Unexpected error while inspecting the uploaded archive.",
            remediation="Check server logs and retry with a fresh export.",
        )

    if metadata is None:
        publish_to_log(
            "Archive missing metadata file, assuming legacy export without host validation",
            task_name,
            "DEBUG",
        )
    else:
        exported_name = metadata.get("name")
        publish_to_log(
            f"Loaded archive metadata for unit {exported_name or 'unknown'}",
            task_name,
            "DEBUG",
        )

    base_dir = get_dot_pioreactor_path().resolve()
    publish_to_log(f"Resolved DOT_PIOREACTOR base directory to {base_dir}", task_name, "DEBUG")

    try:
        task = tasks.import_dot_pioreactor_archive(str(tmp_path))
    except HueyException as exc:
        publish_to_error_log(f"Failed to enqueue import task: {exc}", task_name)
        tmp_path.unlink(missing_ok=True)
        abort_with(
            500,
            "Failed to enqueue import task",
            cause="Huey queue rejected the import task.",
            remediation="Check Huey worker status and retry.",
        )
    except Exception as exc:  # pragma: no cover - unexpected failure
        publish_to_error_log(f"Failed to enqueue import task: {exc}", task_name)
        tmp_path.unlink(missing_ok=True)
        abort_with(
            500,
            "Failed to enqueue import task",
            cause="Unexpected error while enqueueing the import task.",
            remediation="Check server logs and retry.",
        )

    publish_to_log("Import task submitted to Huey", task_name, "DEBUG")
    return create_task_response(task)


@unit_api_bp.route("/calibrations/<device>", methods=["GET"])
def get_calibrations_by_device(device: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    calibration_dir = CALIBRATION_PATH / device

    if not calibration_dir.exists():
        abort_with(
            404,
            "Calibration directory does not exist.",
            cause="Calibration storage directory is missing on disk.",
            remediation="Create the calibration directory or restore from backup.",
        )

    calibrations: list[dict[str, Any]] = []

    with local_persistent_storage("active_calibrations") as c:
        active_calibration_name = c.get(device)
        for file in sorted(calibration_dir.glob("*.yaml")):
            try:
                cal = to_builtins(yaml_decode(file.read_bytes(), type=AllCalibrations))
                cal["is_active"] = active_calibration_name == cal["calibration_name"]
                cal["pioreactor_unit"] = HOSTNAME
                _label_calibration(cal, device)
                calibrations.append(cal)
            except Exception as e:
                publish_to_error_log(
                    f"Error reading {device_label(device)} calibration `{file.stem}`: {e}",
                    "get_calibrations_by_device",
                )

    return attach_cache_control(jsonify(calibrations), max_age=10)


@unit_api_bp.route("/calibrations/<device>/<calibration_name>", methods=["GET"])
def get_calibration(device: str, calibration_name: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(calibration_name, "calibration_name")
    calibration_path = CALIBRATION_PATH / device / f"{calibration_name}.yaml"

    if not calibration_path.exists():
        abort_with(
            404,
            "Calibration file does not exist.",
            cause=f"Calibration '{calibration_name}' missing for device '{device_label(device)}'.",
            remediation="List available calibrations for the device and retry.",
        )

    with local_persistent_storage("active_calibrations") as c:
        try:
            cal = to_builtins(yaml_decode(calibration_path.read_bytes(), type=AllCalibrations))
            cal["is_active"] = c.get(device) == cal["calibration_name"]
            cal["pioreactor_unit"] = HOSTNAME
            _label_calibration(cal, device)
            return attach_cache_control(jsonify(cal), max_age=10)
        except Exception as e:
            publish_to_error_log(
                f"Error reading {device_label(device)} calibration `{calibration_path.stem}`: {e}",
                "get_calibration",
            )
            abort_with(
                500,
                "Failed to read calibration file.",
                cause="Unable to parse calibration YAML.",
                remediation="Check calibration file contents or re-upload the calibration.",
            )


@unit_api_bp.route("/estimators/<device>", methods=["GET"])
def get_estimators_by_device(device: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    estimator_dir = ESTIMATOR_PATH / device

    if not estimator_dir.exists():
        return attach_cache_control(jsonify([]), max_age=10)

    estimators: list[dict[str, Any]] = []
    with local_persistent_storage("active_estimators") as c:
        active_estimator_name = c.get(device)
        for file in sorted(estimator_dir.glob("*.yaml")):
            try:
                estimator = to_builtins(yaml_decode(file.read_bytes(), type=AllEstimators))
                estimator["is_active"] = active_estimator_name == estimator.get("estimator_name")
                estimator["pioreactor_unit"] = HOSTNAME
                estimator["device"] = device
                estimators.append(estimator)
            except Exception as e:
                publish_to_error_log(f"Error reading {file.stem}: {e}", "get_estimators_by_device")

    return attach_cache_control(jsonify(estimators), max_age=10)


@unit_api_bp.route("/estimators/<device>/<estimator_name>", methods=["GET"])
def get_estimator(device: str, estimator_name: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(estimator_name, "estimator_name")
    estimator_path = ESTIMATOR_PATH / device / f"{estimator_name}.yaml"

    if not estimator_path.exists():
        _abort_missing_estimator(device, estimator_name)

    with local_persistent_storage("active_estimators") as c:
        try:
            estimator = to_builtins(yaml_decode(estimator_path.read_bytes(), type=AllEstimators))
            estimator["is_active"] = c.get(device) == estimator.get("estimator_name")
            estimator["pioreactor_unit"] = HOSTNAME
            estimator["device"] = device
            return attach_cache_control(jsonify(estimator), max_age=10)
        except Exception as e:
            publish_to_error_log(f"Error reading estimator `{estimator_path.stem}`: {e}", "get_estimator")
            abort_with(
                500,
                "Failed to read estimator file.",
                cause="Unable to parse estimator YAML.",
                remediation="Check estimator file contents or re-upload the estimator.",
            )


@unit_api_bp.route("/active_calibrations/<device>/<calibration_name>", methods=["PATCH"])
def set_active_calibration(device: str, calibration_name: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(calibration_name, "calibration_name")
    calibration_path = CALIBRATION_PATH / device / f"{calibration_name}.yaml"
    # Current invariant: an active calibration pointer always references a file on disk.
    if not calibration_path.is_file():
        abort_with(
            404,
            description=f"Calibration '{calibration_name}' not found for device '{device_label(device)}'.",
            cause="Calibration file is missing from disk.",
            remediation="List available calibrations for this device and retry.",
        )

    with local_persistent_storage("active_calibrations") as c:
        c[device] = calibration_name

    return {"status": "success"}, 200


@unit_api_bp.route("/active_calibrations/<device>", methods=["DELETE"])
def remove_active_status_calibration(device: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    with local_persistent_storage("active_calibrations") as c:
        if device in c:
            c.pop(device)

    return {"status": "success"}, 200


@unit_api_bp.route("/active_estimators/<device>/<estimator_name>", methods=["PATCH"])
def set_active_estimator(device: str, estimator_name: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(estimator_name, "estimator_name")
    estimator_path = ESTIMATOR_PATH / device / f"{estimator_name}.yaml"
    # Current invariant: an active estimator pointer always references a file on disk.
    if not estimator_path.is_file():
        _abort_missing_estimator(device, estimator_name)

    with local_persistent_storage("active_estimators") as c:
        c[device] = estimator_name

    return {"status": "success"}, 200


@unit_api_bp.route("/active_estimators/<device>", methods=["DELETE"])
def remove_active_status_estimator(device: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    with local_persistent_storage("active_estimators") as c:
        if device in c:
            c.pop(device)

    return {"status": "success"}, 200


@unit_api_bp.route("/estimators/<device>/<estimator_name>", methods=["DELETE"])
def delete_estimator(device: str, estimator_name: str) -> ResponseReturnValue:
    _validate_storage_path_component(device, "device")
    _validate_storage_path_component(estimator_name, "estimator_name")
    estimator_path = ESTIMATOR_PATH / device / f"{estimator_name}.yaml"

    if not estimator_path.exists():
        _abort_missing_estimator(device, estimator_name)

    try:
        estimator_path.unlink()
        with local_persistent_storage("active_estimators") as cache:
            if cache.get(device) == estimator_name:
                cache.pop(device)

        response = jsonify(
            {"msg": f"Estimator '{estimator_name}' for device '{device}' deleted successfully."}
        )
        response.status_code = 200
        return response
    except Exception as e:
        publish_to_error_log(f"Error deleting estimator: {e}", "delete_estimator")
        abort_with(
            500,
            description="Failed to delete estimator.",
            cause="Unable to delete estimator file.",
            remediation="Check file permissions and server logs.",
        )


@unit_api_bp.route("/pumps", methods=["GET", "POST"])
def unit_pumps() -> ResponseReturnValue:
    from pioreactor.pump_registry import inventory

    if request.method == "POST":
        change = decode_request_body(structs.PumpChange)
        task = tasks.change_pump(change.action, change.pump_id, change.values)
        try:
            error = task.get(blocking=True, timeout=10)
        except HueyException:
            abort_with(503, "Could not verify the pump update. Refresh Inventory before retrying.")
        if error:
            abort_with(400, error)
    return attach_cache_control(jsonify(inventory()), max_age=0)
