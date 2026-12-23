# -*- coding: utf-8 -*-
import configparser
import gzip
import ipaddress
import math
import re
import shutil
import sqlite3
import tempfile
import typing as t
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from flask import Blueprint
from flask import jsonify
from flask import request
from flask import Response
from flask import send_file
from flask.typing import ResponseReturnValue
from huey.exceptions import HueyException
from huey.exceptions import TaskException
from msgspec import convert
from msgspec import DecodeError
from msgspec import Raw
from msgspec import to_builtins
from msgspec import UNSET
from msgspec import ValidationError
from msgspec.json import decode as json_decode
from msgspec.json import encode
from msgspec.yaml import decode as yaml_decode
from pioreactor import structs
from pioreactor.config import build_config
from pioreactor.config import ConfigParserMod
from pioreactor.config import get_leader_hostname
from pioreactor.config import normalize_ini_text
from pioreactor.config import remove_config_values_in_file
from pioreactor.experiment_profiles.profile_struct import Profile
from pioreactor.experiment_profiles.validate import validate_profile
from pioreactor.http_response import decode_unit_api_error_payload
from pioreactor.models import get_registered_models
from pioreactor.mureq import HTTPErrorStatus
from pioreactor.mureq import HTTPException
from pioreactor.mureq import Response as MureqResponse
from pioreactor.mureq import yield_response
from pioreactor.paths import get_dot_pioreactor_path
from pioreactor.paths import get_run_pioreactor_path
from pioreactor.pubsub import create_client
from pioreactor.pubsub import create_webserver_path
from pioreactor.pubsub import delete_from_unit
from pioreactor.pubsub import get_from
from pioreactor.pubsub import get_from_unit
from pioreactor.pubsub import patch_into_unit
from pioreactor.pubsub import post_into_unit
from pioreactor.pubsub import publish
from pioreactor.pubsub import put_into_unit
from pioreactor.pubsub import QOS
from pioreactor.release_archive import ReleaseArchiveVerificationError
from pioreactor.release_archive import verify_release_archive
from pioreactor.structs import CalibrationBase
from pioreactor.structs import Dataset
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.networking import is_using_local_access_point
from pioreactor.utils.networking import resolve_to_address
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.utils.timing import to_iso_format
from pioreactor.web import cache
from pioreactor.web import fanout
from pioreactor.web import tasks
from pioreactor.web.app import get_all_units
from pioreactor.web.app import get_all_workers
from pioreactor.web.app import get_all_workers_in_experiment
from pioreactor.web.app import HOSTNAME
from pioreactor.web.app import logger
from pioreactor.web.app import modify_app_db
from pioreactor.web.app import msg_to_JSON
from pioreactor.web.app import publish_to_error_log
from pioreactor.web.app import publish_to_experiment_log
from pioreactor.web.app import publish_to_log
from pioreactor.web.app import query_app_db
from pioreactor.web.app import query_temp_local_metadata_db
from pioreactor.web.config_secrets import MASK
from pioreactor.web.config_secrets import redact_config
from pioreactor.web.config_secrets import redact_merged
from pioreactor.web.config_secrets import restore_config
from pioreactor.web.plugin_registry import registered_api_routes
from pioreactor.web.utils import abort_with
from pioreactor.web.utils import abort_with_payload
from pioreactor.web.utils import attach_cache_control
from pioreactor.web.utils import create_task_response
from pioreactor.web.utils import decode_request_body
from pioreactor.web.utils import decode_ui_descriptor
from pioreactor.web.utils import DelayedResponseReturnValue
from pioreactor.web.utils import is_valid_unix_filename
from pioreactor.web.utils import load_automation_descriptors
from pioreactor.web.utils import load_background_job_descriptors
from pioreactor.web.utils import load_settings_collection_descriptors
from pioreactor.web.utils import read_requested_clock_time
from pioreactor.web.utils import validate_sqlite_identifier
from pioreactor.web.utils import wait_for_bool_task_result
from pioreactor.whoami import is_testing_env
from pioreactor.whoami import UNIVERSAL_EXPERIMENT
from pioreactor.whoami import UNIVERSAL_IDENTIFIER
from werkzeug.exceptions import HTTPException as WerkzeugHTTPException
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import safe_join
from werkzeug.utils import secure_filename


AllCalibrations = structs.subclass_union(CalibrationBase)

api_bp = Blueprint("api", __name__, url_prefix="/api")

EXPERIMENT_TAG_SEPARATOR = "\x1f"
STAGED_RELEASE_ARCHIVE_PREFIX = "pioreactor_update_archive_"
MAX_RECENT_LOG_LINES = 100
MAX_TIME_SERIES_LOOKBACK_HOURS = 1_000_000
MAX_TIME_SERIES_TARGET_POINTS = 1_000_000
MIN_TIME_SERIES_GZIP_BYTES = 1024

TimeSeriesDataSource = t.Literal[
    "growth_rates",
    "temperature_readings",
    "od_readings_filtered",
    "od_readings",
    "od_readings_fused",
    "raw_od_readings",
    "liquid_volumes",
    "alt_media_fractions",
]
TIME_SERIES_SOURCE_CONFIG: dict[TimeSeriesDataSource, tuple[str, int, bool]] = {
    "growth_rates": ("rate", 5, False),
    "temperature_readings": ("temperature_c", 2, False),
    "od_readings_filtered": ("normalized_od_reading", 7, False),
    "od_readings": ("od_reading", 7, True),
    "od_readings_fused": ("od_reading", 7, False),
    "raw_od_readings": ("od_reading", 7, True),
    "liquid_volumes": ("liquid_volume", 7, False),
    "alt_media_fractions": ("alt_media_fraction", 7, False),
}

for rule, options, view_func in registered_api_routes():
    api_bp.add_url_rule(rule, view_func=view_func, **options)


def as_json_response(json: str | bytes) -> Response:
    return Response(json, mimetype="application/json")


def time_series_response(data: str | bytes) -> Response:
    response = as_json_response(data)
    body = response.get_data()
    encodings = request.accept_encodings
    # Identity is acceptable by default unless the client excludes it explicitly or via '*'.
    identity_allowed = encodings["identity"] > 0 or encodings.find("identity") == -1
    prefers_gzip = encodings.best_match(("gzip", "identity")) == "gzip"
    if prefers_gzip and (len(body) >= MIN_TIME_SERIES_GZIP_BYTES or not identity_allowed):
        response.set_data(gzip.compress(body, compresslevel=1, mtime=0))
        response.headers["Content-Encoding"] = "gzip"
    elif not identity_allowed:
        return Response(status=406, headers={"Vary": "Accept-Encoding"})

    response.vary.add("Accept-Encoding")
    return attach_cache_control(response)


def time_series_cutoff_timestamp(experiment: str, cutoff_timestamp: str) -> str:
    """Clamp the lookback to experiment start, retaining lookback for missing experiments."""
    row = query_app_db("SELECT started_at FROM experiments WHERE experiment=?", (experiment,), one=True)
    if row is None:
        return cutoff_timestamp
    assert isinstance(row, dict)
    return max(cutoff_timestamp, row["started_at"])


def query_time_series_points(ordered_query: str, args: tuple[t.Any, ...]) -> Raw:
    """Encode an ordered (x, y) query as one JSON array without building a Python dict per point."""
    # SQLite's 15 significant digits cover eight integer digits plus our seven decimal places.
    # Use 17 digits for larger doubles and match msgspec's JSON null for infinities.
    row = query_app_db(
        f"""
        SELECT CAST(json_group_array(
            json_object('x', x, 'y', CASE
                WHEN abs(y) < 1e8 THEN y
                WHEN abs(y) < ? THEN json(printf('%!.17g', y))
            END)
        ) AS BLOB) AS points
        FROM ({ordered_query})
        """,
        (math.inf, *args),
        one=True,
    )
    assert isinstance(row, dict)
    return Raw(row["points"])


def query_time_series_from_database(
    experiment: str,
    data_source: TimeSeriesDataSource,
    lookback_hours: float,
    target_points: int,
    pioreactor_unit: str | None,
) -> bytes:
    """Return temporally even chart data using each source's composite time-series index."""
    value_column, rounding_digits, partition_by_channel = TIME_SERIES_SOURCE_CONFIG[data_source]
    index = f"{data_source}_ix"
    end = current_utc_datetime()
    end_timestamp = to_iso_format(end)
    cutoff_timestamp = time_series_cutoff_timestamp(
        experiment, to_iso_format(end - timedelta(hours=lookback_hours))
    )

    if pioreactor_unit is not None:
        units = [pioreactor_unit]
    else:
        unit_rows = query_app_db(
            f"""
            WITH RECURSIVE units(pioreactor_unit) AS (
                SELECT MIN(pioreactor_unit)
                FROM {data_source} INDEXED BY {index}
                WHERE experiment=?
                UNION ALL
                SELECT (
                    SELECT MIN(t.pioreactor_unit)
                    FROM {data_source} AS t INDEXED BY {index}
                    WHERE t.experiment=?
                      AND t.pioreactor_unit > units.pioreactor_unit
                )
                FROM units
                WHERE pioreactor_unit IS NOT NULL
            )
            SELECT pioreactor_unit
            FROM units
            WHERE pioreactor_unit IS NOT NULL
            """,
            (experiment, experiment),
        )
        assert isinstance(unit_rows, list)
        units = [row["pioreactor_unit"] for row in unit_rows]

    series: list[tuple[str, int | None]]
    if partition_by_channel:
        series = [(unit, channel) for unit in units for channel in (1, 2, 3, 4)]
    else:
        series = [(unit, None) for unit in units]

    response_series: list[str] = []
    response_data: list[Raw] = []

    # Table, column, and index names above come only from TIME_SERIES_SOURCE_CONFIG.
    for unit, channel in series:
        channel_filter = "AND channel=?" if partition_by_channel else ""
        channel_args: tuple[t.Any, ...] = (channel,) if partition_by_channel else ()
        series_filter = f"""
            FROM {data_source} INDEXED BY {index}
            WHERE experiment=?
              AND pioreactor_unit=?
              {channel_filter}
              AND timestamp > ?
              AND timestamp <= ?
            ORDER BY timestamp, rowid
        """
        series_args = (experiment, unit, *channel_args, cutoff_timestamp, end_timestamp)

        # Count before fetching: most series exceed target_points, and those rows would be discarded.
        probe = query_app_db(
            f"""
            SELECT COUNT(*) AS n, MIN(timestamp) AS first_timestamp
            FROM (SELECT timestamp {series_filter} LIMIT ?)
            """,
            (*series_args, target_points + 1),
            one=True,
        )
        assert isinstance(probe, dict)

        if probe["n"] == 0:
            continue

        if probe["n"] <= target_points:
            points = query_time_series_points(
                f"""
                SELECT timestamp AS x,
                       round({value_column}, ?) AS y
                {series_filter}
                LIMIT ?
                """,
                (rounding_digits, *series_args, target_points),
            )
        else:
            last_row = query_app_db(
                f"""
                SELECT timestamp AS x,
                       round({value_column}, ?) AS y
                FROM {data_source} INDEXED BY {index}
                WHERE experiment=?
                  AND pioreactor_unit=?
                  {channel_filter}
                  AND timestamp > ?
                  AND timestamp <= ?
                ORDER BY timestamp DESC, rowid DESC
                LIMIT 1
                """,
                (
                    rounding_digits,
                    experiment,
                    unit,
                    *channel_args,
                    cutoff_timestamp,
                    end_timestamp,
                ),
                one=True,
            )
            assert isinstance(last_row, dict)

            if target_points == 1:
                points = Raw(encode([last_row]))
            else:
                last_timestamp = last_row["x"]
                # Several targets can fall in the same gap. IN returns the next reading only once.
                points = query_time_series_points(
                    f"""
                    WITH RECURSIVE targets(i, target_timestamp) AS (
                        SELECT 0, ?
                        UNION ALL
                        SELECT i + 1,
                               CASE
                                   WHEN i + 1 = ? - 1 THEN ?
                                   ELSE strftime(
                                       '%Y-%m-%dT%H:%M:%fZ',
                                       julianday(?) + (
                                           (julianday(?) - julianday(?)) * (i + 1) / (? - 1)
                                       )
                                   )
                               END
                        FROM targets
                        WHERE i + 1 < ?
                    )
                    SELECT t.timestamp AS x,
                           round(t.{value_column}, ?) AS y
                    FROM {data_source} AS t
                    WHERE t.rowid IN (
                        SELECT (
                            SELECT s.rowid
                            FROM {data_source} AS s INDEXED BY {index}
                            WHERE s.experiment=?
                              AND s.pioreactor_unit=?
                              {channel_filter}
                              AND s.timestamp >= targets.target_timestamp
                              AND s.timestamp <= ?
                            ORDER BY s.timestamp, s.rowid
                            LIMIT 1
                        )
                        FROM targets
                    )
                    ORDER BY t.timestamp, t.rowid
                    """,
                    (
                        probe["first_timestamp"],
                        target_points,
                        last_timestamp,
                        probe["first_timestamp"],
                        last_timestamp,
                        probe["first_timestamp"],
                        target_points,
                        target_points,
                        rounding_digits,
                        experiment,
                        unit,
                        *channel_args,
                        last_timestamp,
                    ),
                )

        response_series.append(f"{unit}-{channel}" if partition_by_channel else unit)
        response_data.append(points)

    return encode({"series": response_series, "data": response_data})


def _parse_experiment_tags(raw_tags: str | None) -> list[str]:
    if not raw_tags:
        return []

    return [tag for tag in raw_tags.split(EXPERIMENT_TAG_SEPARATOR) if tag]


def _validate_experiment_name(raw_experiment_name: object) -> str:
    disallowed_characters = "#$%+/?\\"

    if not isinstance(raw_experiment_name, str) or not raw_experiment_name:
        abort_with(
            400,
            "Experiment name is required",
            cause="Request JSON missing 'experiment'.",
            remediation="Provide an experiment name in the 'experiment' field.",
        )

    if len(raw_experiment_name) >= 200:  # just too big
        abort_with(
            400,
            "Experiment name is too long",
            cause="Experiment name exceeds 199 characters.",
            remediation="Shorten the experiment name to under 200 characters.",
        )

    if raw_experiment_name.lower() == "current":  # too much API rework
        abort_with(
            400,
            "Experiment name cannot be 'current'",
            cause="'current' is a reserved experiment identifier.",
            remediation="Choose a different experiment name.",
        )

    if raw_experiment_name.startswith("_testing"):  # jobs won't run as expected
        abort_with(
            400,
            "Experiment name cannot start with '_testing'",
            cause="Experiment names starting with '_testing' are reserved.",
            remediation="Choose a name that does not start with '_testing'.",
        )

    if any(character in raw_experiment_name for character in disallowed_characters):
        abort_with(
            400,
            "Experiment name cannot contain special characters (#, $, %, +, /, ?, \\)",
            cause="Experiment name contains disallowed characters.",
            remediation="Use letters, digits, spaces, dots, dashes, or underscores.",
        )

    return raw_experiment_name


def _normalize_experiment_tags(raw_tags: object) -> list[str]:
    if raw_tags is None:
        return []

    if not isinstance(raw_tags, list):
        abort_with(
            400,
            "Invalid tags payload",
            cause="Expected 'tags' to be a JSON array of strings.",
            remediation="Submit tags as a JSON array, for example ['project-a', 'screening'].",
        )

    normalized_tags: list[str] = []
    seen_tags: set[str] = set()

    for raw_tag in raw_tags:
        if not isinstance(raw_tag, str):
            abort_with(
                400,
                "Invalid tag value",
                cause="Each tag must be a string.",
                remediation="Remove non-string tag values and retry.",
            )

        tag = raw_tag.strip()
        if not tag:
            continue

        casefolded_tag = tag.casefold()
        if casefolded_tag in seen_tags:
            continue

        normalized_tags.append(tag)
        seen_tags.add(casefolded_tag)

    return normalized_tags


def _serialize_experiment_row(row: dict[str, t.Any]) -> dict[str, t.Any]:
    serialized_row = dict(row)
    serialized_row["worker_count"] = int(serialized_row.get("worker_count") or 0)
    serialized_row["tags"] = _parse_experiment_tags(serialized_row.get("tags"))
    return serialized_row


def _serialize_experiment_rows(rows: list[dict[str, t.Any]] | None) -> list[dict[str, t.Any]]:
    return [_serialize_experiment_row(row) for row in (rows or [])]


def _get_experiment_metadata_query(source: str) -> str:
    return f"""
        WITH worker_counts AS (
            SELECT
                a.experiment,
                count(a.pioreactor_unit) AS worker_count
            FROM experiment_worker_assignments a
            JOIN workers w
                ON a.pioreactor_unit = w.pioreactor_unit
            GROUP BY a.experiment
        ),
        experiment_tags_grouped AS (
            SELECT
                experiment,
                group_concat(tag, '{EXPERIMENT_TAG_SEPARATOR}') AS tags
            FROM (
                SELECT experiment, tag
                FROM experiment_tags
                ORDER BY experiment, created_at, rowid
            )
            GROUP BY experiment
        )
        SELECT
            e.experiment,
            e.created_at,
            e.started_at,
            e.description,
            round((strftime('%s','now') - strftime('%s', e.started_at))/60/60, 0) AS delta_hours,
            COALESCE(worker_counts.worker_count, 0) AS worker_count,
            experiment_tags_grouped.tags
        FROM {source} e
        LEFT JOIN worker_counts
            ON e.experiment = worker_counts.experiment
        LEFT JOIN experiment_tags_grouped
            ON e.experiment = experiment_tags_grouped.experiment
    """


def _get_experiment_metadata(experiment: str) -> dict[str, t.Any] | None:
    result = query_app_db(
        _get_experiment_metadata_query("experiments")
        + """
        WHERE e.experiment = ?
        """,
        (experiment,),
        one=True,
    )
    if result is None:
        return None
    assert isinstance(result, dict)
    return _serialize_experiment_row(result)


def abort_with_worker_error(response: MureqResponse | None, fallback_error: str) -> t.NoReturn:
    payload = decode_unit_api_error_payload(response)
    if payload is not None:
        abort_with_payload(payload)

    if response is not None:
        abort_with(
            502,
            f"{fallback_error} (HTTP {response.status_code}).",
            cause="The worker returned an invalid error response.",
            remediation="Check the worker logs and retry.",
        )

    abort_with(
        502,
        fallback_error,
        cause="The worker could not be reached.",
        remediation="Check that the worker is online and retry.",
    )


UNIT_CONFIG_HISTORY_PREFIX = "unit_config.ini::"


def _get_shared_config_path() -> Path:
    return get_dot_pioreactor_path() / "config.ini"


def _get_leader_unit_specific_config_path() -> Path:
    return get_dot_pioreactor_path() / "unit_config.ini"


def _read_text(path: Path, *, allow_missing: bool = False) -> str:
    if not path.exists():
        if allow_missing:
            return ""
        raise FileNotFoundError(f"{path.name} is missing.")
    return path.read_text(encoding="utf-8")


def _unit_specific_history_key(pioreactor_unit: str) -> str:
    return f"{UNIT_CONFIG_HISTORY_PREFIX}{pioreactor_unit}"


def _legacy_unit_specific_history_key(pioreactor_unit: str) -> str:
    return f"config_{pioreactor_unit}.ini"


def _insert_config_history_snapshot(filename: str, data: str) -> None:
    modify_app_db(
        "INSERT INTO config_files_histories(timestamp,filename,data) VALUES(?,?,?)",
        (current_utc_timestamp(), filename, data),
    )


def _render_leader_merged_config() -> dict[str, dict[str, str]]:
    config = build_config(
        redact_config(_read_text(_get_shared_config_path())),
        redact_config(_read_text(_get_leader_unit_specific_config_path(), allow_missing=True)),
    )
    return config.as_dict()


def _validate_shared_config(code: str) -> str:
    normalized = normalize_ini_text(code)
    config = ConfigParserMod()
    config.read_string(normalized)

    missing_fields = [
        f"[{section}] {option}"
        for section, option in (
            ("cluster.topology", "leader_hostname"),
            ("cluster.topology", "leader_address"),
            ("mqtt", "broker_address"),
        )
        if not config.get(section, option, fallback="")
    ]
    if missing_fields:
        raise ValueError(f"Missing required field(s): {', '.join(missing_fields)}")

    leader_hostname = config.get("cluster.topology", "leader_hostname")
    if leader_hostname != HOSTNAME:
        raise ValueError(
            f"[cluster.topology] leader_hostname must match this unit's hostname ({HOSTNAME}); "
            f"got {leader_hostname}."
        )

    if config.get("cluster.topology", "leader_address").startswith("http") or config.get(
        "mqtt", "broker_address"
    ).startswith("http"):
        abort_with(400, "Don't start addresses with http:// or https://")

    return normalized


