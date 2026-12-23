# -*- coding: utf-8 -*-
import contextlib
import logging
import re
import sqlite3
from collections.abc import Generator
from http.client import HTTPMessage
from unittest.mock import MagicMock
from unittest.mock import patch
from urllib.parse import unquote
from urllib.parse import urlparse

import pytest
from msgspec.json import encode
from pioreactor import pubsub
from pioreactor import types as pt
from pioreactor.config import config
from pioreactor.logging import CustomLogger
from pioreactor.mureq import Response
from pioreactor.pubsub import publish
from pioreactor.structs import ODReadings
from pioreactor.structs import RawODReading
from pioreactor.utils.timing import to_datetime

from .utils import wait_for_broker


def clear_retained_test_messages() -> None:
    topics: list[str] = []

    def collect(message: pt.MQTTMessage) -> None:
        if message.retain:
            topics.append(message.topic)

    # Mosquitto queues QoS 0 retained messages before acknowledging the next
    # publish on this connection. Wait again so deletions finish before the next test.
    with pubsub.subscribe_and_callback(collect, "pioreactor/#", qos=0) as client:
        wait_for_broker(client)
        if topics:
            for topic in topics:
                client.publish(topic, None, retain=True)
            wait_for_broker(client)


def clear_test_caches(storage_key: str, names: tuple[str, ...], test_name: str | None = None) -> None:
    # Caches are created lazily. Only delete from existing, explicitly named tables.
    with contextlib.closing(sqlite3.connect(config.get("storage", storage_key), timeout=15)) as db, db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in names:
            if f"cache_{name}" in tables:
                db.execute(f"DELETE FROM cache_{name}")
        if test_name is not None:
            for name in ("alt_media_fraction", "current_volume_ml"):
                if f"cache_{name}" in tables:
                    db.execute(f"DELETE FROM cache_{name} WHERE key = ?", (test_name,))


def _clear_test_artifacts(test_name: str) -> None:
    from pioreactor.utils.job_manager import JobManager

    # LED actions can borrow a job's client, and a failed dosing startup creates
    # its own logger. Both can leave handlers bound to the previous experiment.
    for name in ("led_intensity", "dosing_automation"):
        CustomLogger(logging.getLogger(name), {}).clean_up()
    clear_test_caches("temporary_cache", ("pwm_dc", "led_locks", "pwm_locks", "leds"))
    clear_test_caches(
        "persistent_cache",
        (
            "pioreactor_model",
            "unit_active",
            "active_calibrations",
            "active_estimators",
            "bioreactor",
            "camera_stills",
            "camera_settings",
        ),
        test_name,
    )

    clear_retained_test_messages()

    with JobManager() as job_manager:
        job_manager.clear()


@pytest.fixture(scope="session", autouse=True)
def start_test_session_with_clean_artifacts(request: pytest.FixtureRequest) -> None:
    if request.session.items:
        _clear_test_artifacts(request.session.items[0].name)


@pytest.fixture(autouse=True)
def clean_test_artifacts_after_test(request: pytest.FixtureRequest) -> Generator[None, None, None]:
    yield

    _clear_test_artifacts(request.node.name)


@pytest.fixture()
def active_workers_in_cluster():
    return ["unit1", "unit2"]


@pytest.fixture
def local_profile_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve profile setting reads through this test worker's real API and job database."""
    from pioreactor.web.app import create_app

    client = create_app().test_client()

    def get_from_unit(unit: str, endpoint: str, *, timeout: float) -> Response:
        result = client.get(endpoint)
        return Response(endpoint, result.status_code, HTTPMessage(), result.data)

    monkeypatch.setattr("pioreactor.experiment_profiles.parser.get_from_unit", get_from_unit)


@pytest.fixture
def profile_settings(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str, str], object]:
    settings: dict[tuple[str, str, str], object] = {}

    def get_setting(unit: str, endpoint: str, *, timeout: float) -> Response:
        match = re.fullmatch(r"/unit_api/experiments/_testing_experiment/jobs/([^/]+)", endpoint)
        assert match is not None
        job = unquote(match[1])
        values = {
            key: value for (worker, name, key), value in settings.items() if (worker, name) == (unit, job)
        }
        if not values:
            return Response(endpoint, 404, HTTPMessage(), b"{}")
        return Response(
            endpoint, 200, HTTPMessage(), encode({"state": values.pop("$state", None), "settings": values})
        )

    monkeypatch.setattr("pioreactor.experiment_profiles.parser.get_from_unit", get_setting)
    return settings


@pytest.fixture(autouse=True)
def mock_external_leader_webserver_apis(mocker, active_workers_in_cluster):
    worker_details = {
        "unit1": {
            "pioreactor_unit": "unit1",
            "is_active": 1,
            "model_name": "pioreactor_20ml",
            "model_version": "1.1",
        },
        "unit2": {
            "pioreactor_unit": "unit2",
            "is_active": 1,
            "model_name": "pioreactor_40ml",
            "model_version": "1.0",
        },
        "notactiveworker": {
            "pioreactor_unit": "notactiveworker",
            "is_active": 0,
            "model_name": "pioreactor_20ml",
            "model_version": "1.1",
        },
    }

    def mock_get_response(endpoint):
        mm = MagicMock()
        if endpoint.endswith("/api/workers"):
            mm.json.return_value = [worker_details[unit] for unit in active_workers_in_cluster] + [
                worker_details["notactiveworker"]
            ]
            return mm
        elif re.search(r"/api/workers/[^/]+$", endpoint):
            unit = endpoint.rsplit("/", 1)[-1]
            mm.json.return_value = worker_details[unit]
            return mm
        elif re.search("/api/experiments/.*/workers", endpoint):
            mm.json.return_value = [worker_details[unit] for unit in active_workers_in_cluster]
            return mm
        elif re.search("/api/workers/.*/experiment", endpoint):
            unit = endpoint.split("/")[-2]
            details = worker_details.get(unit, {"is_active": 1})
            mm.json.return_value = {**details, "experiment": "_testing_experiment"}
            return mm
        else:
            raise ValueError(f"No leader API mock is configured for endpoint: {endpoint}")

    mock_get = mocker.patch(
        "pioreactor.cluster_management.get_from_leader", autospec=True, side_effect=mock_get_response
    )

    # whoami's live experiment lookup asks the leader directly; leave pubsub's other leader requests alone.
    real_pubsub_get_from_leader = pubsub.get_from_leader

    def mock_pubsub_get_from_leader(endpoint, *args, **kwargs):
        if re.search(r"/api/workers/[^/]+/experiment$", endpoint):
            return mock_get_response(endpoint)
        return real_pubsub_get_from_leader(endpoint, *args, **kwargs)

    mocker.patch("pioreactor.pubsub.get_from_leader", side_effect=mock_pubsub_get_from_leader)

    return mock_get


class CapturedRequest:
    def __init__(self, method, url, headers, body, json, params) -> None:
        self.method = method
        self.url = url
        self.headers = headers
        self.body = body
        self.json = json
        self.params = params

        r = urlparse(url)

        self.path = r.path

    def __lt__(self, other):
        return self.path < other.path


@contextlib.contextmanager
def capture_requests():
    bucket = []

    def mock_request(method, url, **kwargs):
        # Capture the request details
        headers = kwargs.get("headers")
        body = kwargs.get("body", None)
        json = kwargs.get("json", None)
        params = kwargs.get("params", None)
        bucket.append(CapturedRequest(method, url, headers, body, json, params))
        if re.search("/api/workers/.*/jobs/update/job_name/.*/experiments/.*", url):
            # fire a mqtt too
            r = re.search("/api/workers/(.*)/jobs/update/job_name/(.*)/experiments/(.*)", url)
            for setting, v in json["settings"].items():
                publish(f"pioreactor/{r.groups()[0]}/{r.groups()[2]}/{r.groups()[1]}/{setting}/set", v)

        # Return a mock response object
        return Response(url, 200, {}, b'{"mocked": "response"}')

    # Patch the mureq.request method
    with patch("pioreactor.mureq.request", side_effect=mock_request):
        yield bucket


class StreamODReadingsFromExport:
    def __init__(self, filename: str, skip_first_n_rows=0) -> None:
        self.filename = filename
        self.skip_first_n_rows = skip_first_n_rows

    def __enter__(self, *args, **kwargs):
        import csv

        self.file_instance = open(self.filename, "r")
        self.csv_reader = csv.DictReader(self.file_instance, quoting=csv.QUOTE_MINIMAL)
        return self

    def __exit__(self, *args, **kwargs):
        self.file_instance.close()

    def __iter__(self):
        for i, line in enumerate(self.csv_reader):
            if i <= self.skip_first_n_rows:
                continue
            dt = to_datetime(line["timestamp"])
            od = RawODReading(
                angle=line["angle"], channel=line["channel"], timestamp=dt, od=float(line["od_reading"])
            )
            ods = ODReadings(timestamp=dt, ods={"2": od})
            yield ods