def _build_single_file_multipart(
    field_name: str, filename: str, content_type: str, payload: bytes
) -> tuple[str, bytes]:
    boundary = f"----PioreactorBoundary{uuid.uuid4().hex}"
    content_type = content_type or "application/octet-stream"
    parts = [
        f"--{boundary}\r\n".encode("utf-8"),
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
        payload,
        b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    return boundary, b"".join(parts)


def pioreactor_unit_name_is_address(pioreactor_unit: str) -> bool:
    if pioreactor_unit.lower() == "localhost":
        return True

    try:
        ipaddress.ip_address(pioreactor_unit)
        return True
    except ValueError:
        return False


def pioreactor_unit_name_can_be_persisted(pioreactor_unit: str) -> bool:
    return (
        bool(pioreactor_unit)
        and pioreactor_unit != UNIVERSAL_IDENTIFIER
        and re.fullmatch(r"^[A-Za-z0-9_-]+$", pioreactor_unit) is not None
        and not pioreactor_unit_name_is_address(pioreactor_unit)
    )


def registered_unit_or_abort(pioreactor_unit: str) -> str:
    if pioreactor_unit in get_all_units():
        return pioreactor_unit

    abort_with(
        400,
        f"Unknown Pioreactor unit: {pioreactor_unit}",
        cause="The requested unit is not registered in this cluster.",
        remediation="Choose $broadcast, the leader, or a Pioreactor unit from inventory.",
    )


def registered_worker_or_abort(pioreactor_unit: str) -> str:
    if pioreactor_unit in get_all_workers():
        return pioreactor_unit

    abort_with(
        400,
        f"Unknown Pioreactor worker: {pioreactor_unit}",
        cause="The requested worker is not registered in this cluster.",
        remediation="Choose $broadcast or a worker from inventory.",
    )


def _single_registered_unit(pioreactor_unit: str) -> list[str]:
    return [registered_unit_or_abort(pioreactor_unit)]


def _single_registered_worker(pioreactor_unit: str) -> list[str]:
    return [registered_worker_or_abort(pioreactor_unit)]


def resolve_registered_worker_address(pioreactor_unit: str) -> str:
    return resolve_to_address(registered_worker_or_abort(pioreactor_unit))


def multicast_to_unit(
    method: tasks.UnitApiMethod, pioreactor_unit: str, endpoint: str, **kwargs: t.Any
) -> t.Any:
    return tasks.multicast(method, endpoint, _single_registered_unit(pioreactor_unit), **kwargs)


def multicast_to_worker(
    method: tasks.UnitApiMethod, pioreactor_unit: str, endpoint: str, **kwargs: t.Any
) -> t.Any:
    return tasks.multicast(method, endpoint, _single_registered_worker(pioreactor_unit), **kwargs)


def _broadcast_or_multicast(
    method: tasks.UnitApiMethod, pioreactor_unit: str, endpoint: str
) -> DelayedResponseReturnValue:
    task = (
        fanout.broadcast_across_cluster(method, endpoint)
        if pioreactor_unit == UNIVERSAL_IDENTIFIER
        else multicast_to_unit(method, pioreactor_unit, endpoint)
    )
    return create_task_response(task)


def get_camera_worker_response(
    pioreactor_unit: str,
    worker_endpoint: str,
    *,
    timeout: int,
    error_message: str,
    default_content_type: str,
) -> Response:
    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            worker_endpoint,
            headers={
                name: request.headers[name]
                for name in ("If-None-Match", "If-Modified-Since")
                if name in request.headers
            },
            timeout=timeout,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, error_message)

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", default_content_type),
        headers={
            name: response.headers[name]
            for name in ("ETag", "Last-Modified", "Cache-Control")
            if name in response.headers
        },
    )


@api_bp.route("/experiments/<experiment>/cameras", methods=["GET"])
def get_camera_statuses_for_experiment(experiment: str) -> ResponseReturnValue:
    task = fanout.broadcast_across_existing_workers_ever_assigned_to_experiment(
        "GET",
        f"/unit_api/camera/experiments/{quote(experiment, safe="")}/status",
        experiment=experiment,
        timeout=5,
    )

    try:
        results = task.get(blocking=True, timeout=10) if hasattr(task, "get") else task
    except (HueyException, TaskException):
        abort_with(
            500,
            "Timed out fetching camera statuses.",
            cause="Timed out waiting for worker responses.",
            remediation="Retry the request and check worker connectivity.",
        )

    return attach_cache_control(jsonify({"cameras": results}), max_age=0)


@api_bp.route("/workers/<pioreactor_unit>/camera/experiments/<experiment>/status", methods=["GET"])
def get_camera_status_for_worker(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch camera status with $broadcast; choose a specific Pioreactor.",
            cause="Camera status media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    return get_camera_worker_response(
        pioreactor_unit,
        f"/unit_api/camera/experiments/{quote(experiment, safe="")}/status",
        timeout=10,
        error_message=f"Fetching camera status failed on {pioreactor_unit}.",
        default_content_type="application/json",
    )


@api_bp.route("/workers/<pioreactor_unit>/camera/settings", methods=["PATCH"])
def update_camera_settings_for_worker(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot update camera settings with $broadcast; choose a specific Pioreactor.",
            cause="Camera settings apply to one Pioreactor at a time.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    body = decode_request_body(structs.UpdateCameraSettingsRequest)
    return create_task_response(
        multicast_to_worker(
            "PATCH",
            pioreactor_unit,
            "/unit_api/camera/settings",
            json=to_builtins(body),
        )
    )


@api_bp.route(
    "/workers/<pioreactor_unit>/camera/focus_sessions/<session_id>/preview.jpg",
    methods=["GET"],
)
def get_camera_focus_preview_for_worker(pioreactor_unit: str, session_id: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch a camera focus preview with $broadcast; choose a specific Pioreactor.",
            cause="Camera focus previews belong to one Pioreactor.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response_stack = ExitStack()
    error_response: MureqResponse | None = None

    try:
        worker_response = response_stack.enter_context(
            yield_response(
                "GET",
                create_webserver_path(
                    resolve_registered_worker_address(pioreactor_unit),
                    f"/unit_api/camera/focus_sessions/{quote(session_id, safe="")}/preview.jpg",
                ),
                timeout=20,
            )
        )
        if 400 <= worker_response.status < 600:
            error_response = MureqResponse(
                worker_response.url,
                worker_response.status,
                worker_response.headers,
                worker_response.read(1_048_576),
            )
            raise HTTPErrorStatus(worker_response.status)
    except (HTTPErrorStatus, HTTPException):
        response_stack.close()
        abort_with_worker_error(
            error_response,
            f"Fetching camera focus preview failed on {pioreactor_unit}.",
        )
    except Exception:
        response_stack.close()
        raise

    def stream_worker_preview() -> t.Iterator[bytes]:
        try:
            while chunk := worker_response.read(64 * 1024):
                yield chunk
        finally:
            response_stack.close()

    response_headers = {}
    if content_length := worker_response.headers.get("Content-Length"):
        response_headers["Content-Length"] = content_length

    streaming_response = Response(
        stream_worker_preview(),
        status=worker_response.status,
        content_type=worker_response.headers.get("Content-Type", "image/jpeg"),
        headers=response_headers,
    )
    streaming_response.call_on_close(response_stack.close)
    return streaming_response


@api_bp.route("/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills", methods=["GET"])
def list_camera_stills_for_worker_experiment(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch camera stills with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    return get_camera_worker_response(
        pioreactor_unit,
        f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills",
        timeout=20,
        error_message=f"Fetching camera stills failed on {pioreactor_unit}.",
        default_content_type="application/json",
    )


@api_bp.route("/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills", methods=["POST"])
def capture_camera_still_for_worker_experiment(
    pioreactor_unit: str, experiment: str
) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot capture a camera still with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    return create_task_response(
        multicast_to_worker(
            "POST",
            pioreactor_unit,
            f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills",
        )
    )


@api_bp.route(
    "/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills/<image_id>.jpg", methods=["GET"]
)
def get_camera_still_for_worker_experiment(
    pioreactor_unit: str, experiment: str, image_id: str
) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch camera stills with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    return get_camera_worker_response(
        pioreactor_unit,
        f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills/{quote(image_id, safe="")}.jpg",
        timeout=20,
        error_message=f"Fetching camera still failed on {pioreactor_unit}.",
        default_content_type="image/jpeg",
    )


@api_bp.route(
    "/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills/<image_id>.jpg",
    methods=["DELETE"],
)
def delete_camera_still_for_worker_experiment(
    pioreactor_unit: str, experiment: str, image_id: str
) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot delete camera stills with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = delete_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills/{quote(image_id, safe="")}.jpg",
            timeout=20,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Deleting camera still failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route(
    "/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills/<image_id>.jpg",
    methods=["PATCH"],
)
def rename_camera_still_for_worker_experiment(
    pioreactor_unit: str, experiment: str, image_id: str
) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot rename camera stills with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    body = decode_request_body(structs.RenameCameraStillRequest)
    response: MureqResponse | None = None
    try:
        response = patch_into_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills/{quote(image_id, safe="")}.jpg",
            json=body,
            timeout=20,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Renaming camera still failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/camera/experiments/<experiment>/stills.zip", methods=["GET"])
def get_zipped_camera_stills_for_worker_experiment(
    pioreactor_unit: str, experiment: str
) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot download camera stills with $broadcast; choose a specific Pioreactor.",
            cause="Camera media routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response_stack = ExitStack()
    error_response: MureqResponse | None = None

    try:
        worker_address = resolve_registered_worker_address(pioreactor_unit)
        worker_endpoint = f"/unit_api/camera/experiments/{quote(experiment, safe="")}/stills.zip"
        worker_response = response_stack.enter_context(
            yield_response(
                "GET",
                create_webserver_path(worker_address, worker_endpoint),
                timeout=60,
            )
        )
        if 400 <= worker_response.status < 600:
            error_response = MureqResponse(
                worker_response.url,
                worker_response.status,
                worker_response.headers,
                worker_response.read(1_048_576),
            )
            raise HTTPErrorStatus(worker_response.status)
    except (HTTPErrorStatus, HTTPException):
        response_stack.close()
        abort_with_worker_error(
            error_response,
            f"Downloading camera stills failed on {pioreactor_unit}.",
        )
    except Exception:
        response_stack.close()
        raise

    def stream_worker_archive() -> t.Iterator[bytes]:
        try:
            while chunk := worker_response.read(64 * 1024):
                yield chunk
        finally:
            response_stack.close()

    response_headers = {
        "Content-Disposition": worker_response.headers.get("Content-Disposition", "attachment"),
    }
    if content_length := worker_response.headers.get("Content-Length"):
        response_headers["Content-Length"] = content_length

    streaming_response = Response(
        stream_worker_archive(),
        status=worker_response.status,
        content_type=worker_response.headers.get("Content-Type", "application/zip"),
        headers=response_headers,
    )
    streaming_response.call_on_close(response_stack.close)
    return streaming_response


@api_bp.route("/workers/<pioreactor_unit>/task_results/<task_id>", methods=["GET"])
def get_task_result_for_worker(pioreactor_unit: str, task_id: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch task result with $broadcast; choose a specific Pioreactor.",
            cause="Task result routes require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/task_results/{quote(task_id, safe="")}",
            timeout=10,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Fetching task result failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/models", methods=["GET"])
def get_models() -> ResponseReturnValue:
    """
    Return the list of supported Pioreactor models (name, version, display_name).
    """
    return attach_cache_control(jsonify({"models": list(get_registered_models().values())}))


@api_bp.route(
    "/workers/<pioreactor_unit>/jobs/stop/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
@api_bp.route(
    "/units/<pioreactor_unit>/jobs/stop/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
def stop_all_jobs_on_unit_for_experiment(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    """
    Stop all jobs for one unit, or `$broadcast`, in one experiment.

    No request body is required.
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        fanout.broadcast_across_cluster("POST", "/unit_api/jobs/stop", json={"experiment": experiment})
    else:
        multicast_to_unit("POST", pioreactor_unit, "/unit_api/jobs/stop", json={"experiment": experiment})

    return {"status": "success"}, 202


@api_bp.route(
    "/workers/<pioreactor_unit>/jobs/stop/job_name/<job_name>/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
@api_bp.route(
    "/units/<pioreactor_unit>/jobs/stop/job_name/<job_name>/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
def stop_specific_job_on_unit(
    pioreactor_unit: str,
    job_name: str,
    experiment: str,
) -> DelayedResponseReturnValue:
    """
    Stop one job on one unit in one experiment.

    No request body is required.
    """

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_cluster(
            "POST",
            "/unit_api/jobs/stop",
            json={"job_name": job_name, "experiment": experiment},
        )
    else:
        task = multicast_to_unit(
            "POST",
            pioreactor_unit,
            "/unit_api/jobs/stop",
            json={"job_name": job_name, "experiment": experiment},
        )

    return create_task_response(task)


@api_bp.route(
    "/units/<pioreactor_unit>/jobs/run/job_name/<job_name>/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
@api_bp.route(
    "/workers/<pioreactor_unit>/jobs/run/job_name/<job_name>/experiments/<experiment>",
    methods=["POST", "PATCH"],
)
def run_job_on_unit_in_experiment(
    pioreactor_unit: str,
    job_name: str,
    experiment: str,
) -> DelayedResponseReturnValue:
    """
    Runs specified job on unit.

    The body is passed to the CLI, and should look like:

    JSON body:
    {
      "options": {
        "option1": "value1",
        "option2": "value2"
      },
      "env": {},
      "args": ["arg1", "arg2"],
      "config_overrides": []
    }
    """
    request_payload = decode_request_body(structs.ArgsOptionsEnvsConfigOverrides)

    if experiment == UNIVERSAL_EXPERIMENT:
        # universal experiment, all workers
        if pioreactor_unit == UNIVERSAL_IDENTIFIER:
            assigned_workers = query_app_db(
                """
                SELECT pioreactor_unit, is_active
                FROM workers
                WHERE is_active = 1
                """
            )
            assert isinstance(assigned_workers, list)
        else:
            # universal experiment, specific worker
            worker = query_app_db(
                """
                SELECT pioreactor_unit, is_active
                FROM workers
                WHERE pioreactor_unit = ? AND is_active = 1
                """,
                (pioreactor_unit,),
                one=True,
            )
            if worker is None:
                assigned_workers = []
            else:
                assigned_workers = [worker]  # type: ignore
    else:
        if pioreactor_unit == UNIVERSAL_IDENTIFIER:
            # specific experiment, all workers
            assigned_workers = query_app_db(
                """
                SELECT a.pioreactor_unit, w.is_active
                FROM experiment_worker_assignments a
                JOIN workers w
                   on w.pioreactor_unit = a.pioreactor_unit
                WHERE experiment = ? and w.is_active = 1
                """,
                (experiment,),
            )
            assert isinstance(assigned_workers, list)
        else:
            # specific experiment, specific worker
            # check if worker is part of experiment
            worker = query_app_db(
                """
                SELECT a.pioreactor_unit, w.is_active
                FROM experiment_worker_assignments a
                JOIN workers w
                   on w.pioreactor_unit = a.pioreactor_unit
                WHERE a.experiment = ? AND w.pioreactor_unit = ? AND w.is_active = 1
                """,
                (experiment, pioreactor_unit),
                one=True,
            )
            if worker is None:
                assigned_workers = []
            else:
                assigned_workers = [worker]  # type: ignore

    if len(assigned_workers) == 0:
        if experiment == UNIVERSAL_EXPERIMENT:
            abort_with(404, f"Worker(s) {pioreactor_unit} not found or not active.")
        else:
            abort_with(
                404,
                f"Worker(s) {pioreactor_unit} not found, not active, or not assigned to experiment {experiment}.",
            )

    # Note we can include experiment in the env since we know these workers are in the experiment!

    t = tasks.multicast(
        "POST",
        f"/unit_api/jobs/run/job_name/{quote(job_name, safe="")}",
        [worker["pioreactor_unit"] for worker in assigned_workers],
        json=[
            {
                "args": request_payload.args,
                "options": request_payload.options,
                "config_overrides": request_payload.config_overrides,
                "env": request_payload.env
                | {
                    "EXPERIMENT": experiment,
                    "HOSTNAME": worker["pioreactor_unit"],
                    "TESTING": str(int(is_testing_env())),
                },
            }
            for worker in assigned_workers
        ],
    )
    return create_task_response(t)


@api_bp.route("/units/<pioreactor_unit>/jobs/running", methods=["GET"])
@api_bp.route("/workers/<pioreactor_unit>/jobs/running", methods=["GET"])
def get_jobs_running(pioreactor_unit: str) -> DelayedResponseReturnValue:
    return _broadcast_or_multicast("GET", pioreactor_unit, "/unit_api/jobs/running")


@api_bp.route("/workers/<pioreactor_unit>/blink", methods=["POST"])
def blink_worker(pioreactor_unit: str) -> ResponseReturnValue:
    """
    Ask one worker's monitor job to blink its response LED.

    No request body is required.
    """
    with create_client() as client:
        # Blink requests are transient commands; use QoS 1 so the monitor side is not capped at QoS 0.
        msg = client.publish(
            f"pioreactor/{pioreactor_unit}/{UNIVERSAL_EXPERIMENT}/monitor/commands/identify",
            1,
            qos=QOS.AT_LEAST_ONCE,
        )
        msg.wait_for_publish(timeout=2.0)
    return {"status": "accepted"}, 202


@api_bp.route(
    "/workers/<pioreactor_unit>/jobs/update/job_name/<job_name>/experiments/<experiment>",
    methods=["PATCH"],
)
@api_bp.route(
    "/units/<pioreactor_unit>/jobs/update/job_name/<job_name>/experiments/<experiment>",
    methods=["PATCH"],
)
def update_job_on_unit(pioreactor_unit: str, job_name: str, experiment: str) -> ResponseReturnValue:
    """
    Update specified job on unit. Use $broadcast for everyone.

    The body should look like:

    {
      "settings": {
        <setting1>: <value1>,
        <setting2>: <value2>
      },
    }

    Example
    ----------

    ```
     curl -X PATCH "http://localhost:4999/api/workers/pio01/jobs/update/job_name/stirring/experiments/Exp001" \
     -H "Content-Type: application/json" \
     -d '{
           "settings": {
             "target_rpm": "200"
           }
         }'
    ```
    """
    body = decode_request_body(structs.UpdateJobSettingsRequest)
    try:
        with create_client() as client:
            messages = []
            for setting, value in body.settings.items():
                messages.append(
                    client.publish(
                        f"pioreactor/{pioreactor_unit}/{experiment}/{job_name}/{setting}/set",
                        value,
                        qos=QOS.AT_LEAST_ONCE,
                    )
                )

            for message in messages:
                message.wait_for_publish(timeout=2)
    except Exception as e:
        publish_to_error_log(str(e), "update_job_on_unit")
        abort_with(400, str(e))

    return {"status": "accepted"}, 202


@api_bp.route(
    "/workers/<pioreactor_unit>/bioreactor/update/experiments/<experiment>",
    methods=["PATCH"],
)
def update_bioreactor_on_unit(pioreactor_unit: str, experiment: str) -> DelayedResponseReturnValue:
    body = decode_request_body(structs.UpdateBioreactorValuesRequest)
    if not body.values:
        abort_with(
            400,
            "Missing bioreactor values.",
            cause="Expected a JSON object under `values` with one or more bioreactor settings.",
            remediation='Submit a payload like {"values": {"current_volume_ml": 12.5}}.',
        )

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = tasks.multicast(
            "PATCH",
            f"/unit_api/bioreactor/experiments/{quote(experiment, safe="")}",
            get_all_workers_in_experiment(experiment),
            json={"values": body.values},
        )
    else:
        task = multicast_to_worker(
            "PATCH",
            pioreactor_unit,
            f"/unit_api/bioreactor/experiments/{quote(experiment, safe="")}",
            json={"values": body.values},
        )

    return create_task_response(task)


@api_bp.route("/units/<pioreactor_unit>/system/reboot", methods=["POST"])
def reboot_unit(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Reboot one unit, or `$broadcast`.

    No request body is required.
    """
    return _broadcast_or_multicast("POST", pioreactor_unit, "/unit_api/system/reboot")


@api_bp.route("/units/<pioreactor_unit>/system/shutdown", methods=["POST"])
def shutdown_unit(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Shut down one unit, or `$broadcast`.

    No request body is required.
    """
    return _broadcast_or_multicast("POST", pioreactor_unit, "/unit_api/system/shutdown")


@api_bp.route("/units/<pioreactor_unit>/system/repair", methods=["POST"])
def repair_unit(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Repair filesystem permissions on one unit, or `$broadcast`.

    No request body is required.
    """
    return _broadcast_or_multicast("POST", pioreactor_unit, "/unit_api/system/repair")


## Clock


@api_bp.route("/units/<pioreactor_unit>/system/utc_clock", methods=["GET"])
def get_unit_utc_clock(pioreactor_unit: str) -> DelayedResponseReturnValue:
    return _broadcast_or_multicast("GET", pioreactor_unit, "/unit_api/system/utc_clock")


@api_bp.route("/system/utc_clock", methods=["POST"])
def set_system_utc_clock() -> DelayedResponseReturnValue:
    """
    Set the leader UTC clock, then sync workers from the leader.

    JSON body:
    {
      "utc_clock_time": "2025-01-31T12:34:56Z"
    }
    """
    timestamp = read_requested_clock_time()
    try:
        result = tasks.update_clock(timestamp).get(blocking=True, timeout=20)
    except (HueyException, TaskException) as error:
        abort_with(502, "Could not confirm the leader clock update.", cause=str(error))
    if result is not True:
        abort_with(
            502,
            "Could not set the leader clock.",
            remediation="Check the leader and retry before syncing worker clocks.",
        )
    leader = get_leader_hostname()
    workers = [worker for worker in get_all_workers() if worker != leader]
    return create_task_response(tasks.multicast("POST", "/unit_api/system/utc_clock", workers))


# util
LOG_LEVELS_BY_THRESHOLD: dict[str, tuple[str, ...]] = {
    "DEBUG": ("ERROR", "WARNING", "NOTICE", "INFO", "DEBUG"),
    "INFO": ("ERROR", "WARNING", "NOTICE", "INFO"),
    "NOTICE": ("ERROR", "WARNING", "NOTICE"),
    "WARNING": ("ERROR", "WARNING"),
    "ERROR": ("ERROR",),
}


def parse_integer_query_parameter(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw_value = request.args.get(name)
    if raw_value is None:
        return default

    try:
        value = int(raw_value)
    except ValueError:
        abort_with(
            400,
            f"Invalid {name}",
            cause=f"{name} must be an integer.",
            remediation=f"Provide {name} as a whole number.",
        )

    if minimum is not None and value < minimum:
        abort_with(
            400,
            f"Invalid {name}",
            cause=f"{name} must be at least {minimum}.",
            remediation=f"Provide {name} as an integer greater than or equal to {minimum}.",
        )

    if maximum is not None and value > maximum:
        abort_with(
            400,
            f"Invalid {name}",
            cause=f"{name} must be at most {maximum}.",
            remediation=f"Provide {name} as an integer less than or equal to {maximum}.",
        )

    return value


def parse_time_series_query_parameters() -> tuple[float, int]:
    try:
        lookback = float(request.args.get("lookback", 4.0))
    except ValueError:
        abort_with(
            400,
            "Invalid lookback",
            cause="lookback must be a number.",
            remediation="Provide lookback as a finite number.",
        )

    if not math.isfinite(lookback):
        abort_with(
            400,
            "Invalid lookback",
            cause="lookback must be finite.",
            remediation="Provide lookback as a finite number.",
        )

    if lookback < 0:
        abort_with(
            400,
            "Invalid lookback",
            cause="lookback must be at least 0.",
            remediation="Provide lookback as a number greater than or equal to 0.",
        )

    if lookback > MAX_TIME_SERIES_LOOKBACK_HOURS:
        abort_with(
            400,
            "Invalid lookback",
            cause=f"lookback must be at most {MAX_TIME_SERIES_LOOKBACK_HOURS:g}.",
            remediation=f"Provide lookback as a number less than or equal to {MAX_TIME_SERIES_LOOKBACK_HOURS:g}.",
        )

    target_points = parse_integer_query_parameter(
        "target_points",
        720,
        minimum=1,
        maximum=MAX_TIME_SERIES_TARGET_POINTS,
    )
    return lookback, target_points


def get_levels_for_min_level(min_level: str) -> tuple[str, ...]:
    normalized_level = min_level.upper()
    if normalized_level not in LOG_LEVELS_BY_THRESHOLD:
        valid_levels = ", ".join(LOG_LEVELS_BY_THRESHOLD)
        abort_with(
            400,
            "Invalid min_level query parameter",
            cause=f"min_level must be one of: {valid_levels}.",
            remediation=f"Provide min_level as one of: {valid_levels}.",
        )
    return LOG_LEVELS_BY_THRESHOLD[normalized_level]


def get_level_filter(min_level: str) -> tuple[str, tuple[str, ...]]:
    selected_levels = get_levels_for_min_level(min_level)
    placeholders = ", ".join("?" for _ in selected_levels)
    return f"level IN ({placeholders})", selected_levels


def get_search_filter(search: str, alias: str = "") -> tuple[str, tuple[str, ...]]:
    """Case-insensitive substring match on the message, or on the task as the UI shows it."""
    search = search.strip()
    if not search:
        return "", ()

    def like_pattern(text: str) -> str:
        return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    return (
        f" AND ({alias}message LIKE ? ESCAPE '\\' OR REPLACE({alias}task, '_', ' ') LIKE ? ESCAPE '\\')",
        (like_pattern(search), like_pattern(search.replace("_", " "))),
    )


def build_logs_query(
    levels: tuple[str, ...], skip: int, experiment: str | None = None, search: str = ""
) -> tuple[str, tuple[str | int, ...]]:
    search_filter, search_params = get_search_filter(search)
    if experiment is None:
        predicate = f"level = ?{search_filter}"
        params = tuple(arg for level in levels for arg in (level, *search_params))
    else:
        predicate = f"experiment = ? AND level = ?{search_filter}"
        params = tuple(arg for level in levels for arg in (experiment, level, *search_params))

    # Each level has a timestamp-ordered index range. SQLite merges them and stops at the page limit.
    select = f"""SELECT timestamp, level, pioreactor_unit, message, task, experiment
                 FROM logs WHERE {predicate}"""
    query = "\nUNION ALL\n".join([select] * len(levels))
    return f"{query} ORDER BY timestamp DESC LIMIT 100 OFFSET ?", (*params, skip)


@api_bp.route("/experiments/<experiment>/recent_logs", methods=["GET"])
def get_recent_logs(experiment: str) -> ResponseReturnValue:
    """Shows recent event logs from all units"""

    min_level = request.args.get("min_level", "INFO")
    lines = parse_integer_query_parameter("lines", 50, minimum=1, maximum=MAX_RECENT_LOG_LINES)
    level_filter, level_params = get_level_filter(min_level)

    recent_logs = query_app_db(
        f"""SELECT l.timestamp, level, l.pioreactor_unit, message, task, l.experiment
            FROM logs AS l
            WHERE (l.experiment=?)
                AND {level_filter}
                AND l.timestamp >= MAX(
                    STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW', '-24 hours'),
                    COALESCE((SELECT created_at FROM experiments WHERE experiment=?), STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW', '-24 hours'))
                )
            ORDER BY l.timestamp DESC LIMIT ?;""",
        (experiment, *level_params, experiment, lines),
    )

    return jsonify(recent_logs)


@api_bp.route("/logs", methods=["GET"])
@api_bp.route("/experiments/<experiment>/logs", methods=["GET"], endpoint="get_exp_logs")
def get_logs(experiment: str | None = None) -> ResponseReturnValue:
    """Return a page of logs from all units, optionally scoped to one experiment."""
    skip = parse_integer_query_parameter("skip", 0, minimum=0)
    levels = get_levels_for_min_level(request.args.get("min_level", "INFO"))
    query, params = build_logs_query(levels, skip, experiment, request.args.get("q", ""))
    return jsonify(query_app_db(query, params))


@api_bp.route("/workers/<pioreactor_unit>/experiments/<experiment>/recent_logs", methods=["GET"])
def get_recent_logs_for_unit_and_experiment(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    """Shows event logs for a specific unit within an experiment. This is for the single-page Pioreactor ui"""

    min_level = request.args.get("min_level", "INFO")
    lines = parse_integer_query_parameter("lines", 50, minimum=1, maximum=MAX_RECENT_LOG_LINES)
    level_filter, level_params = get_level_filter(min_level)

    recent_logs = query_app_db(
        f"""SELECT l.timestamp, level, l.pioreactor_unit, message, task, l.experiment
            FROM logs AS l
            WHERE (l.experiment=? OR l.experiment=?)
                AND (l.pioreactor_unit=? or l.pioreactor_unit=?)
                AND {level_filter}
                AND l.timestamp >= MAX(
                    STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW', '-24 hours'),
                    COALESCE((SELECT created_at FROM experiments WHERE experiment=?), STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW', '-24 hours'))
                )
            ORDER BY l.timestamp DESC LIMIT ?;""",
        (
            experiment,
            UNIVERSAL_EXPERIMENT,
            pioreactor_unit,
            UNIVERSAL_IDENTIFIER,
            *level_params,
            experiment,
            lines,
        ),
    )

    return jsonify(recent_logs)


@api_bp.route("/workers/<pioreactor_unit>/experiments/<experiment>/logs", methods=["GET"])
def get_logs_for_unit_and_experiment(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    """Shows event logs from specific unit and experiment, uses pagination."""

    skip = parse_integer_query_parameter("skip", 0, minimum=0)
    levels = get_levels_for_min_level(request.args.get("min_level", "INFO"))
    search_filter, search_params = get_search_filter(request.args.get("q", ""), "l.")

    # Read each level from its own timestamp-ordered index range, like build_logs_query. Filtering with
    # `level IN` instead walks past every other log in the experiment to find the rare levels.
    select = f"""SELECT l.timestamp, l.level, l.pioreactor_unit, l.message, l.task, l.experiment
            FROM logs AS l
            JOIN experiment_worker_assignments_history h
               -- Current invariant: assignment identity includes experiment;
               -- unit and timestamp alone are not unique near reassignment.
               on h.pioreactor_unit = l.pioreactor_unit
               and h.experiment = l.experiment
               and h.assigned_at <= l.timestamp
               and DATETIME(l.timestamp) <= DATETIME(coalesce(h.unassigned_at, STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW')), '+5 seconds')
            WHERE l.experiment=?
                AND l.level=?
                AND (l.pioreactor_unit=? or l.pioreactor_unit=?){search_filter}"""
    query = "\nUNION ALL\n".join([select] * len(levels))
    params = tuple(
        arg
        for level in levels
        for arg in (experiment, level, pioreactor_unit, UNIVERSAL_IDENTIFIER, *search_params)
    )
    recent_logs = query_app_db(f"{query} ORDER BY timestamp DESC LIMIT 100 OFFSET ?", (*params, skip))

    return jsonify(recent_logs)


@api_bp.route("/units/<pioreactor_unit>/system_logs", methods=["GET"])
def get_system_logs_for_unit(pioreactor_unit: str) -> ResponseReturnValue:
    """Shows system logs from specific unit uses pagination."""

    skip = parse_integer_query_parameter("skip", 0, minimum=0)
    min_level = request.args.get("min_level", "INFO")
    level_filter, level_params = get_level_filter(min_level)
    search_filter, search_params = get_search_filter(request.args.get("q", ""), "l.")

    # Match the partial index predicate even on SQLite builds without STAT4.
    recent_logs = query_app_db(
        f"""SELECT l.timestamp, l.level, l.pioreactor_unit, l.message, l.task, l.experiment
            FROM logs AS l
            WHERE l.experiment = '{UNIVERSAL_EXPERIMENT}'
                AND (l.pioreactor_unit=? or l.pioreactor_unit=?)
                AND {level_filter}{search_filter}
            ORDER BY l.timestamp DESC LIMIT 100 OFFSET ?;""",
        (pioreactor_unit, UNIVERSAL_IDENTIFIER, *level_params, *search_params, skip),
    )

    return jsonify(recent_logs)


@api_bp.route("/units/<pioreactor_unit>/logs", methods=["GET"])
def get_logs_for_unit(pioreactor_unit: str) -> ResponseReturnValue:
    """Shows event logs from all units, uses pagination."""

    skip = parse_integer_query_parameter("skip", 0, minimum=0)
    min_level = request.args.get("min_level", "INFO")
    level_filter, level_params = get_level_filter(min_level)
    search_filter, search_params = get_search_filter(request.args.get("q", ""), "l.")

    recent_logs = query_app_db(
        f"""SELECT l.timestamp, level, l.pioreactor_unit, message, task, l.experiment
            FROM logs AS l
            WHERE (l.pioreactor_unit=? or l.pioreactor_unit=?)
            AND {level_filter}{search_filter}
            ORDER BY l.timestamp DESC LIMIT 100 OFFSET ?;""",
        (pioreactor_unit, UNIVERSAL_IDENTIFIER, *level_params, *search_params, skip),
    )

    return jsonify(recent_logs)


@api_bp.route("/workers/<pioreactor_unit>/experiments/<experiment>/logs", methods=["POST"])
@api_bp.route("/units/<pioreactor_unit>/experiments/<experiment>/logs", methods=["POST"])
def publish_new_log(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    """
    Publish a log message into an experiment log stream.

    JSON body:
    {
      "message": "Something happened.",
      "source": "ui",
      "source_": "ui",
      "level": "INFO",
      "timestamp": "2025-01-31T12:34:56Z",
      "task": "manual-action"
    }
    """
    body = decode_request_body(structs.PublishExperimentLogRequest)
    timestamp = to_iso_format(body.timestamp)

    with create_client() as client:
        if pioreactor_unit == UNIVERSAL_IDENTIFIER:
            assigned_units = get_all_workers_in_experiment(experiment)
            for assigned_pioreactor_unit in assigned_units:
                topic = f"pioreactor/{assigned_pioreactor_unit}/{experiment}/logs/{body.source_}/{body.level.lower()}"
                # This endpoint is a short-lived bridge into the audit log stream, so use QoS 2 and wait.
                msg = client.publish(
                    topic,
                    msg_to_JSON(
                        msg=body.message,
                        source=body.source,
                        level=body.level.upper(),
                        timestamp=timestamp,
                        task=body.task or "",
                    ),
                    qos=QOS.EXACTLY_ONCE,
                )
                msg.wait_for_publish(timeout=2.0)
        else:
            topic = f"pioreactor/{pioreactor_unit}/{experiment}/logs/{body.source_}/{body.level.lower()}"
            # This endpoint is a short-lived bridge into the audit log stream, so use QoS 2 and wait.
            msg = client.publish(
                topic,
                msg_to_JSON(
                    msg=body.message,
                    source=body.source,
                    level=body.level.upper(),
                    timestamp=timestamp,
                    task=body.task or "",
                ),
                qos=QOS.EXACTLY_ONCE,
            )
            msg.wait_for_publish(timeout=2.0)
    return {"status": "accepted"}, 202


## Time series data


@api_bp.route("/experiments/<experiment>/time_series/growth_rates", methods=["GET"])
def get_growth_rates(experiment: str) -> ResponseReturnValue:
    """Gets growth rates for all units"""
    lookback, target_points = parse_time_series_query_parameters()

    growth_rates = query_time_series_from_database(
        experiment,
        data_source="growth_rates",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(growth_rates)


@api_bp.route("/experiments/<experiment>/time_series/temperature_readings", methods=["GET"])
def get_temperature_readings(experiment: str) -> ResponseReturnValue:
    """Gets temperature readings for all units"""
    lookback, target_points = parse_time_series_query_parameters()

    temperature_readings = query_time_series_from_database(
        experiment,
        data_source="temperature_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(temperature_readings)


@api_bp.route("/experiments/<experiment>/time_series/od_readings_filtered", methods=["GET"])
def get_od_readings_filtered(experiment: str) -> ResponseReturnValue:
    """Gets normalized od for all units"""
    lookback, target_points = parse_time_series_query_parameters()

    filtered_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings_filtered",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(filtered_od_readings)


@api_bp.route("/experiments/<experiment>/time_series/od_readings", methods=["GET"])
def get_od_readings(experiment: str) -> ResponseReturnValue:
    """Gets raw od for all units"""
    lookback, target_points = parse_time_series_query_parameters()

    raw_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(raw_od_readings)


@api_bp.route("/experiments/<experiment>/time_series/od_readings_fused", methods=["GET"])
def get_od_readings_fused(experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    fused_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings_fused",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(fused_od_readings)


@api_bp.route("/experiments/<experiment>/time_series/raw_od_readings", methods=["GET"])
def get_od_raw_readings(experiment: str) -> ResponseReturnValue:
    """Gets raw od for all units"""
    lookback, target_points = parse_time_series_query_parameters()

    raw_od_readings = query_time_series_from_database(
        experiment,
        data_source="raw_od_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=None,
    )
    return time_series_response(raw_od_readings)


@api_bp.route("/experiments/<experiment>/time_series/liquid_volumes/liquid_volume", methods=["GET"])
@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/liquid_volumes/liquid_volume",
    methods=["GET"],
)
def get_liquid_volumes(experiment: str, pioreactor_unit: str | None = None) -> ResponseReturnValue:
    """Gets liquid volumes for all units, or for one unit"""
    lookback, target_points = parse_time_series_query_parameters()

    liquid_volumes = query_time_series_from_database(
        experiment,
        "liquid_volumes",
        lookback,
        target_points,
        pioreactor_unit,
    )
    return time_series_response(liquid_volumes)


@api_bp.route("/experiments/<experiment>/time_series/alt_media_fractions/alt_media_fraction", methods=["GET"])
@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/alt_media_fractions/alt_media_fraction",
    methods=["GET"],
)
def get_alt_media_fractions(experiment: str, pioreactor_unit: str | None = None) -> ResponseReturnValue:
    """Gets alt media fractions for all units, or for one unit"""
    lookback, target_points = parse_time_series_query_parameters()

    alt_media_fractions = query_time_series_from_database(
        experiment,
        "alt_media_fractions",
        lookback,
        target_points,
        pioreactor_unit,
    )
    return time_series_response(alt_media_fractions)


@api_bp.route("/experiments/<experiment>/time_series/<data_source>/<column>", methods=["GET"])
def get_fallback_time_series(experiment: str, data_source: str, column: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    cutoff_timestamp = time_series_cutoff_timestamp(
        experiment, to_iso_format(current_utc_datetime() - timedelta(hours=lookback))
    )

    try:
        data_source = validate_sqlite_identifier(data_source)
        column = validate_sqlite_identifier(column)
        r = query_app_db(
            f"""
                WITH numbered AS (
                    SELECT unit,
                           timestamp,
                           y,
                           ROW_NUMBER() OVER (PARTITION BY unit ORDER BY timestamp) AS rn
                    FROM (
                        SELECT pioreactor_unit AS unit,
                               timestamp,
                               {column} AS y
                        FROM {data_source}
                        WHERE experiment=? AND timestamp > ? AND {column} IS NOT NULL
                    )
                ), steps AS (
                    SELECT unit,
                           CASE WHEN ? > 0 THEN MAX(1, CAST((MAX(rn) + ? - 1) / ? AS INT)) ELSE 1 END AS step
                    FROM numbered
                    GROUP BY unit
                )
                SELECT json_object('series', json_group_array(unit), 'data', json_group_array(json(series_data))) AS json
                FROM (
                    SELECT numbered.unit,
                           json_group_array(json_object('x', timestamp, 'y', round(y, 7))) AS series_data
                    FROM numbered
                    JOIN steps USING (unit)
                    WHERE (rn % step) = 0
                    GROUP BY numbered.unit
                );
                """,
            (experiment, cutoff_timestamp, target_points, target_points, target_points),
            one=True,
        )

    except Exception as e:
        publish_to_error_log(str(e), "get_fallback_time_series")
        abort_with(400, str(e))

    assert isinstance(r, dict)
    return time_series_response(r["json"])


@api_bp.route("/workers/<pioreactor_unit>/experiments/<experiment>/time_series/growth_rates", methods=["GET"])
def get_growth_rates_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    growth_rates = query_time_series_from_database(
        experiment,
        data_source="growth_rates",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(growth_rates)


@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/temperature_readings",
    methods=["GET"],
)
def get_temperature_readings_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    temperature_readings = query_time_series_from_database(
        experiment,
        data_source="temperature_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(temperature_readings)


@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/od_readings_filtered",
    methods=["GET"],
)
def get_od_readings_filtered_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    filtered_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings_filtered",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(filtered_od_readings)


@api_bp.route("/workers/<pioreactor_unit>/experiments/<experiment>/time_series/od_readings", methods=["GET"])
def get_od_readings_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    raw_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(raw_od_readings)


@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/od_readings_fused",
    methods=["GET"],
)
def get_od_readings_fused_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    fused_od_readings = query_time_series_from_database(
        experiment,
        data_source="od_readings_fused",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(fused_od_readings)


@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/raw_od_readings",
    methods=["GET"],
)
def get_od_raw_readings_per_unit(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    raw_od_readings = query_time_series_from_database(
        experiment,
        data_source="raw_od_readings",
        lookback_hours=lookback,
        target_points=target_points,
        pioreactor_unit=pioreactor_unit,
    )
    return time_series_response(raw_od_readings)


@api_bp.route(
    "/workers/<pioreactor_unit>/experiments/<experiment>/time_series/<data_source>/<column>",
    methods=["GET"],
)
def get_fallback_time_series_per_unit(
    pioreactor_unit: str, experiment: str, data_source: str, column: str
) -> ResponseReturnValue:
    lookback, target_points = parse_time_series_query_parameters()

    cutoff_timestamp = time_series_cutoff_timestamp(
        experiment, to_iso_format(current_utc_datetime() - timedelta(hours=lookback))
    )

    try:
        data_source = validate_sqlite_identifier(data_source)
        column = validate_sqlite_identifier(column)
        r = query_app_db(
            f"""
                WITH numbered AS (
                    SELECT unit,
                           timestamp,
                           y,
                           ROW_NUMBER() OVER (PARTITION BY unit ORDER BY timestamp) AS rn
                    FROM (
                        SELECT pioreactor_unit AS unit,
                               timestamp,
                               {column} AS y
                        FROM {data_source}
                        WHERE experiment=? AND timestamp > ? AND pioreactor_unit=? AND {column} IS NOT NULL
                    )
                ), steps AS (
                    SELECT unit,
                           CASE WHEN ? > 0 THEN MAX(1, CAST((MAX(rn) + ? - 1) / ? AS INT)) ELSE 1 END AS step
                    FROM numbered
                    GROUP BY unit
                )
                SELECT json_object('series', json_group_array(unit), 'data', json_group_array(json(series_data))) AS json
                FROM (
                    SELECT numbered.unit,
                           json_group_array(json_object('x', timestamp, 'y', round(y, 7))) AS series_data
                    FROM numbered
                    JOIN steps USING (unit)
                    WHERE (rn % step) = 0
                    GROUP BY numbered.unit
                );
                """,
            (experiment, cutoff_timestamp, pioreactor_unit, target_points, target_points, target_points),
            one=True,
        )

    except Exception as e:
        publish_to_error_log(str(e), "get_fallback_time_series")
        abort_with(400, str(e))

    assert isinstance(r, dict)
    return time_series_response(r["json"])


@api_bp.route("/experiments/<experiment>/media_rates", methods=["GET"])
def get_media_rates(experiment: str) -> ResponseReturnValue:
    """
    Shows amount of added media per unit. Note that it only consider values from a dosing automation (i.e. not manual dosing, which includes continously dose)

    """
    try:
        # Exclude setup doses while retaining the three-hour average.
        media_rate_window_start = time_series_cutoff_timestamp(
            experiment, to_iso_format(current_utc_datetime() - timedelta(hours=3))
        )
        rows = query_app_db(
            """
            SELECT
                d.pioreactor_unit,
                SUM(CASE WHEN event='add_media' THEN volume_change_ml ELSE 0 END) / 3 AS mediaRate,
                SUM(CASE WHEN event='add_alt_media' THEN volume_change_ml ELSE 0 END) / 3 AS altMediaRate
            FROM dosing_events AS d
            WHERE
                d.timestamp >= ? AND
                event IN ('add_alt_media', 'add_media') AND
                experiment = ?
            GROUP BY d.pioreactor_unit;
            """,
            (media_rate_window_start, experiment),
        )
        assert isinstance(rows, list)
        json_result: dict[str, dict[str, float]] = {}
        aggregate: dict[str, float] = {"altMediaRate": 0.0, "mediaRate": 0.0}

        for row in rows:
            json_result[row["pioreactor_unit"]] = {
                "altMediaRate": float(row["altMediaRate"]),
                "mediaRate": float(row["mediaRate"]),
            }
            aggregate["mediaRate"] = aggregate["mediaRate"] + float(row["mediaRate"])
            aggregate["altMediaRate"] = aggregate["altMediaRate"] + float(row["altMediaRate"])

        json_result["all"] = aggregate
        return attach_cache_control(jsonify(json_result))

    except Exception as e:
        publish_to_error_log(str(e), "get_media_rates")
        abort_with(500, str(e))


## CALIBRATIONS


@api_bp.route("/workers/<pioreactor_unit>/calibration_protocols", methods=["GET"])
def get_calibration_protocols(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.CALIBRATION_PROTOCOLS, get_all_workers())
    else:
        task = cache.cached_multicast_get(
            cache.CALIBRATION_PROTOCOLS, _single_registered_worker(pioreactor_unit)
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/calibrations", methods=["GET"])
def get_all_calibrations(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.CALIBRATIONS, get_all_workers())
    else:
        task = cache.cached_multicast_get(cache.CALIBRATIONS, _single_registered_worker(pioreactor_unit))
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/active_calibrations", methods=["GET"])
def get_all_active_calibrations(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.ACTIVE_CALIBRATIONS, get_all_workers())
    else:
        task = cache.cached_multicast_get(
            cache.ACTIVE_CALIBRATIONS, _single_registered_worker(pioreactor_unit)
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/active_estimators", methods=["GET"])
def get_all_active_estimators(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.ACTIVE_ESTIMATORS, get_all_workers())
    else:
        task = cache.cached_multicast_get(cache.ACTIVE_ESTIMATORS, _single_registered_worker(pioreactor_unit))
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/estimators", methods=["GET"])
def get_all_estimators(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.ESTIMATORS, get_all_workers())
    else:
        task = cache.cached_multicast_get(cache.ESTIMATORS, _single_registered_worker(pioreactor_unit))
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/zipped_calibrations", methods=["GET"])
def get_zipped_calibrations(pioreactor_unit: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers("GET", "/unit_api/zipped_calibrations", return_raw=True)
    else:
        task = multicast_to_worker("GET", pioreactor_unit, "/unit_api/zipped_calibrations", return_raw=True)

    try:
        results = task.get(blocking=True, timeout=60)
    except (HueyException, TaskException):
        abort_with(
            500,
            "Timed out fetching calibrations",
            cause="Timed out waiting for workers to provide calibration archives.",
            remediation="Retry the request and check worker connectivity.",
        )

    aggregate_buffer = BytesIO()

    with zipfile.ZipFile(aggregate_buffer, "w", zipfile.ZIP_DEFLATED) as aggregate_zip:
        for worker, raw_result in results.items():
            content = fanout_raw_bytes_value(raw_result)
            if content is None:
                continue  # worker did not respond
            # Load the remote ZIP into memory
            remote_zip_buffer = BytesIO(content)
            with zipfile.ZipFile(remote_zip_buffer, "r") as remote_zip:
                # Iterate over each file in the remote ZIP
                for file_info in remote_zip.infolist():
                    # Read file contents
                    with remote_zip.open(file_info) as file_data:
                        contents = file_data.read()

                    # Build a prefixed path to avoid collisions
                    new_name = f"{worker}/{file_info.filename}"

                    # Add the file to our aggregator zip
                    aggregate_zip.writestr(new_name, contents)

    # Reset the buffer's position
    aggregate_buffer.seek(0)

    # Send the aggregated ZIP as a downloadable file
    return send_file(
        aggregate_buffer,
        as_attachment=True,
        download_name="calibration_yamls.zip",
        mimetype="application/zip",
    )


def fanout_raw_bytes_value(raw_result: t.Any) -> bytes | None:
    if not isinstance(raw_result, dict) or raw_result.get("ok") is not True:
        return None

    value = raw_result.get("value")
    return value if isinstance(value, bytes) else None


@api_bp.route("/units/<pioreactor_unit>/zipped_dot_pioreactor", methods=["GET"])
def get_zipped_dot_pioreactor(pioreactor_unit: str) -> ResponseReturnValue:
    """Download a ZIP of ~/.pioreactor from one or all workers.

    - For a specific worker, fetch raw bytes from its unit_api and proxy as a download.
    - For "$broadcast", gather from all workers and aggregate into a single ZIP
      with each worker's files under a prefix of its hostname.
    """
    endpoint = "/unit_api/zipped_dot_pioreactor"
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_cluster("GET", endpoint, return_raw=True, timeout=60)
    else:
        task = multicast_to_unit("GET", pioreactor_unit, endpoint, return_raw=True, timeout=60)

    try:
        results = task.get(blocking=True, timeout=120)
    except (HueyException, TaskException):
        abort_with(
            500,
            "Timed out fetching .pioreactor archive",
            cause="Timed out waiting for worker responses.",
            remediation="Retry the request and check worker connectivity.",
        )

    # If only one worker, proxy its ZIP directly
    if isinstance(results, dict) and len(results) == 1:
        content = fanout_raw_bytes_value(next(iter(results.values())))
        if content is None:
            abort_with(
                502,
                "No data received from worker",
                cause="Worker returned an empty response body.",
                remediation="Check worker connectivity and retry.",
            )
        buf = BytesIO(content)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name="dot_pioreactor.zip",
            mimetype="application/zip",
        )

    # Aggregate multiple zips into a single zip
    aggregate_buffer = BytesIO()
    with zipfile.ZipFile(aggregate_buffer, "w", zipfile.ZIP_DEFLATED) as aggregate_zip:
        for worker, raw_result in (results or {}).items():
            content = fanout_raw_bytes_value(raw_result)
            if content is None:
                continue
            remote_zip_buffer = BytesIO(content)
            with zipfile.ZipFile(remote_zip_buffer, "r") as remote_zip:
                for file_info in remote_zip.infolist():
                    with remote_zip.open(file_info) as file_data:
                        contents = file_data.read()
                    new_name = f"{worker}/{file_info.filename}"
                    aggregate_zip.writestr(new_name, contents, compress_type=file_info.compress_type)

    aggregate_buffer.seek(0)
    return send_file(
        aggregate_buffer,
        as_attachment=True,
        download_name="cluster_dot_pioreactor.zip",
        mimetype="application/zip",
    )


@api_bp.route("/units/<pioreactor_unit>/import_zipped_dot_pioreactor", methods=["POST"])
def import_dot_pioreactor_archive(pioreactor_unit: str) -> ResponseReturnValue:
    """
    Import a zipped `DOT_PIOREACTOR` archive into one unit.

    Multipart form-data body:
    - `archive`: zip file created by the zipped DOT_PIOREACTOR export endpoint.
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot import to $broadcast; choose a specific Pioreactor.",
            cause="Import requires a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    uploaded = request.files.get("archive")
    if uploaded is None or not uploaded.filename:
        abort_with(
            400,
            "No archive uploaded",
            cause="Missing 'archive' file in multipart form-data.",
            remediation="Upload a zip file using the 'archive' field.",
        )

    try:
        filename = secure_filename(uploaded.filename) or "archive.zip"
        temp_basename = f"import_dot_pioreactor_{uuid.uuid4().hex}_{filename}"
        temp_path_str = safe_join(tempfile.gettempdir(), temp_basename)
        if temp_path_str is None:
            abort_with(
                400,
                "Invalid archive filename",
                cause="Archive filename could not be resolved to a safe temporary path.",
                remediation="Rename the archive file and retry.",
            )
        temp_path = Path(temp_path_str)
        uploaded.save(temp_path)
    except Exception as exc:
        publish_to_error_log(str(exc), "import_zipped_dot_pioreactor")
        abort_with(
            500,
            "Failed to save uploaded archive",
            cause="Unable to write uploaded file to temporary storage.",
            remediation="Check disk space and file permissions, then retry.",
        )

    payload = temp_path.read_bytes()
    temp_path.unlink(missing_ok=True)

    boundary, body = _build_single_file_multipart(
        field_name="archive",
        filename=filename,
        content_type="application/zip",
        payload=payload,
    )

    try:
        response = post_into_unit(
            registered_unit_or_abort(pioreactor_unit),
            "/unit_api/import_zipped_dot_pioreactor",
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=120,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException) as exc:
        publish_to_error_log(str(exc), "import_zipped_dot_pioreactor")
        abort_with(
            502,
            f"Importing system files failed on {pioreactor_unit}. See system logs.",
            cause="Worker returned an error during import.",
            remediation="Check worker logs and retry the import.",
        )

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/calibrations/<device>", methods=["GET"])
def get_calibrations(pioreactor_unit: str, device: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers("GET", f"/unit_api/calibrations/{quote(device, safe="")}")
    else:
        task = multicast_to_worker("GET", pioreactor_unit, f"/unit_api/calibrations/{quote(device, safe="")}")
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/calibrations/<device>/<calibration_name>", methods=["GET"])
def get_calibration(pioreactor_unit: str, device: str, calibration_name: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "GET", f"/unit_api/calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "GET",
            pioreactor_unit,
            f"/unit_api/calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}",
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/estimators/<device>", methods=["GET"])
def get_estimators_by_device(pioreactor_unit: str, device: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers("GET", f"/unit_api/estimators/{quote(device, safe="")}")
    else:
        task = multicast_to_worker("GET", pioreactor_unit, f"/unit_api/estimators/{quote(device, safe="")}")
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/estimators/<device>/<estimator_name>", methods=["GET"])
def get_estimator(pioreactor_unit: str, device: str, estimator_name: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "GET", f"/unit_api/estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "GET",
            pioreactor_unit,
            f"/unit_api/estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}",
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/calibrations/<device>/<calibration_name>", methods=["PATCH"])
def update_calibration_measurements(
    pioreactor_unit: str, device: str, calibration_name: str
) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(400, "Edit recorded measurements on one Pioreactor at a time.")
    body = decode_request_body(structs.UpdateCalibrationMeasurementsRequest)
    return create_task_response(
        tasks.update_worker_calibration_measurements(
            registered_worker_or_abort(pioreactor_unit),
            device,
            calibration_name,
            body.included,
            body.y_values,
            body.x_values,
        )
    )


@api_bp.route("/workers/<pioreactor_unit>/calibrations/<device>", methods=["POST"])
def create_calibration(pioreactor_unit: str, device: str) -> DelayedResponseReturnValue:
    """
    Create a calibration on one worker, or `$broadcast`.

    JSON body:
    {
      "calibration_data": "<calibration YAML>",
      "set_as_active": true
    }
    """
    body = decode_request_body(structs.CreateCalibrationRequest)

    try:
        yaml_decode(body.calibration_data, type=AllCalibrations)
    except Exception as e:
        publish_to_error_log(str(e), "create_calibration")
        abort_with(
            400,
            description=f"YAML data is not correct, or required calibration struct missing: {str(e)}",
            cause="Calibration YAML failed schema validation.",
            remediation="Fix the YAML structure and retry.",
        )

    payload = {
        "calibration_data": body.calibration_data,
        "set_as_active": body.set_as_active,
    }

    cache.invalidate_calibrations_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "POST", f"/unit_api/calibrations/{quote(device, safe="")}", payload
        )
    else:
        task = multicast_to_worker(
            "POST", pioreactor_unit, f"/unit_api/calibrations/{quote(device, safe="")}", json=payload
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/calibrations/sessions", methods=["POST"])
def start_calibration_session(pioreactor_unit: str) -> ResponseReturnValue:
    """
    Start a browser-driven calibration session on one worker.

    JSON body:
    {
      "target_device": "stirring",
      "protocol_name": "dc_based"
    }
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot start sessions with $broadcast; choose a specific Pioreactor.",
            cause="Calibration sessions require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    body = decode_request_body(structs.StartCalibrationSessionRequest)
    payload = to_builtins(body)

    logger.debug(
        "Starting browser protocol session on %s: target_device=%s, protocol_name=%s",
        pioreactor_unit,
        body.target_device,
        body.protocol_name,
    )

    response: MureqResponse | None = None
    try:
        response = post_into_unit(
            registered_worker_or_abort(pioreactor_unit),
            "/unit_api/calibrations/sessions",
            json=payload,
            timeout=30,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Starting calibration session failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/calibrations/sessions/<session_id>", methods=["GET"])
def get_calibration_session(pioreactor_unit: str, session_id: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch sessions with $broadcast; choose a specific Pioreactor.",
            cause="Calibration sessions require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/calibrations/sessions/{quote(session_id, safe="")}",
            timeout=30,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Fetching calibration session failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/calibrations/sessions/<session_id>/inputs", methods=["POST"])
def advance_calibration_session(pioreactor_unit: str, session_id: str) -> ResponseReturnValue:
    """
    Submit inputs for the current step of a calibration session.

    JSON body:
    {
      "inputs": {
        "field_name": "field value"
      }
    }
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot update sessions with $broadcast; choose a specific Pioreactor.",
            cause="Calibration sessions require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    body = decode_request_body(structs.AdvanceCalibrationSessionRequest)

    response: MureqResponse | None = None
    try:
        response = post_into_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/calibrations/sessions/{quote(session_id, safe="")}/inputs",
            json=to_builtins(body),
            timeout=300,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Updating calibration session failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/calibrations/sessions/<session_id>/abort", methods=["POST"])
def abort_calibration_session(pioreactor_unit: str, session_id: str) -> ResponseReturnValue:
    """
    Abort a calibration session on one worker.

    No request body is required.
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot abort sessions with $broadcast; choose a specific Pioreactor.",
            cause="Calibration sessions require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = post_into_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/calibrations/sessions/{quote(session_id, safe="")}/abort",
            timeout=30,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Aborting calibration session failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/workers/<pioreactor_unit>/active_calibrations/<device>/<calibration_name>", methods=["PATCH"])
def set_active_calibration(
    pioreactor_unit: str, device: str, calibration_name: str
) -> DelayedResponseReturnValue:
    cache.invalidate_calibrations_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "PATCH",
            f"/unit_api/active_calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}",
        )
    else:
        task = multicast_to_worker(
            "PATCH",
            pioreactor_unit,
            f"/unit_api/active_calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}",
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/active_estimators/<device>/<estimator_name>", methods=["PATCH"])
def set_active_estimator(
    pioreactor_unit: str, device: str, estimator_name: str
) -> DelayedResponseReturnValue:
    cache.invalidate_estimators_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "PATCH", f"/unit_api/active_estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "PATCH",
            pioreactor_unit,
            f"/unit_api/active_estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}",
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/active_calibrations/<device>", methods=["DELETE"])
def remove_active_status_calibration(pioreactor_unit: str, device: str) -> DelayedResponseReturnValue:
    cache.invalidate_calibrations_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "DELETE", f"/unit_api/active_calibrations/{quote(device, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "DELETE", pioreactor_unit, f"/unit_api/active_calibrations/{quote(device, safe="")}"
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/active_estimators/<device>", methods=["DELETE"])
def remove_active_status_estimator(pioreactor_unit: str, device: str) -> DelayedResponseReturnValue:
    cache.invalidate_estimators_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "DELETE", f"/unit_api/active_estimators/{quote(device, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "DELETE", pioreactor_unit, f"/unit_api/active_estimators/{quote(device, safe="")}"
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/calibrations/<device>/<calibration_name>", methods=["DELETE"])
def delete_calibration(
    pioreactor_unit: str, device: str, calibration_name: str
) -> DelayedResponseReturnValue:
    cache.invalidate_calibrations_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "DELETE", f"/unit_api/calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "DELETE",
            pioreactor_unit,
            f"/unit_api/calibrations/{quote(device, safe="")}/{quote(calibration_name, safe="")}",
        )
    return create_task_response(task)


@api_bp.route("/workers/<pioreactor_unit>/estimators/<device>/<estimator_name>", methods=["DELETE"])
def delete_estimator(pioreactor_unit: str, device: str, estimator_name: str) -> DelayedResponseReturnValue:
    cache.invalidate_estimators_cache(pioreactor_unit)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers(
            "DELETE", f"/unit_api/estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}"
        )
    else:
        task = multicast_to_worker(
            "DELETE",
            pioreactor_unit,
            f"/unit_api/estimators/{quote(device, safe="")}/{quote(estimator_name, safe="")}",
        )
    return create_task_response(task)


## PLUGINS


def abort_if_usb_target_is_broadcast(pioreactor_unit: str, operation: str = "USB operations") -> None:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            f"{operation} target one Pioreactor at a time.",
            cause="USB state is local to the Pioreactor with the attached USB drive.",
            remediation="Choose a specific Pioreactor unit.",
        )


@api_bp.route("/units/<pioreactor_unit>/usb", methods=["GET"])
def get_usb_status_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    abort_if_usb_target_is_broadcast(pioreactor_unit)

    return create_task_response(multicast_to_unit("GET", pioreactor_unit, "/unit_api/usb", timeout=5))


@api_bp.route("/units/<pioreactor_unit>/usb/mount", methods=["POST"])
def mount_usb_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    abort_if_usb_target_is_broadcast(pioreactor_unit)
    body = decode_request_body(structs.UsbDeviceRequest) if request.data else structs.UsbDeviceRequest()
    payload = {"device": body.device} if body.device is not None else {}

    return create_task_response(
        multicast_to_unit(
            "POST",
            pioreactor_unit,
            "/unit_api/usb/mount",
            json=payload,
        )
    )


@api_bp.route("/units/<pioreactor_unit>/usb/eject", methods=["POST"])
def eject_usb_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    abort_if_usb_target_is_broadcast(pioreactor_unit)
    body = decode_request_body(structs.UsbDeviceRequest) if request.data else structs.UsbDeviceRequest()
    payload = {"device": body.device} if body.device is not None else {}

    return create_task_response(
        multicast_to_unit(
            "POST",
            pioreactor_unit,
            "/unit_api/usb/eject",
            json=payload,
        )
    )


@api_bp.route("/units/<pioreactor_unit>/usb/artifacts", methods=["GET"])
def get_usb_artifacts_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    abort_if_usb_target_is_broadcast(pioreactor_unit)

    return create_task_response(
        multicast_to_unit("GET", pioreactor_unit, "/unit_api/usb/artifacts", timeout=5)
    )


@api_bp.route("/units/<pioreactor_unit>/plugins/installed", methods=["GET"])
def get_plugins_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = cache.cached_multicast_get(cache.PLUGINS_INSTALLED, get_all_units(), timeout=5)
    else:
        task = cache.cached_multicast_get(
            cache.PLUGINS_INSTALLED, _single_registered_unit(pioreactor_unit), timeout=5
        )

    return create_task_response(task)


@api_bp.route("/units/<pioreactor_unit>/plugins/install", methods=["POST", "PATCH"])
def install_plugin_across_cluster(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Install one plugin on one unit, or `$broadcast`.

    JSON body:
    {
      "options": {"source": "path-to-file-or-url", "version": "1.2.3"},
      "args": ["my_plugin_name"]
    }
    """
    # there is a security problem here. See https://github.com/Pioreactor/pioreactor/issues/421
    if (get_dot_pioreactor_path() / "DISALLOW_UI_INSTALLS").is_file():
        abort_with(403, "Not UI installed allowed.")

    cache.invalidate_plugins_installed_cache(pioreactor_unit)
    cache.invalidate_calibration_protocols_cache(pioreactor_unit)

    body = decode_request_body(structs.ArgsOptionsEnvs)
    payload = to_builtins(body)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        return create_task_response(
            fanout.broadcast_across_cluster("POST", "/unit_api/plugins/install", payload)
        )
    else:
        return create_task_response(
            multicast_to_unit("POST", pioreactor_unit, "/unit_api/plugins/install", json=payload)
        )


@api_bp.route("/units/<pioreactor_unit>/plugins/install-from-leader-usb", methods=["POST", "PATCH"])
def install_plugin_from_leader_usb_on_machine(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Install one plugin artifact from the leader's Pioreactor-managed USB mount onto selected unit(s).

    JSON body:
    {
      "filepath": "/run/pioreactor/usb/.../pioreactor_foo-1.0.0-py3-none-any.whl"
    }
    """
    if (get_dot_pioreactor_path() / "DISALLOW_UI_INSTALLS").is_file():
        abort_with(403, "Not UI installed allowed.")

    filepath = decode_request_body(structs.InstallPluginFromUsbRequest).filepath

    units = (
        get_all_units()
        if pioreactor_unit == UNIVERSAL_IDENTIFIER
        else _single_registered_unit(pioreactor_unit)
    )
    cache.invalidate_multicast_get_cache(
        [cache.PLUGINS_INSTALLED, cache.CALIBRATION_PROTOCOLS],
        units,
    )

    return create_task_response(
        tasks.install_plugin_from_leader_usb_across_units(units, filepath, get_leader_hostname())
    )


@api_bp.route("/units/<pioreactor_unit>/plugins/uninstall", methods=["POST", "PATCH"])
def uninstall_plugin_across_cluster(pioreactor_unit: str) -> DelayedResponseReturnValue:
    """
    Uninstall one plugin from one unit, or `$broadcast`.

    JSON body:
    {
      "options": {},
      "args": ["my_plugin_name"]
    }
    """
    if (get_dot_pioreactor_path() / "DISALLOW_UI_INSTALLS").is_file():
        abort_with(403, "No UI uninstall allowed")

    cache.invalidate_plugins_installed_cache(pioreactor_unit)
    cache.invalidate_calibration_protocols_cache(pioreactor_unit)

    body = decode_request_body(structs.ArgsOptionsEnvs)
    payload = to_builtins(body)

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        return create_task_response(
            fanout.broadcast_across_cluster("POST", "/unit_api/plugins/uninstall", payload)
        )
    else:
        return create_task_response(
            multicast_to_unit("POST", pioreactor_unit, "/unit_api/plugins/uninstall", json=payload)
        )


@api_bp.route("/units/<pioreactor_unit>/capabilities", methods=["GET"])
@api_bp.route("/workers/<pioreactor_unit>/capabilities", methods=["GET"])
def get_capabilities(pioreactor_unit: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        return create_task_response(
            fanout.broadcast_across_cluster("GET", "/unit_api/capabilities", timeout=15)
        )
    else:
        return create_task_response(
            multicast_to_unit("GET", pioreactor_unit, "/unit_api/capabilities", timeout=15)
        )


### SETTINGS


@api_bp.get("/workers/<pioreactor_unit>/experiments/<experiment>/jobs/<job_name>")
def get_experiment_job_for_worker(
    pioreactor_unit: str, experiment: str, job_name: str
) -> DelayedResponseReturnValue:
    endpoint = f"/unit_api/experiments/{quote(experiment, safe="")}/jobs/{quote(job_name, safe="")}"
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        task = fanout.broadcast_across_workers_in_experiment("GET", endpoint, experiment)
    else:
        workers = get_all_workers_in_experiment(experiment)
        if pioreactor_unit not in workers:
            abort_with(404, f"{pioreactor_unit} not in experiment {experiment}")
        task = multicast_to_worker("GET", pioreactor_unit, endpoint)

    return create_task_response(task)


## MISC


@api_bp.route("/units/<pioreactor_unit>/versions/app", methods=["GET"])
def get_app_versions(pioreactor_unit: str) -> DelayedResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        return create_task_response(fanout.broadcast_across_cluster("GET", "/unit_api/versions/app"))
    else:
        return create_task_response(multicast_to_unit("GET", pioreactor_unit, "/unit_api/versions/app"))


@api_bp.route("/system/upload", methods=["POST"])
def upload_system_file() -> ResponseReturnValue:
    """
    Stage a release archive or other system file on the leader.

    Multipart form-data body:
    - `file`: file to upload. The complete request must be smaller than 60 MB.
    """
    if (get_dot_pioreactor_path() / "DISALLOW_UI_UPLOADS").is_file():
        abort_with(403, "No UI uploads allowed")

    max_system_upload_request_bytes = 60_000_000

    # Current invariant: the server enforces the complete request limit while
    # Werkzeug reads multipart data, before an oversized upload can be staged.
    request.max_content_length = max_system_upload_request_bytes
    try:
        files = request.files
    except RequestEntityTooLarge:
        abort_with(
            413,
            "Upload too large",
            cause="The multipart upload exceeds the 60 MB request limit.",
            remediation="Upload a smaller release archive.",
        )

    if "file" not in files:
        abort_with(
            400,
            "No file part",
            cause="Request missing multipart form-data field 'file'.",
            remediation="Send a multipart form-data request with a 'file' field.",
        )

    file = files["file"]

    # If the user does not select a file, the browser submits an
    # empty file without a filename.
    if not file.filename:
        abort_with(
            400,
            "No selected file",
            cause="Uploaded file field has an empty filename.",
            remediation="Select a file before submitting the form.",
        )

    filename = secure_filename(file.filename)
    temp_basename = f"{STAGED_RELEASE_ARCHIVE_PREFIX}{uuid.uuid4().hex}_{filename}"
    save_path = safe_join(tempfile.gettempdir(), temp_basename)
    if save_path is None:
        abort_with(
            400,
            "Invalid filename",
            cause="Uploaded filename could not be resolved to a safe temporary path.",
            remediation="Rename the file and retry.",
        )
    file.save(save_path)
    response = jsonify({"message": "File successfully uploaded", "save_path": save_path})
    response.status_code = 200
    return response


@api_bp.route("/automations/descriptors/<automation_type>", methods=["GET"])
def get_automation_descriptors(automation_type: str) -> ResponseReturnValue:
    """
    Return the leader's automation UI descriptors for one automation family.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/automations/<automation_type>/`
    for built-ins and `DOT_PIOREACTOR/plugins/ui/automations/<automation_type>/`
    for plugin-provided automations. Use the worker-scoped route when the UI needs
    descriptors from a specific worker's own `DOT_PIOREACTOR`.
    """
    # security to prevent possibly reading arbitrary file
    if automation_type not in {"temperature", "dosing", "led"}:
        abort_with(
            400, "Not a valid automation type", remediation="choose one of 'temperature', 'dosing', 'led'"
        )

    try:
        descriptors = load_automation_descriptors(
            get_dot_pioreactor_path(),
            automation_type,
            report_error=lambda message: publish_to_error_log(message, "get_automation_descriptors"),
        )
        return attach_cache_control(jsonify(descriptors))

    except Exception as e:
        publish_to_error_log(str(e), "get_automation_descriptors")
        abort_with(400, str(e))


@api_bp.route("/workers/<pioreactor_unit>/automations/descriptors/<automation_type>", methods=["GET"])
def get_automation_descriptors_for_worker(pioreactor_unit: str, automation_type: str) -> ResponseReturnValue:
    """
    Proxy a request for automation UI descriptors to one worker.

    The worker's `/unit_api` reads from that worker's own `DOT_PIOREACTOR`, namely
    `ui/automations/<automation_type>/` and `plugins/ui/automations/<automation_type>/`
    under that root.
    """
    if automation_type not in {"temperature", "dosing", "led"}:
        abort_with(
            400, "Not a valid automation type", remediation="choose one of 'temperature', 'dosing', 'led'"
        )

    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch automation descriptors with $broadcast; choose a specific Pioreactor.",
            cause="Worker automation descriptors require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            f"/unit_api/automations/descriptors/{quote(automation_type, safe="")}",
            timeout=10,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(
            response, f"Fetching {automation_type} automation descriptors failed on {pioreactor_unit}."
        )

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/jobs/descriptors", methods=["GET"])
def get_job_descriptors() -> ResponseReturnValue:
    """
    Return the leader's background-job UI descriptors.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/jobs/` for built-ins and
    `DOT_PIOREACTOR/plugins/ui/jobs/` for plugin-provided jobs. Use the
    worker-scoped route when the UI needs descriptors from a specific worker's
    own `DOT_PIOREACTOR`.
    """
    try:
        descriptors = load_background_job_descriptors(
            get_dot_pioreactor_path(),
            report_error=lambda message: publish_to_error_log(message, "get_job_descriptors"),
        )
        return attach_cache_control(jsonify(descriptors))

    except Exception as e:
        publish_to_error_log(str(e), "get_job_descriptors")
        abort_with(400, str(e))


@api_bp.route("/workers/<pioreactor_unit>/jobs/descriptors", methods=["GET"])
def get_job_descriptors_for_worker(pioreactor_unit: str) -> ResponseReturnValue:
    """
    Proxy a request for background-job UI descriptors to one worker.

    The worker's `/unit_api` reads from that worker's own `DOT_PIOREACTOR`,
    namely `ui/jobs/` and `plugins/ui/jobs/` under that root.
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch job descriptors with $broadcast; choose a specific Pioreactor.",
            cause="Worker job descriptors require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            "/unit_api/jobs/descriptors",
            timeout=10,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Fetching job descriptors failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@api_bp.route("/settings/descriptors", methods=["GET"])
def get_settings_descriptors() -> ResponseReturnValue:
    """
    Return the leader's settings UI descriptors.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/settings/` for built-ins and
    `DOT_PIOREACTOR/plugins/ui/settings/` for plugin-provided settings collections.
    Use the worker-scoped route when the UI needs descriptors from a specific
    worker's own `DOT_PIOREACTOR`.
    """
    descriptors = load_settings_collection_descriptors(
        get_dot_pioreactor_path(),
        report_error=lambda message: publish_to_error_log(message, "get_settings_descriptors"),
    )
    return attach_cache_control(jsonify(to_builtins(descriptors)))


@api_bp.route("/workers/<pioreactor_unit>/settings/descriptors", methods=["GET"])
def get_settings_descriptors_for_worker(pioreactor_unit: str) -> ResponseReturnValue:
    """
    Proxy a request for settings UI descriptors to one worker.

    The worker's `/unit_api` reads from that worker's own `DOT_PIOREACTOR`,
    namely `ui/settings/` and `plugins/ui/settings/` under that root.
    """
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch settings descriptors with $broadcast; choose a specific Pioreactor.",
            cause="Worker settings descriptors require a single target unit.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_worker_or_abort(pioreactor_unit),
            "/unit_api/settings/descriptors",
            timeout=10,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Fetching settings descriptors failed on {pioreactor_unit}.")

    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


def load_chart_descriptors() -> list[structs.ChartDescriptor]:
    """Load the leader-owned chart catalog, with plugin descriptors overriding built-ins."""
    chart_path_builtins = get_dot_pioreactor_path() / "ui" / "charts"
    chart_path_plugins = get_dot_pioreactor_path() / "plugins" / "ui" / "charts"
    files = sorted(chart_path_builtins.glob("*.y*ml")) + sorted(chart_path_plugins.glob("*.y*ml"))

    descriptors: dict[str, structs.ChartDescriptor] = {}
    for file in files:
        try:
            descriptor = decode_ui_descriptor(file.read_bytes(), structs.ChartDescriptor)
            descriptors[descriptor.chart_key] = descriptor
        except (ValidationError, DecodeError, OSError) as e:
            publish_to_error_log(f"Yaml error in {Path(file).name}: {e}", "get_chart_descriptors")

    return list(descriptors.values())


@api_bp.route("/charts/descriptors", methods=["GET"])
def get_chart_descriptors() -> ResponseReturnValue:
    """
    Return the leader's chart UI descriptors.

    Descriptor YAML is read from `DOT_PIOREACTOR/ui/charts/` for built-ins and
    `DOT_PIOREACTOR/plugins/ui/charts/` for plugin-provided charts.
    """
    try:
        return attach_cache_control(jsonify(load_chart_descriptors()))
    except Exception as e:
        publish_to_error_log(str(e), "get_chart_descriptors")
        abort_with(400, str(e))


@api_bp.route("/system/update_next_version", methods=["POST"])
def update_app() -> DelayedResponseReturnValue:
    """
    Update the Pioreactor app across the cluster to the next version.

    JSON body:
    {
      "units": "$broadcast"
    }
    """
    body = decode_request_body(structs.UpdateAppRequest) if request.data else structs.UpdateAppRequest()
    task = tasks.update_app_across_cluster(units=body.units)
    return create_task_response(task)


@api_bp.route("/system/update_from_archive", methods=["POST"])
def update_app_from_release_archive() -> DelayedResponseReturnValue:
    """
    Update the Pioreactor app across the cluster from a staged release archive.

    The terminal task response includes a `units` map. The leader completes its installation
    locally. Each remote worker reports whether its update was submitted or which stage failed.

    JSON body:
    {
      "release_archive_location": "/tmp/pioreactor_release.zip",
      "units": "$broadcast"
    }
    """
    body = decode_request_body(structs.UpdateAppFromReleaseArchiveRequest)
    if not body.release_archive_location:
        abort_with(
            400,
            "Missing release_archive_location",
            cause="Request JSON missing release_archive_location.",
            remediation="Provide the staged release archive path.",
        )
    if not body.release_archive_location.endswith(".zip"):
        abort_with(
            400,
            "release_archive_location must point to a .zip file",
            cause="Release archive path does not end in .zip.",
            remediation="Upload or choose a .zip release archive.",
        )
    if not body.units:
        abort_with(
            400,
            "Missing units",
            cause="Request JSON missing units.",
            remediation="Provide a concrete unit name or $broadcast.",
        )

    try:
        release_manifest = verify_release_archive(body.release_archive_location)
    except ReleaseArchiveVerificationError as exc:
        abort_with(
            400,
            "Release archive failed verification",
            cause=str(exc),
            remediation="Upload an official signed Pioreactor release archive.",
        )

    staged_release_archive_location = str(
        Path(tempfile.gettempdir())
        / f"{STAGED_RELEASE_ARCHIVE_PREFIX}{uuid.uuid4().hex}_release_{release_manifest.version}.zip"
    )
    shutil.copy2(body.release_archive_location, staged_release_archive_location)

    task = tasks.queue_archive_update(
        staged_release_archive_location,
        units=body.units,
    )
    return create_task_response(task)


@lru_cache(maxsize=128)
def decode_exportable_dataset(contents: bytes) -> Dataset:
    return yaml_decode(contents, type=Dataset)


@api_bp.route("/datasets/exportable", methods=["GET"])
def get_exportable_datasets() -> ResponseReturnValue:
    try:
        builtins = sorted((get_dot_pioreactor_path() / "exportable_datasets").glob("*.y*ml"))
        plugins = sorted((get_dot_pioreactor_path() / "plugins" / "exportable_datasets").glob("*.y*ml"))
        parsed_yaml = []
        for file in builtins + plugins:
            try:
                dataset = decode_exportable_dataset(file.read_bytes())
                parsed_yaml.append(dataset)
            except (ValidationError, DecodeError) as e:
                publish_to_error_log(f"Yaml error in {Path(file).name}: {e}", "get_exportable_datasets")

        return attach_cache_control(jsonify(parsed_yaml), max_age=60)

    except Exception as e:
        publish_to_error_log(str(e), "get_exportable_datasets")
        abort_with(400, str(e))


@api_bp.route("/datasets/exportable/<target_dataset>/preview", methods=["GET"])
def preview_exportable_dataset(target_dataset: str) -> ResponseReturnValue:
    builtins = sorted((get_dot_pioreactor_path() / "exportable_datasets").glob("*.y*ml"))
    plugins = sorted((get_dot_pioreactor_path() / "plugins" / "exportable_datasets").glob("*.y*ml"))
    default_preview_rows = 5
    max_preview_rows = 100
    n_rows = parse_integer_query_parameter(
        "n_rows",
        default_preview_rows,
        minimum=1,
        maximum=max_preview_rows,
    )

    for file in builtins + plugins:
        try:
            dataset = decode_exportable_dataset(file.read_bytes())
            if dataset.dataset_name == target_dataset:
                query = f"SELECT * FROM ({dataset.table or dataset.query}) LIMIT ?;"
                result = query_app_db(query, (n_rows,))
                return jsonify(result)
        except (ValidationError, DecodeError):
            pass
    abort_with(
        404,
        f"{target_dataset} not found",
        cause="Dataset name not found in built-in or plugin exportable datasets.",
        remediation="List exportable datasets and choose a valid dataset_name.",
    )


@api_bp.route("/datasets/exportable/export", methods=["POST"])
def export_exportable_datasets() -> ResponseReturnValue:
    """
    Export selected datasets for one experiment.

    JSON body:
    {
      "datasets": ["od_readings"],
      "experiment": "experiment-name",
      "partition_by_unit": false,
      "start_time": "2025-01-31T00:00:00-05:00",
      "end_time": "2025-02-01T00:00:00-05:00"
    }

    start_time and end_time must include Z or a numeric UTC offset. Bounds are
    inclusive and are normalized to UTC before querying stored UTC timestamps.
    """
    body = decode_request_body(structs.ExportDatasetsRequest)

    timestamp = current_utc_datetime().strftime("%Y%m%d%H%M%S")
    filename = f"export_{secure_filename(body.experiment) or 'experiment'}_{timestamp}.zip"

    filename_with_path = get_run_pioreactor_path() / "exports" / filename
    task = tasks.export_experiment_data_task(  # uses a lock so multiple exports can't happen simultaneously.
        body.experiment,
        body.datasets,
        filename_with_path.as_posix(),
        start_time=(
            to_iso_format(body.start_time.astimezone(timezone.utc)) if body.start_time is not None else None
        ),
        end_time=(
            to_iso_format(body.end_time.astimezone(timezone.utc)) if body.end_time is not None else None
        ),
        partition_by_unit=body.partition_by_unit,
    )
    return create_task_response(task)


@api_bp.route("/datasets/exportable/export-to-usb", methods=["POST"])
def export_exportable_datasets_to_usb() -> ResponseReturnValue:
    """
    Export selected datasets for one experiment to the leader's mounted USB.

    JSON body:
    {
      "datasets": ["od_readings"],
      "experiment": "experiment-name",
      "partition_by_unit": false,
      "start_time": "2025-01-31T00:00:00-05:00",
      "end_time": "2025-02-01T00:00:00-05:00"
    }

    start_time and end_time must include Z or a numeric UTC offset. Bounds are
    inclusive and are normalized to UTC before querying stored UTC timestamps.
    """
    body = decode_request_body(structs.ExportDatasetsRequest)

    timestamp = current_utc_datetime().strftime("%Y%m%d%H%M%S")
    filename = f"export_{secure_filename(body.experiment) or 'experiment'}_{timestamp}.zip"

    task = tasks.export_experiment_data_to_usb_task(
        body.experiment,
        body.datasets,
        filename,
        start_time=(
            to_iso_format(body.start_time.astimezone(timezone.utc)) if body.start_time is not None else None
        ),
        end_time=(
            to_iso_format(body.end_time.astimezone(timezone.utc)) if body.end_time is not None else None
        ),
        partition_by_unit=body.partition_by_unit,
    )
    return create_task_response(task)


@api_bp.route("/experiments", methods=["GET"])
def get_experiments() -> ResponseReturnValue:
    try:
        experiments = query_app_db(
            _get_experiment_metadata_query("experiments")
            + """
            ORDER BY e.created_at DESC;
            """
        )
        assert isinstance(experiments, list)
        response = jsonify(_serialize_experiment_rows(experiments))
        return attach_cache_control(response, max_age=5)

    except Exception as e:
        publish_to_error_log(str(e), "get_experiments")
        abort_with(500, str(e))


@api_bp.route("/experiments", methods=["POST"])
@local_file_lock("experiment-assignments.lock", shared=True)
def create_experiment() -> ResponseReturnValue:
    """
    Create a new experiment.

    JSON body:
    {
      "experiment": "experiment-name",
      "description": "Optional description.",
      "tags": ["optional-tag"]
    }
    """
    body = decode_request_body(structs.CreateExperimentRequest)
    proposed_experiment_name = _validate_experiment_name(body.experiment)
    tags = _normalize_experiment_tags(body.tags)

    try:
        created_at = current_utc_timestamp()
        row_count = modify_app_db(
            "INSERT INTO experiments (created_at, started_at, experiment, description) VALUES (?, ?, ?, ?)",
            (
                created_at,
                created_at,
                proposed_experiment_name,
                body.description or "",
            ),
        )

        if row_count == 0:
            raise sqlite3.IntegrityError()

        for tag in tags:
            modify_app_db(
                "INSERT INTO experiment_tags (experiment, tag, created_at) VALUES (?, ?, ?)",
                (proposed_experiment_name, tag, current_utc_timestamp()),
            )

        publish_to_experiment_log(
            f"New experiment `{body.experiment}`",
            proposed_experiment_name,
            "create_experiment",
            level="INFO",
        )
        created_experiment = _get_experiment_metadata(proposed_experiment_name)
        assert created_experiment is not None
        return jsonify(created_experiment), 201

    except sqlite3.IntegrityError:
        abort_with(
            409,
            "Experiment already exists",
            cause="Experiment name conflicts with an existing experiment.",
            remediation="Choose a different experiment name and retry.",
        )
    except Exception as e:
        publish_to_error_log(str(e), "create_experiment")
        abort_with(500, str(e))


def _experiment_participation(column: t.Literal["pioreactor_unit", "experiment"]) -> str:
    """Shared scope for history sync and deletion. Only the current membership can grant access."""
    return f"""
        SELECT a.pioreactor_unit, a.experiment, a.assigned_at, NULL AS unassigned_at,
               h.model_name, h.model_version, h.software_version
        FROM experiment_worker_assignments a
        LEFT JOIN experiment_worker_assignments_history h USING (pioreactor_unit, experiment, assigned_at)
        WHERE a.{column} = ?1
        UNION ALL
        SELECT h.pioreactor_unit, h.experiment, h.assigned_at, h.unassigned_at,
               h.model_name, h.model_version, h.software_version
        FROM experiment_worker_assignments_history h
        JOIN workers w ON w.pioreactor_unit = h.pioreactor_unit AND w.added_at <= h.assigned_at
        JOIN experiments e ON e.experiment = h.experiment AND e.created_at <= h.assigned_at
        WHERE h.{column} = ?1 AND h.unassigned_at IS NOT NULL
    """


@api_bp.route("/experiments/<experiment>", methods=["DELETE"])
def delete_experiment(experiment: str) -> ResponseReturnValue:
    rows = query_app_db(
        f"""
        WITH participation AS ({_experiment_participation("experiment")})
        SELECT DISTINCT e.created_at, p.pioreactor_unit
        FROM experiments e LEFT JOIN participation p USING (experiment)
        WHERE e.experiment = ?1
        """,
        (experiment,),
    )

    if not rows:
        abort_with(
            404,
            f"Experiment {experiment} not found",
            cause="Experiment name not found in database.",
            remediation="List experiments and choose a valid experiment name.",
        )

    assert isinstance(rows, list)
    # The leader may be running a profile even when it isn't assigned.
    units = {HOSTNAME} | {row["pioreactor_unit"] for row in rows if row["pioreactor_unit"] is not None}
    task = tasks.delete_experiment_task(experiment, rows[0]["created_at"], sorted(units))
    return create_task_response(task)


@api_bp.route("/experiments/latest", methods=["GET"])
def get_latest_experiment() -> ResponseReturnValue:
    try:
        latest_experiment = query_app_db(
            _get_experiment_metadata_query("latest_experiment"),
            one=True,
        )
        assert latest_experiment is None or isinstance(latest_experiment, dict)
        return attach_cache_control(
            jsonify(_serialize_experiment_row(latest_experiment) if latest_experiment is not None else None),
            max_age=2,
        )

    except Exception as e:
        publish_to_error_log(str(e), "get_latest_experiment")
        abort_with(500, str(e))


@api_bp.route("/experiments/<experiment>/unit_labels", methods=["GET"])
def get_unit_labels(experiment: str) -> ResponseReturnValue:
    try:
        if experiment == "current":
            unit_labels = query_app_db(
                "SELECT r.pioreactor_unit as unit, r.label FROM pioreactor_unit_labels AS r JOIN latest_experiment USING (experiment);"
            )
        else:
            unit_labels = query_app_db(
                "SELECT r.pioreactor_unit as unit, r.label FROM pioreactor_unit_labels as r WHERE experiment=?;",
                (experiment,),
            )

        assert isinstance(unit_labels, list)

        keyed_by_unit = {d["unit"]: d["label"] for d in unit_labels}

        return attach_cache_control(jsonify(keyed_by_unit), max_age=10)

    except Exception as e:
        publish_to_error_log(str(e), "get_unit_labels")
        abort_with(500, str(e))


@api_bp.route("/experiments/<experiment>/unit_labels", methods=["PUT", "PATCH"])
def upsert_unit_labels(experiment: str) -> ResponseReturnValue:
    """
    Update or insert a new unit label for the current experiment.


    JSON Request Body:
    {
        "unit": "<unit_identifier>",
        "label": "<new_label>"
    }

    Example usage:
    PUT /api/experiments/demo/unit_labels
    {
        "unit": "unit1",
        "label": "new_label"
    }

    """

    body = decode_request_body(structs.UpsertUnitLabelRequest)
    unit = body.unit
    label = body.label

    if label != "":
        label_owner = query_app_db(
            "SELECT pioreactor_unit FROM pioreactor_unit_labels WHERE experiment=? AND label=? AND pioreactor_unit != ?",
            (experiment, label, unit),
            one=True,
        )
        if label_owner is not None:
            assert isinstance(label_owner, dict)
            abort_with(
                409,
                f"`{label_owner['pioreactor_unit']}` already uses the label `{label}` in this experiment.",
                remediation="Choose a different label.",
            )

    try:
        if (
            label == ""
        ):  # empty string, eg they are removing the label. We can't use the upsert below since then multiple workers are assigned "" and our unique constraint prevents that.
            modify_app_db(
                "DELETE FROM pioreactor_unit_labels WHERE experiment=(?) AND pioreactor_unit = (?)",
                (experiment, unit),
            )
        else:
            modify_app_db(
                "INSERT OR REPLACE INTO pioreactor_unit_labels (label, experiment, pioreactor_unit, created_at) VALUES ((?), (?), (?), STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW') ) ON CONFLICT(experiment, pioreactor_unit) DO UPDATE SET label=excluded.label, created_at=STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'NOW')",
                (label, experiment, unit),
            )

    except Exception as e:
        publish_to_error_log(str(e), "upsert_current_unit_labels")
        abort_with(400, str(e))

    return {"status": "success"}, 201


@api_bp.route("/experiments/<experiment>", methods=["PATCH"])
def update_experiment(experiment: str) -> ResponseReturnValue:
    body = decode_request_body(structs.UpdateExperimentRequest)

    if (body.description is UNSET) and (body.tags is UNSET) and (body.started_at is UNSET):
        abort_with(400, "Missing description, tags or started_at")

    existing_experiment = _get_experiment_metadata(experiment)
    if existing_experiment is None:
        abort_with(404, f"Experiment {experiment} not found")

    if body.description is not UNSET:
        modify_app_db(
            "UPDATE experiments SET description = (?) WHERE experiment=(?)",
            (body.description or "", experiment),
        )

    if body.tags is not UNSET:
        tags = _normalize_experiment_tags(body.tags)
        modify_app_db("DELETE FROM experiment_tags WHERE experiment = ?", (experiment,))
        for tag in tags:
            modify_app_db(
                "INSERT INTO experiment_tags (experiment, tag, created_at) VALUES (?, ?, ?)",
                (experiment, tag, current_utc_timestamp()),
            )

    if body.started_at is not UNSET:
        # Persist a canonical UTC timestamp: data cutoffs compare ISO strings.
        started_at = to_iso_format(body.started_at.astimezone(timezone.utc))
        modify_app_db(
            "UPDATE experiments SET started_at = ? WHERE experiment = ?",
            (started_at, experiment),
        )
        if started_at != existing_experiment["started_at"]:
            publish_to_experiment_log(
                f"Changed start time for experiment `{experiment}` from "
                f"{existing_experiment['started_at']} to {started_at}.",
                experiment,
                "update_experiment",
                level="INFO",
            )

    updated_experiment = _get_experiment_metadata(experiment)
    if updated_experiment is None:
        abort_with(404, f"Experiment {experiment} not found")

    return jsonify(updated_experiment), 200


@api_bp.route("/experiments/<experiment>", methods=["GET"])
def get_experiment(experiment: str) -> ResponseReturnValue:
    result = _get_experiment_metadata(experiment)
    if result is not None:
        return jsonify(result)
    else:
        abort_with(404, f"Experiment {experiment} not found")


HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")


def load_experiment_chart_preferences(experiment: str) -> dict[str, t.Any]:
    row = query_app_db(
        "SELECT overview_chart_keys, pioreactor_chart_keys FROM experiment_chart_preferences WHERE experiment = ?",
        (experiment,),
        one=True,
    )
    color_rows = query_app_db(
        "SELECT pioreactor_unit, color FROM experiment_unit_colors WHERE experiment = ?",
        (experiment,),
    )
    assert isinstance(color_rows, list)
    overview_unit_colors = {r["pioreactor_unit"]: r["color"] for r in color_rows}

    if row is None:
        return {
            "overview_chart_keys": None,
            "pioreactor_chart_keys": None,
            "overview_unit_colors": overview_unit_colors,
        }

    assert isinstance(row, dict)
    return {
        "overview_chart_keys": (
            json_decode(row["overview_chart_keys"], type=list[str])
            if row["overview_chart_keys"] is not None
            else None
        ),
        "pioreactor_chart_keys": (
            json_decode(row["pioreactor_chart_keys"], type=list[str])
            if row["pioreactor_chart_keys"] is not None
            else None
        ),
        "overview_unit_colors": overview_unit_colors,
    }


@api_bp.route("/experiments/<experiment>/chart_preferences", methods=["GET"])
def get_experiment_chart_preferences(experiment: str) -> ResponseReturnValue:
    if _get_experiment_metadata(experiment) is None:
        abort_with(404, f"Experiment {experiment} not found")

    return jsonify(load_experiment_chart_preferences(experiment))


@api_bp.route("/experiments/<experiment>/chart_preferences", methods=["PATCH"])
def update_experiment_chart_preferences(experiment: str) -> ResponseReturnValue:
    body = decode_request_body(structs.UpdateExperimentChartPreferencesRequest)

    if (
        body.overview_chart_keys is UNSET
        and body.pioreactor_chart_keys is UNSET
        and body.overview_unit_colors is UNSET
    ):
        abort_with(
            400,
            "Missing chart preferences",
            cause="No supported chart preference field was provided.",
            remediation="Provide overview_chart_keys, pioreactor_chart_keys or overview_unit_colors.",
        )

    if body.overview_unit_colors is not UNSET:
        if invalid_colors := sorted(
            color for color in body.overview_unit_colors.values() if not HEX_COLOR_RE.fullmatch(color)
        ):
            abort_with(
                400,
                "Line colors must be hex colors",
                cause=f"Invalid colors: {', '.join(invalid_colors)}.",
                remediation="Use colors like #0077BB.",
            )

    if _get_experiment_metadata(experiment) is None:
        abort_with(404, f"Experiment {experiment} not found")

    available_chart_keys = {descriptor.chart_key for descriptor in load_chart_descriptors()}

    for chart_keys in (body.overview_chart_keys, body.pioreactor_chart_keys):
        if chart_keys is UNSET or chart_keys is None:
            continue
        if len(chart_keys) != len(set(chart_keys)):
            abort_with(
                400,
                "Chart selections contain duplicates",
                cause="A chart key was submitted more than once.",
                remediation="Submit each chart key at most once.",
            )
        if unknown_chart_keys := set(chart_keys) - available_chart_keys:
            abort_with(
                400,
                "Chart selection contains unavailable charts",
                cause=f"Unknown chart keys: {', '.join(sorted(unknown_chart_keys))}.",
                remediation="Refresh the chart catalog and choose from the available charts.",
            )

    if body.overview_chart_keys is not UNSET:
        modify_app_db(
            """
            INSERT INTO experiment_chart_preferences (experiment, overview_chart_keys)
            VALUES (?, ?)
            ON CONFLICT(experiment) DO UPDATE SET overview_chart_keys = excluded.overview_chart_keys
            """,
            (
                experiment,
                (
                    None
                    if body.overview_chart_keys is None
                    else encode(body.overview_chart_keys).decode("utf-8")
                ),
            ),
        )

    if body.pioreactor_chart_keys is not UNSET:
        modify_app_db(
            """
            INSERT INTO experiment_chart_preferences (experiment, pioreactor_chart_keys)
            VALUES (?, ?)
            ON CONFLICT(experiment) DO UPDATE SET pioreactor_chart_keys = excluded.pioreactor_chart_keys
            """,
            (
                experiment,
                (
                    None
                    if body.pioreactor_chart_keys is None
                    else encode(body.pioreactor_chart_keys).decode("utf-8")
                ),
            ),
        )

    if body.overview_unit_colors is not UNSET:
        modify_app_db("DELETE FROM experiment_unit_colors WHERE experiment = ?", (experiment,))
        for unit, color in body.overview_unit_colors.items():
            modify_app_db(
                "INSERT INTO experiment_unit_colors (experiment, pioreactor_unit, color) VALUES (?, ?, ?)",
                (experiment, unit, color),
            )

    return jsonify(load_experiment_chart_preferences(experiment))


## CONFIG CONTROL


@api_bp.route("/config/zipped", methods=["GET"])
def get_zipped_configs() -> ResponseReturnValue:
    try:
        shared_config = _read_text(_get_shared_config_path())
    except Exception as e:
        publish_to_error_log(str(e), "get_zipped_configs")
        abort_with(400, str(e))

    task = fanout.broadcast_across_cluster(
        "GET",
        "/unit_api/config/specific",
        timeout=10,
        return_raw=True,
    )

    try:
        results = task.get(blocking=True, timeout=60)
    except (HueyException, TaskException):
        abort_with(
            500,
            "Timed out fetching configurations",
            cause="Timed out waiting for units to provide their unit-specific configurations.",
            remediation="Retry the request and check unit connectivity.",
        )

    archive = BytesIO()
    included_config_files = ["config.ini"]
    omitted_units: list[str] = []

    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zip_file:
        zip_file.writestr("config.ini", redact_config(shared_config))

        for unit, raw_result in results.items():
            if not isinstance(raw_result, dict) or raw_result.get("ok") is not True:
                omitted_units.append(unit)
                continue

            unit_config = raw_result.get("value")
            if unit_config is None:
                unit_config = b""
            elif not isinstance(unit_config, bytes):
                omitted_units.append(unit)
                continue

            archive_path = f"{unit}/unit_config.ini"
            zip_file.writestr(archive_path, redact_config(unit_config.decode("utf-8")))
            included_config_files.append(archive_path)

        zip_file.writestr(
            "metadata.json",
            encode(
                {
                    "metadata_version": 1,
                    "downloaded_at_utc": current_utc_timestamp(),
                    "included_config_files": included_config_files,
                    "omitted_units": omitted_units,
                }
            ),
        )

    archive.seek(0)
    return send_file(
        archive,
        as_attachment=True,
        download_name="configuration_inis.zip",
        mimetype="application/zip",
    )


@api_bp.route("/config/shared", methods=["GET"])
def get_shared_config() -> ResponseReturnValue:
    try:
        return attach_cache_control(
            Response(
                response=redact_config(_read_text(_get_shared_config_path())),
                status=200,
                mimetype="text/plain",
            ),
            max_age=10,
        )
    except Exception as e:
        publish_to_error_log(str(e), "get_shared_config")
        abort_with(400, str(e))


@api_bp.route("/config/shared", methods=["PUT", "PATCH"])
def update_shared_config() -> ResponseReturnValue:
    body = decode_request_body(structs.CodePatch)
    code = body.code

    try:
        code = restore_config(_validate_shared_config(code), _get_shared_config_path())
    except configparser.DuplicateSectionError as e:
        msg = f"Duplicate section [{e.section}] was found. Please fix and try again."
        publish_to_error_log(msg, "update_shared_config")
        abort_with(400, msg)
    except configparser.DuplicateOptionError as e:
        msg = f"Duplicate option, `{e.option}`, was found in section [{e.section}]. Please fix and try again."
        publish_to_error_log(msg, "update_shared_config")
        abort_with(400, msg)
    except configparser.ParsingError:
        msg = "Incorrect syntax. Please fix and try again."
        publish_to_error_log(msg, "update_shared_config")
        abort_with(400, msg)
    except ValueError as e:
        msg = str(e)
        publish_to_error_log(msg, "update_shared_config")
        abort_with(400, msg)
    except Exception as e:
        publish_to_error_log(str(e), "update_shared_config")
        abort_with(500, "Hm, something went wrong, check Pioreactor logs.")

    result = tasks.write_config_and_sync(
        str(_get_shared_config_path()),
        code,
        UNIVERSAL_IDENTIFIER,
        ("--shared",),
    )

    try:
        status, msg_or_exception = result(blocking=True, timeout=75)
    except (HueyException, TaskException):
        status, msg_or_exception = False, "sync-configs timed out."

    if not status:
        publish_to_error_log(msg_or_exception, "update_shared_config")
        abort_with(500, str(msg_or_exception))

    cache.invalidate_merged_config_cache(UNIVERSAL_IDENTIFIER)
    return {"status": "success"}, 200


def _config_history(filename: str, legacy_filename: str | None = None) -> ResponseReturnValue:
    rows = query_app_db(
        """
        SELECT filename, timestamp, data
        FROM config_files_histories
        WHERE filename IN (?, ?)
        ORDER BY timestamp DESC
        """,
        (filename, legacy_filename),
    )
    assert isinstance(rows, list)
    for row in rows:
        row["data"] = redact_config(row["data"])
    return attach_cache_control(jsonify(rows), max_age=0)


@api_bp.route("/config/shared/history", methods=["GET"])
def get_shared_config_history() -> ResponseReturnValue:
    return _config_history("config.ini")


@api_bp.route("/config/units/<pioreactor_unit>", methods=["GET"])
def get_config_for_pioreactor_unit(pioreactor_unit: str) -> ResponseReturnValue:
    """Get merged configs, optionally limiting $broadcast with repeated ``unit`` query parameters."""
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        all_units = get_all_units()
        requested_units = request.args.getlist("unit")
        if requested_units:
            unknown_units = [unit for unit in requested_units if unit not in all_units]
            if unknown_units:
                abort_with(
                    400,
                    f"Unknown Pioreactor unit: {unknown_units[0]}",
                    cause="The requested unit is not registered in this cluster.",
                    remediation="Choose the leader or a Pioreactor unit from inventory.",
                )
            pioreactor_units = list(dict.fromkeys(requested_units))
        else:
            pioreactor_units = all_units
    else:
        pioreactor_units = _single_registered_unit(pioreactor_unit)

    worker_units = [unit for unit in pioreactor_units if unit != HOSTNAME]
    result: dict[str, dict[str, t.Any]] = {"configs": {}, "errors": {}}

    if HOSTNAME in pioreactor_units:
        try:
            result["configs"][HOSTNAME] = _render_leader_merged_config()
        except Exception as e:
            publish_to_error_log(str(e), "get_config_for_pioreactor_unit")
            abort_with(400, str(e))

    if worker_units:
        worker_results = cache.multicast_get_with_leader_cache(
            cache.MERGED_CONFIG.namespace,
            cache.MERGED_CONFIG.endpoint,
            worker_units,
            timeout=10.0,
        )
        for unit in worker_units:
            worker_result = worker_results.get(unit)
            if worker_result is not None and tasks.fanout_result_succeeded(worker_result):
                result["configs"][unit] = redact_merged(worker_result["value"])
            elif tasks.fanout_result_failed(worker_result):
                result["errors"][unit] = worker_result
            else:
                result["errors"][unit] = tasks.fanout_failure(
                    unit,
                    "invalid_response",
                    f"Fetching merged config failed on {unit}.",
                    retryable=True,
                )

    if pioreactor_unit != UNIVERSAL_IDENTIFIER and pioreactor_unit in result["errors"]:
        failure = result["errors"][pioreactor_unit]
        error = failure["error"]
        status_code = failure["status_code"]
        abort_with(
            status_code if isinstance(status_code, int) and status_code >= 400 else 502,
            error["message"],
            cause=error.get("cause"),
            remediation=error.get("remediation")
            or "Check that the unit is online and its web server is healthy, then retry.",
        )

    return result


@api_bp.route("/config/units/<pioreactor_unit>/specific", methods=["GET"])
def get_specific_config_for_pioreactor_unit(pioreactor_unit: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch unit-specific config with $broadcast; choose a specific Pioreactor.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    if pioreactor_unit == HOSTNAME:
        return attach_cache_control(
            Response(
                response=redact_config(
                    _read_text(_get_leader_unit_specific_config_path(), allow_missing=True)
                ),
                status=200,
                mimetype="text/plain",
            ),
            max_age=0,
        )

    response: MureqResponse | None = None
    try:
        response = get_from_unit(
            registered_unit_or_abort(pioreactor_unit), "/unit_api/config/specific", timeout=10
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Fetching unit-specific config failed on {pioreactor_unit}.")

    return Response(
        redact_config(response.content.decode("utf-8")),
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "text/plain"),
    )


@api_bp.route("/config/units/<pioreactor_unit>/specific", methods=["PUT", "PATCH"])
def update_specific_config_for_pioreactor_unit(pioreactor_unit: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot update unit-specific config with $broadcast; choose a specific Pioreactor.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    body = decode_request_body(structs.CodePatch)
    code = normalize_ini_text(body.code)

    response: MureqResponse | None = None
    try:
        if pioreactor_unit == HOSTNAME:
            parser = ConfigParserMod()
            parser.read_string(code)
            build_config(_read_text(_get_shared_config_path()), code)
            path = _get_leader_unit_specific_config_path()
            path.write_text(restore_config(code, path), encoding="utf-8")
        else:
            if MASK in code:
                # Older workers would write the literal placeholder to disk.
                response = get_from_unit(
                    registered_unit_or_abort(pioreactor_unit), "/unit_api/config/specific", timeout=10
                )
                response.raise_for_status()
                if response.headers.get("X-Pioreactor-Masked-Config") != "1":
                    raise ValueError("Upgrade this worker before saving masked credentials.")
            response = put_into_unit(
                registered_unit_or_abort(pioreactor_unit),
                "/unit_api/config/specific",
                json={"code": code},
                timeout=30,
            )
            response.raise_for_status()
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
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(response, f"Updating unit-specific config failed on {pioreactor_unit}.")
    except Exception as e:
        publish_to_error_log(str(e), "update_specific_config_for_pioreactor_unit")
        abort_with(500, str(e))

    _insert_config_history_snapshot(_unit_specific_history_key(pioreactor_unit), code)
    cache.invalidate_merged_config_cache(pioreactor_unit)
    return {"status": "success"}, 200


@api_bp.route("/config/units/<pioreactor_unit>/specific/history", methods=["GET"])
def get_specific_config_history_for_pioreactor_unit(pioreactor_unit: str) -> ResponseReturnValue:
    if pioreactor_unit == UNIVERSAL_IDENTIFIER:
        abort_with(
            400,
            "Cannot fetch unit-specific config history with $broadcast; choose a specific Pioreactor.",
            remediation="Specify a concrete pioreactor_unit in the URL.",
        )

    return _config_history(
        _unit_specific_history_key(pioreactor_unit),
        _legacy_unit_specific_history_key(pioreactor_unit),
    )


@api_bp.route("/local_access_point", methods=["GET"])
def get_local_access_point() -> ResponseReturnValue:
    return attach_cache_control(
        jsonify({"active": is_using_local_access_point()}),
        max_age=10_000,
    )


### experiment profiles


@api_bp.route("/experiments/<experiment>/experiment_profiles/running", methods=["GET"])
def get_running_profiles(experiment: str) -> ResponseReturnValue:
    jobs = query_temp_local_metadata_db(
        """
        SELECT
            json_group_array(json_object(
                'job_name', m.job_name,
                'experiment', m.experiment,
                'job_id', m.job_id,
                'settings', (
                    SELECT json_group_object(s.setting, s.value)
                    FROM pio_job_published_settings s
                    WHERE s.job_id = m.job_id
                )
            )) as result
        FROM
            pio_job_metadata m
        WHERE
            m.is_running=1 and
            m.experiment = (?) AND
            m.job_name="experiment_profile"
        """,
        (experiment,),
        one=True,
    )
    assert isinstance(jobs, dict)

    return as_json_response(jobs["result"])


@api_bp.route("/experiments/<experiment>/experiment_profiles/recent", methods=["GET"])
def get_recent_experiment_profile_runs(experiment: str) -> ResponseReturnValue:
    recent_runs = query_app_db(
        """
        SELECT started_at, experiment_profile_name, experiment
        FROM experiment_profile_runs
        WHERE experiment = ?
        ORDER BY datetime(started_at) DESC
        """,
        (experiment,),
    )

    return attach_cache_control(jsonify(recent_runs), max_age=5)


@api_bp.route("/experiment_profiles", methods=["POST"])
def create_experiment_profile() -> ResponseReturnValue:
    """
    Create an experiment profile YAML file.

    JSON body:
    {
      "filename": "profile.yaml",
      "body": "<experiment profile YAML>"
    }
    """
    body = decode_request_body(structs.CreateExperimentProfileRequest)
    experiment_profile_body = body.body
    experiment_profile_filename = Path(body.filename).name

    # verify content
    try:
        profile = yaml_decode(experiment_profile_body, type=Profile)
    except Exception as e:
        # publish_to_error_log(msg, "create_experiment_profile")
        return abort_with(400, f"Validation error. {e}")

    validation = validate_profile(profile)
    if not validation.ok:
        abort_with(
            400,
            "Validation error.",
            cause="Experiment profile failed semantic validation.",
            remediation="Fix the reported diagnostics and retry.",
            diagnostics=validation.diagnostics,
        )

    # verify file
    try:
        if not is_valid_unix_filename(experiment_profile_filename):
            abort_with(400, "Validation error: Not valid unix name")

        if not (
            experiment_profile_filename.endswith(".yaml") or experiment_profile_filename.endswith(".yml")
        ):
            abort_with(400, "Validation error: must end in .yaml")

    except Exception:
        msg = "Invalid filename"
        # publish_to_error_log(msg, "create_experiment_profile")
        abort_with(400, msg)

    filepath = get_dot_pioreactor_path() / "experiment_profiles" / experiment_profile_filename

    # check if exists
    if filepath.exists():
        abort_with(400, "A profile already exists with that filename. Choose another.")

    # save file to disk
    save_task = tasks.save_file(
        str(filepath),
        experiment_profile_body,
    )
    if not wait_for_bool_task_result(save_task):
        abort_with(500, "Failed to save experiment profile.")

    return {"status": "success"}, 200


@api_bp.route("/experiment_profiles/<filename>", methods=["PATCH"])
def update_experiment_profile(filename: str) -> ResponseReturnValue:
    body = decode_request_body(structs.UpdateExperimentProfileRequest)
    experiment_profile_body = body.body
    experiment_profile_filename = Path(filename).name

    # verify content
    try:
        profile = yaml_decode(experiment_profile_body, type=Profile)
    except Exception as e:
        # publish_to_error_log(msg, "create_experiment_profile")
        abort_with(400, f"Validation error: {e}")

    validation = validate_profile(profile)
    if not validation.ok:
        abort_with(
            400,
            "Validation error.",
            cause="Experiment profile failed semantic validation.",
            remediation="Fix the reported diagnostics and retry.",
            diagnostics=validation.diagnostics,
        )

    # verify file - user could have provided a different filename so we still check this.
    try:
        if not is_valid_unix_filename(experiment_profile_filename):
            abort_with(400, "Validation error: not valid unix filename")

        if not (
            experiment_profile_filename.endswith(".yaml") or experiment_profile_filename.endswith(".yml")
        ):
            abort_with(400, "Validation error: must end in .yaml")

    except Exception as e:
        # publish_to_error_log(msg, "create_experiment_profile")
        abort_with(400, str(e))

    filepath = get_dot_pioreactor_path() / "experiment_profiles" / experiment_profile_filename

    # save file to disk
    save_task = tasks.save_file(
        str(filepath),
        experiment_profile_body,
    )
    if not wait_for_bool_task_result(save_task):
        abort_with(500, "Failed to save experiment profile.")

    return {"status": "success"}, 200


@api_bp.route("/experiment_profiles", methods=["GET"])
def get_experiment_profiles() -> ResponseReturnValue:
    try:
        profile_path = get_dot_pioreactor_path() / "experiment_profiles"

        parsed_yaml = []
        for file in profile_path.glob("*.y*ml"):
            try:
                file_stat = file.stat()
                # allow empty files, it's annoying to users otherwise (and maybe theres a bug that wipes yamls?)
                if file_stat.st_size == 0:
                    profile = Profile(version="1.0", experiment_profile_name=f"temporary name: {file.stem}")
                else:
                    profile = yaml_decode(file.read_bytes(), type=Profile)
            except (ValidationError, DecodeError, OSError) as e:
                publish_to_error_log(f"Yaml error in {file.name}: {e}", "get_experiment_profiles")
                continue

            parsed_yaml.append(
                (
                    file_stat.st_mtime,
                    {"experimentProfile": profile, "file": file.name, "fullpath": file.as_posix()},
                )
            )

        parsed_yaml.sort(key=lambda item: item[0], reverse=True)
        return attach_cache_control(jsonify([entry for _, entry in parsed_yaml]), max_age=5)
    except Exception as e:
        publish_to_error_log(str(e), "get_experiment_profiles")
        abort_with(400, str(e))


@api_bp.route("/experiment_profiles/<filename>", methods=["GET"])
def get_experiment_profile(filename: str) -> ResponseReturnValue:
    file = Path(filename).name
    try:
        if not (Path(file).suffix == ".yaml" or Path(file).suffix == ".yml"):
            raise IOError("must provide a YAML file")

        specific_profile_path = get_dot_pioreactor_path() / "experiment_profiles" / file
        return Response(
            response=specific_profile_path.read_text(),
            status=200,
            mimetype="text/plain",
        )
    except IOError as e:
        publish_to_error_log(str(e), "get_experiment_profile")
        abort_with(404, str(e))


@api_bp.route("/experiment_profiles/<filename>", methods=["DELETE"])
def delete_experiment_profile(filename: str) -> ResponseReturnValue:
    file = Path(filename).name
    try:
        if Path(file).suffix not in (".yaml", ".yml"):
            raise IOError("must provide a YAML file")

        specific_profile_path = get_dot_pioreactor_path() / "experiment_profiles" / file
        if not specific_profile_path.exists():
            raise IOError(f"{file} does not exist.")

        delete_task = tasks.rm(str(specific_profile_path))
        if not wait_for_bool_task_result(delete_task):
            abort_with(500, "Failed to delete experiment profile.")
        publish_to_log(f"Deleted profile {filename}.", "delete_experiment_profile")
        return {"status": "success"}, 200
    except IOError as e:
        publish_to_error_log(str(e), "delete_experiment_profile")
        abort_with(404, str(e))
    except WerkzeugHTTPException:
        raise
    except Exception as e:
        publish_to_error_log(str(e), "delete_experiment_profile")
        abort_with(500, str(e))


##### Worker endpoints


@api_bp.route("/units", methods=["GET"])
def get_list_of_units() -> ResponseReturnValue:
    # Get a list of all units (workers + leader)
    all_units = get_all_units()
    return jsonify([{"pioreactor_unit": u} for u in all_units])


@api_bp.route("/workers", methods=["GET"])
def get_list_of_workers() -> ResponseReturnValue:
    # Get a list of all workers
    all_workers = t.cast(
        list[dict[str, t.Any]],
        query_app_db(
            "SELECT pioreactor_unit, added_at, is_active, model_name, model_version FROM workers ORDER BY pioreactor_unit;"
        ),
    )
    config = ConfigParserMod()
    config.read(_get_shared_config_path())
    for worker in all_workers:
        address = config.get("cluster.addresses", worker["pioreactor_unit"], fallback="")
        try:
            parsed_address = ipaddress.ip_address(address)
        except ValueError:
            worker["ipv4_address"] = None
        else:
            worker["ipv4_address"] = address if parsed_address.version == 4 else None
    return jsonify(all_workers)


@api_bp.route("/workers/discover", methods=["GET"])
def discover_available_workers() -> ResponseReturnValue:
    """
    Discover pioreactor workers on the network that aren't registered here or in another cluster.
    """
    from pioreactor.utils.networking import discover_workers_on_network

    existing = get_all_workers()
    discovered = [w for w in discover_workers_on_network(terminate=True) if w.hostname not in existing]
    with ThreadPoolExecutor(max_workers=16) as executor:
        is_free = list(executor.map(lambda w: is_free_to_join(w.ipv4_address), discovered))
    return jsonify([{"pioreactor_unit": w.hostname} for w, free in zip(discovered, is_free) if free])


def is_free_to_join(address: str) -> bool:
    """False only if the unit says it's in another cluster. The unit checks again when it joins."""
    try:
        response = get_from(address, "/unit_api/health", timeout=2)
        response.raise_for_status()
        health = response.json()
    except HTTPException:
        return True

    leader = health.get("leader_hostname")
    in_another_cluster = leader and leader not in (HOSTNAME, health["pioreactor_unit"])
    return not in_another_cluster and not health.get("has_workers")


@api_bp.route("/workers/setup", methods=["POST"])
def setup_worker_pioreactor() -> DelayedResponseReturnValue:
    """
    Provision and register a newly discovered worker. Returns 202 with a task to poll.

    JSON body:
    {
      "name": "pio01",
      "version": "24.0.0",
      "model": "pioreactor_40ml"
    }
    """
    data = decode_request_body(structs.SetupWorkerRequest)
    new_name = data.name
    version = data.version
    model = data.model
    ipv4_address = (data.ipv4_address or "").strip()

    if not isinstance(new_name, str) or not pioreactor_unit_name_can_be_persisted(new_name):
        abort_with(
            400,
            "Invalid worker name",
            cause="Worker names must be alphanumeric hostnames.",
            remediation="Use the Pioreactor hostname, without a .local suffix. Don't use the IP address, or any non-alphanumeric characters.",
        )

    if ipv4_address:
        try:
            parsed_address = ipaddress.ip_address(ipv4_address)
        except ValueError:
            abort_with(400, "Invalid IPv4 address")
        if parsed_address.version != 4:
            abort_with(400, "Invalid IPv4 address")

    try:
        task = tasks.add_new_pioreactor(new_name, version, model, ipv4_address or None)
    except Exception as e:
        return abort_with(404, str(e))

    # Setup can take minutes, so don't hold the single FastCGI process; the UI polls the task.
    return create_task_response(task)


@api_bp.route("/workers", methods=["PUT"])
def add_worker() -> ResponseReturnValue:
    """Register a worker without changing an existing worker on retry.

    A new worker returns 201. Retrying an existing worker returns 200 and
    preserves its added time, active status, model metadata, and assignment.
    Use the worker-specific status and model routes to change those fields.
    """
    data = decode_request_body(structs.AddWorkerRequest)
    pioreactor_unit = data.pioreactor_unit
    model_name = data.model_name
    model_version = data.model_version

    if not isinstance(pioreactor_unit, str) or not pioreactor_unit_name_can_be_persisted(pioreactor_unit):
        abort_with(
            400,
            "Invalid worker name",
            cause="Worker names must be alphanumeric hostnames.",
            remediation="Use the Pioreactor hostname, without a .local suffix. Don't use the IP address, or any non-alphanumeric characters.",
        )

    added_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    nrows = modify_app_db(
        """
        INSERT INTO workers (pioreactor_unit, added_at, is_active, model_name, model_version)
        VALUES (?, ?, 1, ?, ?)
        ON CONFLICT(pioreactor_unit) DO NOTHING
        """,
        (pioreactor_unit, added_at, model_name, model_version),
    )
    if nrows > 0:
        return {"status": "success", "added_at": added_at}, 201

    return {"status": "success"}, 200


@api_bp.route("/workers/<pioreactor_unit>/registration/<added_at>", methods=["DELETE"])
def rollback_worker_registration(pioreactor_unit: str, added_at: str) -> ResponseReturnValue:
    """Undo the inventory row created by a failed setup, without contacting the worker."""
    modify_app_db(
        """
        DELETE FROM workers WHERE pioreactor_unit = ? AND added_at = ?
        AND NOT EXISTS (
            SELECT 1 FROM experiment_worker_assignments WHERE pioreactor_unit = workers.pioreactor_unit
        )
        """,
        (pioreactor_unit, added_at),
    )
    return "", 204


@api_bp.route("/workers/<pioreactor_unit>", methods=["DELETE"])
def delete_worker(pioreactor_unit: str) -> ResponseReturnValue:
    row_count = modify_app_db("DELETE FROM workers WHERE pioreactor_unit=?;", (pioreactor_unit,))
    if row_count > 0:
        if pioreactor_unit == HOSTNAME:
            tasks.multicast("POST", "/unit_api/jobs/stop/all", [pioreactor_unit])
        else:
            modify_app_db(
                "DELETE FROM config_files_histories WHERE filename IN (?, ?);",
                (
                    _unit_specific_history_key(pioreactor_unit),
                    _legacy_unit_specific_history_key(pioreactor_unit),
                ),
            )

            remove_config_values_in_file(_get_shared_config_path(), [("cluster.addresses", pioreactor_unit)])

            # The worker checks the target hostname before leaving. Removal is the leader's call, so it
            # stops the worker's activities. An unreachable worker keeps its config until `pio cluster leave`.
            tasks.multicast(
                "POST",
                "/unit_api/cluster/leave",
                [pioreactor_unit],
                json={"stop_activities": True, "leader": HOSTNAME},
            )

        cache.invalidate_merged_config_cache(pioreactor_unit)
        publish_to_log(
            f"Removed `{pioreactor_unit}` from inventory.",
            level="INFO",
            task="assignment",
        )

        return {"status": "success"}, 202
    else:
        abort_with(
            404,
            f"Worker {pioreactor_unit} not found",
            cause="Worker name not found in database.",
            remediation="Check the unit name or add the worker to the inventory.",
        )


@api_bp.route("/workers/<pioreactor_unit>/is_active", methods=["PUT"])
def change_worker_status(pioreactor_unit: str) -> ResponseReturnValue:
    registered_worker_or_abort(pioreactor_unit)

    # Get the new status from the request body
    data = decode_request_body(structs.ChangeWorkerStatusRequest)
    new_status = data.is_active

    if new_status not in [0, 1]:
        abort_with(
            400,
            "Invalid status. Status must be integer 0 or 1.",
            cause=f"Received status '{new_status}'.",
            remediation="Send is_active as 0 or 1.",
        )

    # The unit owns whether it's active, and stops its own activities when deactivated.
    response: MureqResponse | None = None
    try:
        response = put_into_unit(
            pioreactor_unit,
            "/unit_api/active",
            json={"is_active": new_status},
            timeout=5,
        )
        response.raise_for_status()
    except HTTPErrorStatus:
        abort_with_worker_error(response, f"Could not update {pioreactor_unit}. Check its logs and retry.")
    except HTTPException:
        if new_status == 1:
            abort_with_worker_error(
                None, f"Could not activate {pioreactor_unit}. Check its connection and retry."
            )
        # Deactivating an unreachable unit changes only the mirror, so the leader skips it until
        # it's set active again.
        publish_to_log(
            f"`{pioreactor_unit}` is unreachable, so it's Inactive on the leader only. The leader skips it until it's set Active again.",
            task="worker_status",
            level="WARNING",
        )

    modify_app_db(
        "UPDATE workers SET is_active = (?) WHERE pioreactor_unit = (?)",
        (new_status, pioreactor_unit),
    )
    return {"status": "success"}, 200


@api_bp.route("/workers/<pioreactor_unit>/reported_active", methods=["PUT"])
def update_reported_worker_active(pioreactor_unit: str) -> ResponseReturnValue:
    # A unit reports whether it's active. Mirror-only: forwarding to the unit would loop.
    registered_worker_or_abort(pioreactor_unit)

    data = decode_request_body(structs.ChangeWorkerStatusRequest)
    if data.is_active not in [0, 1]:
        abort_with(400, "Invalid status. Status must be integer 0 or 1.")
    row_count = modify_app_db(
        "UPDATE workers SET is_active = ? WHERE pioreactor_unit = ? AND is_active != ?",
        (data.is_active, pioreactor_unit, data.is_active),
    )
    if row_count > 0:
        logger.debug(f"`{pioreactor_unit}` reported it's {'active' if data.is_active else 'inactive'}.")
    return {"status": "success"}, 200


@api_bp.route("/workers/<pioreactor_unit>/model", methods=["PUT"])
def change_worker_model(pioreactor_unit: str) -> ResponseReturnValue:
    registered_worker_or_abort(pioreactor_unit)

    data = decode_request_body(structs.ChangeWorkerModelRequest)
    response: MureqResponse | None = None
    try:
        response = put_into_unit(
            pioreactor_unit,
            "/unit_api/model",
            json=to_builtins(data),
            timeout=5,
        )
        response.raise_for_status()
    except (HTTPErrorStatus, HTTPException):
        abort_with_worker_error(
            response, f"Could not update {pioreactor_unit}'s model. Check its connection and retry."
        )

    modify_app_db(
        "UPDATE workers SET model_name=?, model_version=? WHERE pioreactor_unit=?",
        (data.model_name, data.model_version, pioreactor_unit),
    )
    return {"status": "success"}, 200


@api_bp.route("/workers/<pioreactor_unit>/reported_model", methods=["PUT"])
def update_reported_worker_model(pioreactor_unit: str) -> ResponseReturnValue:
    # A unit reports the model it stores. Mirror-only: forwarding to the unit would loop. Not
    # checked against the leader's registry, since the unit's registry decides what's valid.
    registered_worker_or_abort(pioreactor_unit)

    data = decode_request_body(structs.ChangeWorkerModelRequest)
    row_count = modify_app_db(
        """
        UPDATE workers SET model_name=?, model_version=?
        WHERE pioreactor_unit=? AND (model_name IS NOT ? OR model_version IS NOT ?)
        """,
        (data.model_name, data.model_version, pioreactor_unit, data.model_name, data.model_version),
    )
    if row_count > 0:
        logger.debug(f"`{pioreactor_unit}` reported its model: {data.model_name} v{data.model_version}.")
    return {"status": "success"}, 200


@api_bp.route("/workers/<pioreactor_unit>/model", methods=["GET"])
def get_worker_model_and_metadata(pioreactor_unit: str) -> ResponseReturnValue:
    # Query the database for a worker's model and metadata
    result = query_app_db(
        """
        SELECT pioreactor_unit, model_name, model_version
        FROM workers
        WHERE pioreactor_unit = ?
        """,
        (pioreactor_unit,),
        one=True,
    )
    if result is None:
        return abort_with(
            404,
            "Worker not found",
            cause="Worker name not found in database.",
            remediation="Check the unit name or add the worker to the inventory.",
        )

    assert isinstance(result, dict)
    if not result["model_version"] or not result["model_name"]:
        return abort_with(
            404,
            f"Model not set for worker {pioreactor_unit}.",
            cause="Model not set in database.",
            remediation="Set the model of this worker.",
        )
    else:
        definition = _get_worker_model_definition(
            pioreactor_unit, result["model_name"], result["model_version"]
        )
        return attach_cache_control(
            jsonify(
                {
                    "pioreactor_unit": result["pioreactor_unit"],
                    **to_builtins(definition),
                }
            )
        )


def _get_worker_model_definition(pioreactor_unit: str, model_name: str, model_version: str) -> structs.Model:
    # The unit owns its model, so its answer wins. The leader's registry covers
    # offline units and units whose registry lacks their model's definition.
    try:
        response = get_from_unit(
            pioreactor_unit,
            "/unit_api/model",
            timeout=2,
        )
        response.raise_for_status()
        return convert(response.json(), type=structs.Model)
    except (HTTPException, HTTPErrorStatus, DecodeError, ValidationError):
        pass

    try:
        return get_registered_models()[(model_name, model_version)]
    except KeyError:
        abort_with(
            409,
            f"Model {model_name} v{model_version} for {pioreactor_unit} is not defined on the leader, and {pioreactor_unit} did not provide its definition.",
            cause="The model is missing from the leader's registry and the worker is unreachable or doesn't define it.",
            remediation=f"Bring {pioreactor_unit} online, or add the model's YAML file to the leader's ~/.pioreactor/models/.",
        )


@api_bp.route("/workers/<pioreactor_unit>", methods=["GET"])
def get_worker(pioreactor_unit: str) -> ResponseReturnValue:
    # experiment is the worker's current assignment, or null when unassigned.
    result = query_app_db(
        """
        SELECT w.pioreactor_unit, w.added_at, w.is_active, w.model_name, w.model_version, a.experiment
        FROM workers w
        LEFT JOIN experiment_worker_assignments a
          on w.pioreactor_unit = a.pioreactor_unit
        WHERE w.pioreactor_unit = ?
        """,
        (pioreactor_unit,),
        one=True,
    )

    if result:
        return jsonify(result)
    else:
        abort_with(
            404,
            f"Worker `{pioreactor_unit}` not found.",
            cause=f"Worker '{pioreactor_unit}' not in leader database.",
            remediation="Check the unit name or add the worker to the inventory.",
        )


### Experiment worker assignments


@api_bp.route("/workers/<pioreactor_unit>/experiment_history", methods=["GET"])
def get_worker_experiment_history(pioreactor_unit: str) -> ResponseReturnValue:
    # One read snapshot. Removing a worker must never look like an explicit
    # unassignment to a departing unit. Return 404 for missing inventory.
    rows = query_app_db(
        f"""
        WITH participation AS ({_experiment_participation("pioreactor_unit")})
        SELECT p.experiment, e.created_at, e.started_at, e.description,
               p.assigned_at, p.unassigned_at, p.model_name, p.model_version, p.software_version
        FROM workers w
        LEFT JOIN participation p ON p.pioreactor_unit = w.pioreactor_unit
        LEFT JOIN experiments e ON e.experiment = p.experiment
        WHERE w.pioreactor_unit = ?1
        ORDER BY p.assigned_at
        """,
        (pioreactor_unit,),
    )
    if not rows:
        abort_with(404, f"Worker `{pioreactor_unit}` is not registered.")
    assert isinstance(rows, list)
    return jsonify(
        leader=HOSTNAME,
        pioreactor_unit=pioreactor_unit,
        assignments=[row for row in rows if row["experiment"] is not None],
    )


def publish_worker_experiment_assignment(
    pioreactor_unit: str,
    experiment: str | None,
    assigned_at: str | None,
) -> bool:
    if pioreactor_unit != HOSTNAME:
        # A delayed notification always refreshes the latest state. The worker
        # also reconciles periodically if this request fails.
        try:
            tasks.request_unit_task(
                "POST",
                pioreactor_unit,
                "/unit_api/cluster/sync_experiments",
                json={"leader": HOSTNAME},
                timeout=10,
            )
        except (HueyException, sqlite3.Error) as error:
            logger.warning(f"Unable to queue experiment sync for `{pioreactor_unit}`: {error}")

    topic = f"pioreactor/{pioreactor_unit}/$experiment/assignment"
    payload = {
        "pioreactor_unit": pioreactor_unit,
        "experiment": experiment,
        "assigned_at": assigned_at,
        "updated_at": current_utc_timestamp(),
    }

    try:
        publish(topic, encode(payload), retain=True, qos=QOS.AT_LEAST_ONCE)
    except Exception as error:
        logger.error(
            f"Unable to publish retained experiment assignment for `{pioreactor_unit}`: {error}",
            exc_info=True,
        )
        return False
    return True


@api_bp.route("/workers/assignments", methods=["GET"])
def get_workers_and_experiment_assignments() -> ResponseReturnValue:
    # Get the experiment that a worker is assigned to along with its status
    result = query_app_db(
        """
        SELECT w.pioreactor_unit, a.experiment, w.is_active
        FROM workers w
        LEFT JOIN experiment_worker_assignments a
          on w.pioreactor_unit = a.pioreactor_unit
        ORDER BY w.pioreactor_unit
        """,
    )
    if result:
        return attach_cache_control(jsonify(result), max_age=2)
    else:
        return attach_cache_control(jsonify([]), max_age=2)


@api_bp.route("/experiments/active", methods=["GET"])
def get_active_experiments() -> ResponseReturnValue:
    """Get list of experiments with at least one active worker assigned"""
    try:
        # same columns as GET /api/experiments, filtered to experiments with ≥1 active worker
        result = query_app_db(
            _get_experiment_metadata_query("experiments")
            + """
            WHERE EXISTS (
                SELECT 1
                FROM experiment_worker_assignments a
                JOIN workers w
                    ON a.pioreactor_unit = w.pioreactor_unit
                WHERE a.experiment = e.experiment
                  AND w.is_active = 1
            )
            ORDER BY e.created_at DESC
            """
        )
        assert result is None or isinstance(result, list)
        result = _serialize_experiment_rows(result)
        return attach_cache_control(jsonify(result or []), max_age=2)
    except Exception as e:
        publish_to_error_log(str(e), "get_active_experiments")
        abort_with(500, str(e))


@api_bp.route("/workers/assignments", methods=["DELETE"])
@local_file_lock("experiment-assignments.lock")
def remove_all_workers_from_all_experiments() -> DelayedResponseReturnValue:
    workers = query_app_db("SELECT pioreactor_unit FROM experiment_worker_assignments")

    # unassign all
    modify_app_db(
        "DELETE FROM experiment_worker_assignments",
    )
    if isinstance(workers, list):
        for worker in workers:
            publish_worker_experiment_assignment(worker["pioreactor_unit"], None, None)

    task = fanout.broadcast_across_workers("POST", "/unit_api/jobs/stop/all")
    publish_to_log(
        "Removed all worker assignments.",
        level="INFO",
        task="unassignment",
    )

    return create_task_response(task)


@api_bp.route("/experiments/assignment_count", methods=["GET"])
def get_experiments_worker_assignments() -> ResponseReturnValue:
    # Get the number of pioreactors assigned to an experiment.
    result = query_app_db(
        """
        SELECT e.experiment, count(a.pioreactor_unit) as worker_count
        FROM experiments e
        JOIN experiment_worker_assignments a
          on e.experiment = a.experiment
        JOIN workers w -- make sure the worker is still part of the inventory
          on w.pioreactor_unit = a.pioreactor_unit
        GROUP BY 1
        HAVING count(a.pioreactor_unit) > 0
        """,
    )
    return attach_cache_control(jsonify(result or []), max_age=3)


@api_bp.route("/workers/<pioreactor_unit>/experiment", methods=["GET"])
def get_experiment_assignment_for_worker(pioreactor_unit: str) -> ResponseReturnValue:
    # Get the experiment that a worker is assigned to along with its active status
    result = query_app_db(
        """
        SELECT w.pioreactor_unit, w.is_active, a.experiment, w.model_name, w.model_version
        FROM workers w
        LEFT JOIN experiment_worker_assignments a
          on w.pioreactor_unit = a.pioreactor_unit
        WHERE w.pioreactor_unit = ?
        """,
        (pioreactor_unit,),
        one=True,
    )
    assert isinstance(result, dict | None)
    if result is None:
        abort_with(
            404,
            f"Worker {pioreactor_unit} not found.",
            cause=f"Worker '{pioreactor_unit}' not in leader database.",
            remediation="Check the unit name or add the worker to the inventory.",
        )
    elif result["experiment"] is None:
        abort_with(
            404,
            f"Worker `{pioreactor_unit}` is not assigned to any experiment.",
            cause=f"No experiment assignment for worker '{pioreactor_unit}'.",
            remediation="Assign the worker to an experiment before querying its assignment.",
        )
    else:
        return attach_cache_control(jsonify(result), max_age=0)


@api_bp.route("/experiments/<experiment>/workers", methods=["GET"])
def get_list_of_workers_for_experiment(experiment: str) -> ResponseReturnValue:
    workers = query_app_db(
        """
        SELECT w.pioreactor_unit, w.is_active, w.model_name, w.model_version
        FROM experiment_worker_assignments a
        JOIN workers w
          on w.pioreactor_unit = a.pioreactor_unit
        WHERE experiment = ?
        ORDER BY w.pioreactor_unit
        """,
        (experiment,),
    )
    return attach_cache_control(jsonify(workers), max_age=2)


@api_bp.route("/experiments/<experiment>/historical_worker_assignments", methods=["GET"])
def get_list_of_historical_workers_for_experiment(experiment: str) -> ResponseReturnValue:
    workers = query_app_db(
        """
         -- Only the current assignment table determines membership after an offline leave.
         SELECT h.pioreactor_unit, h.experiment, MAX(a.pioreactor_unit IS NOT NULL) AS is_currently_assigned_to_experiment
         FROM experiment_worker_assignments_history h
         LEFT JOIN experiment_worker_assignments a USING (pioreactor_unit, experiment)
         WHERE h.experiment=?
         GROUP by 1,2;
        """,
        (experiment,),
    )
    return jsonify(workers)


@api_bp.route("/experiments/<experiment>/workers", methods=["PUT"])
@local_file_lock("experiment-assignments.lock", shared=True)
def add_worker_to_experiment(experiment: str) -> ResponseReturnValue:
    """Assign a worker and publish the current assignment, including on a retry.

    Assigning the worker to a different experiment remains a reassignment: it
    closes the previous history entry and stops jobs from that experiment.
    Serialize assignment changes through their retained publication so an older
    request cannot overwrite the broker with a superseded assignment.
    """
    data = decode_request_body(structs.AddWorkerToExperimentRequest)
    pioreactor_unit = data.pioreactor_unit

    registered_worker_or_abort(pioreactor_unit)
    with local_file_lock(f"experiment-assignment-{quote(pioreactor_unit, safe='')}.lock"):
        return _assign_worker(pioreactor_unit, experiment)


def _assign_worker(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    # Reassignment is modeled as replacing the worker's current assignment row.
    # With recursive triggers enabled on the app DB connection, the implicit delete
    # from INSERT OR REPLACE updates experiment_worker_assignments_history correctly.
    previous = query_app_db(
        "SELECT experiment, assigned_at FROM experiment_worker_assignments WHERE pioreactor_unit = ?",
        (pioreactor_unit,),
        one=True,
    )
    if isinstance(previous, dict) and previous["experiment"] == experiment:
        assigned_at = previous["assigned_at"]
    else:
        assigned_at = current_utc_timestamp()
        row_count = modify_app_db(
            "INSERT OR REPLACE INTO experiment_worker_assignments (pioreactor_unit, experiment, assigned_at) "
            "SELECT ?, experiment, ? FROM experiments WHERE experiment = ?",
            (pioreactor_unit, assigned_at, experiment),
        )
        if row_count == 0:
            if not query_app_db("SELECT 1 FROM experiments WHERE experiment = ?", (experiment,), one=True):
                abort_with(404, f"Experiment {experiment} not found")
            abort_with(500, "Failed to assign the worker.", remediation="Check database logs and retry.")
        if isinstance(previous, dict):
            multicast_to_worker(
                "POST",
                pioreactor_unit,
                "/unit_api/jobs/stop",
                json={"experiment": previous["experiment"]},
            )

        publish_to_experiment_log(
            f"Assigned pioreactor `{pioreactor_unit}` to experiment `{experiment}`.",
            experiment=experiment,
            task="assignment",
            level="INFO",
        )

    if not publish_worker_experiment_assignment(pioreactor_unit, experiment, assigned_at):
        abort_with(
            503,
            "Assignment saved, but publishing it to the MQTT broker failed.",
            remediation="Retry the same assignment once the MQTT broker is available.",
        )
    return {"status": "success"}, 200


@api_bp.route("/experiments/<experiment>/workers/<pioreactor_unit>", methods=["DELETE"])
@local_file_lock("experiment-assignments.lock", shared=True)
def remove_worker_from_experiment(experiment: str, pioreactor_unit: str) -> ResponseReturnValue:
    registered_worker_or_abort(pioreactor_unit)
    with local_file_lock(f"experiment-assignment-{quote(pioreactor_unit, safe='')}.lock"):
        return _unassign_worker(pioreactor_unit, experiment)


def _unassign_worker(pioreactor_unit: str, experiment: str) -> ResponseReturnValue:
    row_count = modify_app_db(
        "DELETE FROM experiment_worker_assignments WHERE pioreactor_unit = ? AND experiment = ?",
        (pioreactor_unit, experiment),
    )
    if row_count > 0:
        publish_worker_experiment_assignment(pioreactor_unit, None, None)
        multicast_to_worker("POST", pioreactor_unit, "/unit_api/jobs/stop", json={"experiment": experiment})
        publish_to_experiment_log(
            f"Removed `{pioreactor_unit}` from `{experiment}`.",
            experiment=experiment,
            level="INFO",
            task="assignment",
        )
        return {"status": "success"}, 200
    else:
        abort_with(
            404,
            f"Worker {pioreactor_unit} not found",
            cause="Worker name not found in database or not assigned to experiment.",
            remediation="Check the unit name and assignment, then retry.",
        )


@api_bp.route("/experiments/<experiment>/workers", methods=["DELETE"])
@local_file_lock("experiment-assignments.lock")
def remove_workers_from_experiment(experiment: str) -> DelayedResponseReturnValue:
    workers = query_app_db(
        "SELECT pioreactor_unit FROM experiment_worker_assignments WHERE experiment = ?",
        (experiment,),
    )

    # unassign all from specific experiment
    modify_app_db(
        "DELETE FROM experiment_worker_assignments WHERE experiment = ?",
        (experiment,),
    )
    if isinstance(workers, list):
        for worker in workers:
            publish_worker_experiment_assignment(worker["pioreactor_unit"], None, None)

    task = fanout.broadcast_across_workers("POST", "/unit_api/jobs/stop", json={"experiment": experiment})
    publish_to_experiment_log(
        f"Removed all workers from experiment `{experiment}`.",
        experiment=experiment,
        level="INFO",
        task="assignment",
    )

    return create_task_response(task)
