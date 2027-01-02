# -*- coding: utf-8 -*-
import math
from collections.abc import Callable
from contextlib import contextmanager
from contextlib import nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from sched import scheduler
from threading import Event
from threading import Thread
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from msgspec.json import encode
from pioreactor import pubsub
from pioreactor.actions.leader import experiment_profile as experiment_profile_module
from pioreactor.actions.leader.experiment_profile import _verify_experiment_profile
from pioreactor.actions.leader.experiment_profile import check_plugins
from pioreactor.actions.leader.experiment_profile import evaluate_options
from pioreactor.actions.leader.experiment_profile import execute_experiment_profile
from pioreactor.actions.leader.experiment_profile import hours_to_seconds
from pioreactor.actions.leader.experiment_profile import pause_job
from pioreactor.actions.leader.experiment_profile import resume_job
from pioreactor.actions.leader.experiment_profile import seconds_to_hours
from pioreactor.actions.leader.experiment_profile import time_to_seconds
from pioreactor.actions.leader.experiment_profile import update_job
from pioreactor.background_jobs.stirring import start_stirring
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.experiment_profiles.profile_struct import _LogOptions
from pioreactor.experiment_profiles.profile_struct import CommonBlock
from pioreactor.experiment_profiles.profile_struct import Job
from pioreactor.experiment_profiles.profile_struct import Log
from pioreactor.experiment_profiles.profile_struct import Metadata
from pioreactor.experiment_profiles.profile_struct import Pause
from pioreactor.experiment_profiles.profile_struct import PioreactorSpecificBlock
from pioreactor.experiment_profiles.profile_struct import Plugin
from pioreactor.experiment_profiles.profile_struct import Profile
from pioreactor.experiment_profiles.profile_struct import Repeat
from pioreactor.experiment_profiles.profile_struct import Resume
from pioreactor.experiment_profiles.profile_struct import Start
from pioreactor.experiment_profiles.profile_struct import Stop
from pioreactor.experiment_profiles.profile_struct import Update
from pioreactor.experiment_profiles.profile_struct import When
from pioreactor.mureq import HTTPException
from pioreactor.mureq import RequestNotSent
from pioreactor.mureq import Response
from pioreactor.pubsub import post_into_unit
from pioreactor.pubsub import publish
from pioreactor.pubsub import subscribe_and_callback
from pioreactor.types import MQTTMessage
from pioreactor.utils.job_manager import JobManager
from tests.conftest import capture_requests
from tests.utils import wait_for
from tests.utils import wait_for_broker


def profile_job_source() -> str:
    with JobManager() as jobs:
        (job_id,) = [key for key, name, *_ in jobs.list_job_history() if name == "experiment_profile"]
    return f"experiment_profile/{job_id}"


@pytest.fixture(autouse=True)
def profile_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Advance profile waits without changing the clock for MQTT or HTTP threads."""
    elapsed = 0.0

    def now() -> float:
        nonlocal elapsed
        # sched.enter uses relative delays. Give successive zero-delay actions
        # distinct deadlines so priority doesn't reorder them on a frozen clock.
        elapsed = math.nextafter(elapsed, math.inf)
        return elapsed

    def advance(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    class ProfileEvent(Event):
        def wait(self, timeout: float | None = None) -> bool:
            if timeout is None:
                return super().wait()
            if not self.is_set():
                advance(timeout)
            return self.is_set()

    monkeypatch.setattr("pioreactor.utils.Event", ProfileEvent)
    monkeypatch.setattr(experiment_profile_module, "scheduler", lambda: scheduler(now, advance))
    monkeypatch.setattr(experiment_profile_module, "perf_counter", now)
    monkeypatch.setattr(experiment_profile_module, "time", SimpleNamespace(sleep=advance))


@pytest.fixture
def fast_start_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(experiment_profile_module, "START_JOB_SUBMIT_RETRY_SLEEP_SECONDS", 0.01)


def test_hours_to_seconds() -> None:
    assert hours_to_seconds(1) == 3600
    assert hours_to_seconds(0.5) == 1800
    assert hours_to_seconds(0) == 0


def test_seconds_to_hours() -> None:
    assert seconds_to_hours(3600.0) == 1
    assert seconds_to_hours(3600) == 1
    assert seconds_to_hours(0) == 0


def test_time_to_seconds_accepts_literals() -> None:
    assert time_to_seconds(0.5) == 1800
    assert time_to_seconds("10s") == 10.0
    assert time_to_seconds("2m") == 120.0
    assert time_to_seconds("1.5h") == 5400.0
    assert time_to_seconds("2d") == 172800.0


def test_time_to_seconds_rejects_bad_literals() -> None:
    with pytest.raises(ValueError):
        time_to_seconds("1 h")

    with pytest.raises(ValueError):
        time_to_seconds("bad")

    with pytest.raises(ValueError):
        time_to_seconds("-5m")


@patch("pioreactor.actions.leader.experiment_profile.create_logger")
@patch("pioreactor.actions.leader.experiment_profile.long_running_managed_lifecycle")
@patch(
    "pioreactor.actions.leader.experiment_profile.load_and_verify_profile",
    side_effect=RuntimeError("invalid profile"),
)
def test_execute_experiment_profile_reuses_lifecycle_mqtt_client_for_logging(
    mock_load_and_verify_profile: MagicMock,
    mock_long_running_managed_lifecycle: MagicMock,
    mock_create_logger: MagicMock,
) -> None:
    experiment = "_testing_experiment"
    mqtt_client = MagicMock(name="mqtt_client")
    managed_job = mock_long_running_managed_lifecycle.return_value.__enter__.return_value
    managed_job.job_key = "experiment_profile/1"
    managed_job.mqtt_client = mqtt_client

    with pytest.raises(RuntimeError, match="invalid profile"):
        execute_experiment_profile("profile.yaml", experiment)

    unit = mock_long_running_managed_lifecycle.call_args.args[0]
    mock_create_logger.assert_called_once_with(
        managed_job.job_key,
        unit=unit,
        experiment=experiment,
        pub_client=mqtt_client,
    )
    mock_load_and_verify_profile.assert_called_once_with("profile.yaml")


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_order(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"

    action1 = Start(hours_elapsed=0 / 60 / 60)
    action2 = Start(hours_elapsed=0.2 / 60 / 60)
    action3 = Stop(hours_elapsed=0.4 / 60 / 60)

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(jobs={"job1": Job(actions=[action1])}),
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"job2": Job(actions=[action2, action3])}, label="label1"),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].path == "/api/experiments/_testing_experiment/unit_labels"
    assert bucket[0].json == {"label": "label1", "unit": "unit1"}
    assert bucket[1].path == "/unit_api/jobs/run/job_name/job1"
    assert bucket[2].path == "/unit_api/jobs/run/job_name/job1"
    assert bucket[3].path == "/unit_api/jobs/run/job_name/job2"
    assert bucket[4].url == "http://unit1.local:4999/unit_api/jobs/stop"
    assert bucket[4].json == {"job_name": "job2", "experiment": "_testing_experiment"}
    assert bucket[0].method == "PUT"
    assert all(request.method == "POST" for request in bucket[1:])
    assert sorted(request.headers["X-Pioreactor-Target"] for request in bucket[1:3]) == ["unit1", "unit2"]
    assert all(request.headers["X-Pioreactor-Target"] == "unit1" for request in bucket[3:])


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_hack_for_led_intensity(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    action1 = Start(hours_elapsed=0 / 60 / 60, options={"A": 50})
    action2 = Update(hours_elapsed=0.1 / 60 / 60, options={"A": 40, "B": 22.5})
    action3 = Stop(hours_elapsed=0.2 / 60 / 60)
    job = "led_intensity"

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={"unit1": PioreactorSpecificBlock(jobs={job: Job(actions=[action1, action2, action3])})},
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/led_intensity"
    assert bucket[0].json == {
        "options": {"A": 50},
        "args": [],
        "env": {
            "JOB_SOURCE": profile_job_source(),
            "EXPERIMENT": "_testing_experiment",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
        "config_overrides": [],
    }

    assert bucket[1].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/led_intensity"
    assert bucket[1].json == {
        "options": {"A": 40, "B": 22.5},
        "args": [],
        "env": {
            "JOB_SOURCE": profile_job_source(),
            "EXPERIMENT": "_testing_experiment",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
        "config_overrides": [],
    }

    assert bucket[2].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/led_intensity"
    assert bucket[2].json == {
        "options": {"A": 0, "B": 0, "C": 0, "D": 0},
        "env": {
            "JOB_SOURCE": profile_job_source(),
            "EXPERIMENT": "_testing_experiment",
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
        "args": [],
        "config_overrides": [],
    }


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_hack_for_led_intensity_translates_actions_nested_in_when(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    action = When(
        hours_elapsed=0.0,
        condition_="1 == 1",
        actions=[
            Update(hours_elapsed=0.0, options={"A": 40}),
            Stop(hours_elapsed=0.1 / 60 / 60),
        ],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={"unit1": PioreactorSpecificBlock(jobs={"led_intensity": Job(actions=[action])})},
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert [request.url for request in bucket] == [
        "http://unit1.local:4999/unit_api/jobs/run/job_name/led_intensity",
        "http://unit1.local:4999/unit_api/jobs/run/job_name/led_intensity",
    ]
    assert bucket[0].json["options"] == {"A": 40}
    assert bucket[1].json["options"] == {"A": 0, "B": 0, "C": 0, "D": 0}


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_start_evaluates_config_overrides(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        inputs={"dc": 100},
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "air_bubbler": Job(
                        actions=[
                            Start(
                                t="0s",
                                config_overrides={"duty_cycle": "${{dc}}"},
                            )
                        ]
                    )
                }
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/air_bubbler"
    assert bucket[0].json["config_overrides"] == [["air_bubbler.config", "duty_cycle", "100"]]


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_start_failure_is_logged(
    mock__load_experiment_profile, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    def fake_post_into(
        address: str, endpoint: str, json: dict[str, object], headers: dict[str, str], body: None
    ) -> Response:
        assert address == "unit1.local"
        assert headers == {"X-Pioreactor-Target": "unit1"}
        assert endpoint == "/unit_api/jobs/run/job_name/add_alt_media"
        return Response(
            address + endpoint,
            202,
            {},
            encode({"result_url_path": "/unit_api/task_results/task-1"}),
        )

    def fake_get_from(
        address: str, endpoint: str, json: dict | None = None, timeout: float = 5.0, **_kwargs: object
    ) -> Response:
        assert address == "unit1.local"
        assert endpoint == "/unit_api/task_results/task-1"
        return Response(
            address + endpoint,
            200,
            {},
            encode(
                {
                    "status": "succeeded",
                    "task_id": "task-1",
                    "result": {
                        "ok": False,
                        "error": "Command exited during startup grace window.",
                    },
                }
            ),
        )

    with (
        patch(
            "pioreactor.pubsub.post_into",
            side_effect=fake_post_into,
        ),
        patch(
            "pioreactor.pubsub.get_from",
            side_effect=fake_get_from,
        ),
    ):
        execute_experiment_profile("profile.yaml", experiment)

    assert "Failed to start `add_alt_media` on `unit1`." in caplog.text
    assert "Command exited during startup grace window." in caplog.text


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_start_preserves_unit_api_error_details(
    mock__load_experiment_profile, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with (
        patch(
            "pioreactor.pubsub.post_into",
            return_value=Response(
                "unit1.local/unit_api/jobs/run/job_name/add_alt_media",
                409,
                {},
                encode(
                    {
                        "status": 409,
                        "error": "Unable to start job.",
                        "cause": "A conflicting job is already running.",
                        "remediation": "Stop the conflicting job and retry.",
                    }
                ),
            ),
        ),
        caplog.at_level("ERROR"),
    ):
        execute_experiment_profile("profile.yaml", experiment)

    assert "HTTP 409: Unable to start job." in caplog.text
    assert "Cause: A conflicting job is already running." in caplog.text
    assert "Remediation: Stop the conflicting job and retry." in caplog.text


@pytest.mark.usefixtures("fast_start_retries")
@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_start_logs_resolved_address_on_http_exception(
    mock__load_experiment_profile, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with (
        patch(
            "pioreactor.mureq.HTTPConnection.connect",
            side_effect=ConnectionRefusedError("Connection refused"),
        ),
        caplog.at_level("ERROR"),
    ):
        execute_experiment_profile("profile.yaml", experiment)

    assert (
        "Unable to submit start command for `add_alt_media` to `unit1` at unit1.local after 3 attempts. Is it online?"
        in caplog.text
    )


@pytest.mark.usefixtures("fast_start_retries")
@pytest.mark.parametrize("lost_reply", [False, True], ids=["connection-refused", "reply-lost-after-queueing"])
@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_profile_start_queues_one_job_after_transport_failure(
    mock__load_experiment_profile: MagicMock, lost_reply: bool, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    queued: list[str] = []

    class Worker(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            queued.append(self.path)
            if lost_reply:
                return  # Close the connection after accepting the start.
            self.send_response(200)
            self.end_headers()
            self.wfile.write(encode({"result": {"ok": True}}))

    connect = HTTPConnection.connect
    attempts = 0

    def connect_to_worker(connection: HTTPConnection) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1 and not lost_reply:
            raise ConnectionRefusedError()
        connect(connection)

    with (
        HTTPServer(("127.0.0.1", 0), Worker) as worker,
        temporary_config_change(config, "ui", "port", str(worker.server_port)),
        patch.object(experiment_profile_module, "resolve_to_address", return_value="127.0.0.1"),
        patch.object(HTTPConnection, "connect", connect_to_worker),
        caplog.at_level("ERROR"),
    ):
        thread = Thread(target=worker.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            execute_experiment_profile("profile.yaml", experiment)
        finally:
            worker.shutdown()
            thread.join()

    assert queued == ["/unit_api/jobs/run/job_name/add_alt_media"]
    if lost_reply:
        assert "The job may have started" in caplog.text
    else:
        assert attempts == 2
        assert not caplog.records


@contextmanager
def capture_profile_stopper():
    # yields a function that stops the running profile, like a user clicking Stop in the UI.
    managed_jobs = []
    real_lifecycle = experiment_profile_module.long_running_managed_lifecycle

    def _capture_lifecycle(*args, **kwargs):
        managed_job = real_lifecycle(*args, **kwargs)
        managed_jobs.append(managed_job)
        return managed_job

    with patch(
        "pioreactor.actions.leader.experiment_profile.long_running_managed_lifecycle",
        side_effect=_capture_lifecycle,
    ):
        yield lambda: managed_jobs[0].exit_event.set()


@contextmanager
def stop_profile_during_first_job_start():
    with capture_profile_stopper() as stop_profile:

        def _post_then_stop(*args, **kwargs):
            response = post_into_unit(*args, **kwargs)
            stop_profile()
            return response

        with patch(
            "pioreactor.actions.leader.experiment_profile.post_into_unit",
            side_effect=_post_then_stop,
        ):
            yield


def _is_profile_cleanup(request) -> bool:
    return request.path == "/unit_api/jobs/stop" and request.json.get("job_source", "").startswith(
        "experiment_profile"
    )


def _job_starts(bucket, job_name: str) -> list:
    return [request for request in bucket if request.path == f"/unit_api/jobs/run/job_name/{job_name}"]


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_stopping_profile_skips_actions_that_are_already_due(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "add_media": Job(
                        actions=[
                            Start(t="0s", options={"ml": 1}),
                            Start(t="0s", options={"ml": 2}),
                            Repeat(
                                t="0s",
                                every="1s",
                                max_time="1s",
                                actions=[Start(t="0s", options={"ml": 3})],
                            ),
                        ]
                    )
                }
            )
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket, stop_profile_during_first_job_start():
        execute_experiment_profile("profile.yaml", experiment)

    assert [request.json["options"] for request in _job_starts(bucket, "add_media")] == [{"ml": 1}]
    # the job that did start is still cleaned up
    assert any(_is_profile_cleanup(request) for request in bucket)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_stopping_profile_skips_remaining_workers_in_common_action(
    mock__load_experiment_profile, active_workers_in_cluster
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        common=CommonBlock(jobs={"stirring": Job(actions=[Start(t="0s")])}),
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile
    assert len(active_workers_in_cluster) > 1

    with capture_requests() as bucket, stop_profile_during_first_job_start():
        execute_experiment_profile("profile.yaml", experiment)

    assert len(_job_starts(bucket, "stirring")) == 1
    stopped_units = {
        request.headers["X-Pioreactor-Target"] for request in bucket if _is_profile_cleanup(request)
    }
    assert stopped_units == set(active_workers_in_cluster)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_profile_skips_unit_moved_to_another_experiment_even_with_experiment_env(
    mock__load_experiment_profile, monkeypatch, mocker
) -> None:
    # profiles launched from the leader's API inherit EXPERIMENT; membership must still come from the leader.
    experiment = "_testing_experiment"
    monkeypatch.setenv("EXPERIMENT", experiment)

    def leader_says_unit1_moved(endpoint, *args, **kwargs):
        assert endpoint == "/api/workers/unit1/experiment"
        response = MagicMock()
        response.json.return_value = {"experiment": "another_experiment"}
        return response

    leader_lookup = mocker.patch("pioreactor.pubsub.get_from_leader", side_effect=leader_says_unit1_moved)

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={"unit1": PioreactorSpecificBlock(jobs={"stirring": Job(actions=[Start(t="0s")])})},
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert _job_starts(bucket, "stirring") == []
    assert leader_lookup.called


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_stopping_profile_does_not_retry_failed_start_submit(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with capture_profile_stopper() as stop_profile:

        def _stop_then_fail(address, endpoint, *args, **kwargs):
            if endpoint.startswith("/unit_api/jobs/run/"):
                submitted.append(endpoint)
                stop_profile()
            raise RequestNotSent("Connection refused")

        submitted: list[str] = []
        with patch("pioreactor.pubsub.post_into", side_effect=_stop_then_fail):
            execute_experiment_profile("profile.yaml", experiment)

    assert submitted == ["/unit_api/jobs/run/job_name/add_alt_media"]


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_start_reports_result_poll_failure_without_retrying_start(
    mock__load_experiment_profile, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"add_alt_media": Job(actions=[Start(hours_elapsed=0.0)])})
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    with (
        patch(
            "pioreactor.pubsub.post_into",
            return_value=Response(
                "unit1.local/unit_api/jobs/run/job_name/add_alt_media",
                202,
                {},
                encode({"result_url_path": "/unit_api/task_results/task-1"}),
            ),
        ) as mock_post_into,
        patch(
            "pioreactor.pubsub.get_from",
            side_effect=HTTPException("timed out"),
        ),
        caplog.at_level("ERROR"),
    ):
        execute_experiment_profile("profile.yaml", experiment)

    assert mock_post_into.call_count == 1
    assert (
        "Submitted start command for `add_alt_media` to unit1 at unit1.local, but couldn't read the task result. The job may still have started."
        in caplog.text
    )


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_log_actions(
    mock__load_experiment_profile, active_workers_in_cluster, profile_settings: dict
) -> None:
    experiment = "_testing_experiment"

    action1 = Log(hours_elapsed=0 / 60 / 60, options=_LogOptions(message=r"test ${{unit()}}"))
    action2 = Log(
        hours_elapsed=2 / 60 / 60,
        options=_LogOptions(message=r"test ${{job_name()}} on ${{unit()}}", level="INFO"),
    )
    action3 = Log(
        hours_elapsed=4 / 60 / 60,
        options=_LogOptions(message=r"test experiment=${{experiment()}}", level="DEBUG"),
    )

    profile_settings["unit1", "job2", "target"] = 10.5

    action4 = Log(
        hours_elapsed=4 / 60 / 60,
        options=_LogOptions(message=r"dynamic data looks like ${{unit1:job2:target}}", level="DEBUG"),
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(jobs={"job1": Job(actions=[action1])}),
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"job2": Job(actions=[action2, action3, action4])}, label="label1"
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    # Log actions POST to the leader API; capture that contract without a webserver
    # or asynchronous MQTT log subscribers.
    with capture_requests() as requests:
        execute_experiment_profile("profile.yaml", experiment)

    log_requests = [r for r in requests if r.path.endswith(f"/experiments/{experiment}/logs")]
    assert [(r.json["level"], r.json["message"]) for r in log_requests] == [
        ("NOTICE", "test unit1"),
        ("NOTICE", "test unit2"),
        ("INFO", "test job2 on unit1"),
        ("DEBUG", f"test experiment={experiment}"),
        ("DEBUG", "dynamic data looks like 10.5"),
    ]


def test_log_action_reads_setting_once_for_request_and_debug_log() -> None:
    logger = MagicMock()
    parent_job = MagicMock(exit_event=Event(), job_key="experiment_profile/1")

    with (
        patch(
            "pioreactor.experiment_profiles.parser.get_from_unit",
            return_value=Response("", 200, {}, b'{"settings":{"target_rpm":10.5}}'),
        ) as get_setting,
        patch("pioreactor.actions.leader.experiment_profile.post_into_leader") as mock_post,
    ):
        experiment_profile_module.log(
            "unit1",
            "_testing_experiment",
            parent_job,
            "stirring",
            False,
            True,
            {},
            logger,
            experiment_profile_module.ActionMetrics(),
            _LogOptions(message="target=${{unit1:stirring:target_rpm}}"),
        )()

    get_setting.assert_called_once()
    mock_post.assert_called_once()
    assert mock_post.call_args.args == ("/api/workers/unit1/experiments/_testing_experiment/logs",)
    assert mock_post.call_args.kwargs["json"]["message"] == "target=10.5"
    logger.debug.assert_called_once_with("1. Logging message `target=10.5`")
    logger.error.assert_not_called()


def test_profile_starts_updates_and_stops_thermostat_on_each_worker(
    tmp_path: Path, active_workers_in_cluster: list[str]
) -> None:
    experiment = "_testing_experiment"
    profile = tmp_path / "thermostat.yaml"
    profile.write_text(
        """version: "1.0"
experiment_profile_name: thermostat
common:
  jobs:
    temperature_automation:
      actions:
        - {type: start, t: 0s, options: {automation_name: thermostat, target_temperature: 25}}
        - {type: update, t: 0.01s, options: {target_temperature: 30}}
        - {type: stop, t: 0.02s}
"""
    )

    with capture_requests() as requests:
        execute_experiment_profile(str(profile), experiment)

    assert len(requests) == 3 * len(active_workers_in_cluster)
    for unit in active_workers_in_cluster:
        update_path = (
            f"/api/workers/{unit}/jobs/update/job_name/temperature_automation/experiments/{experiment}"
        )
        start, update, stop = [
            request
            for request in requests
            if request.path == update_path or (request.headers or {}).get("X-Pioreactor-Target") == unit
        ]
        assert (start.method, start.path) == ("POST", "/unit_api/jobs/run/job_name/temperature_automation")
        assert start.json["options"] == {"automation_name": "thermostat", "target_temperature": 25}
        assert (update.method, update.path, update.json) == (
            "PATCH",
            update_path,
            {"settings": {"target_temperature": 30}},
        )
        assert (stop.method, stop.path, stop.json) == (
            "POST",
            "/unit_api/jobs/stop",
            {"job_name": "temperature_automation", "experiment": experiment},
        )


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"target_rpm": 500},
        {"target_rpm": 500, "duration": 2.5},
    ],
)
def test_update_job_batches_settings_into_one_request(options: dict[str, object]) -> None:
    logger = MagicMock()

    with patch("pioreactor.actions.leader.experiment_profile.patch_into_leader") as mock_patch:
        update_job(
            "unit1",
            "_testing_experiment",
            MagicMock(exit_event=Event()),
            "stirring",
            False,
            True,
            {},
            logger,
            MagicMock(),
            options,
        )()

    if options:
        mock_patch.assert_called_once_with(
            "/api/workers/unit1/jobs/update/job_name/stirring/experiments/_testing_experiment",
            json={"settings": options},
        )
        assert list(mock_patch.call_args.kwargs["json"]["settings"]) == list(options)
    else:
        mock_patch.assert_not_called()


def test_update_job_evaluates_dry_run_settings_once_without_http() -> None:
    logger = MagicMock()
    action_metrics = MagicMock()
    action_metrics.increment.return_value = 1

    with (
        patch(
            "pioreactor.actions.leader.experiment_profile.evaluate_options",
            wraps=evaluate_options,
        ) as mock_evaluate_options,
        patch("pioreactor.actions.leader.experiment_profile.patch_into_leader") as mock_patch,
    ):
        update_job(
            "unit1",
            "_testing_experiment",
            MagicMock(exit_event=Event()),
            "stirring",
            True,
            True,
            {"rpm": 400},
            logger,
            action_metrics,
            {"target_rpm": "${{rpm + 100}}", "duration": 2.5},
        )()

    mock_evaluate_options.assert_called_once()
    assert [call.args[0] for call in logger.info.call_args_list] == [
        "1. Dry-run: Updating target_rpm to 500.0 in stirring on `unit1`.",
        "1. Dry-run: Updating duration to 2.5 in stirring on `unit1`.",
    ]
    mock_patch.assert_not_called()


@pytest.mark.parametrize(
    ("action", "state"),
    [
        (pause_job, "sleeping"),
        (resume_job, "ready"),
    ],
)
def test_pause_and_resume_job_patch_state_directly(
    action: Callable[..., Callable[..., None]], state: str
) -> None:
    logger = MagicMock()

    with patch("pioreactor.actions.leader.experiment_profile.patch_into_leader") as mock_patch:
        action(
            "unit1",
            "_testing_experiment",
            MagicMock(exit_event=Event()),
            "stirring",
            False,
            True,
            {},
            logger,
            MagicMock(),
        )()

    mock_patch.assert_called_once_with(
        "/api/workers/unit1/jobs/update/job_name/stirring/experiments/_testing_experiment",
        json={"settings": {"$state": state}},
    )


def test_update_job_reports_one_error_for_batched_request() -> None:
    logger = MagicMock()
    response = MagicMock(ok=False)

    with (
        patch(
            "pioreactor.actions.leader.experiment_profile.patch_into_leader",
            return_value=response,
        ) as mock_patch,
        patch(
            "pioreactor.actions.leader.experiment_profile.summarize_error_response",
            return_value="HTTP 500: unable to update settings",
        ),
    ):
        update_job(
            "unit1",
            "_testing_experiment",
            MagicMock(exit_event=Event()),
            "stirring",
            False,
            True,
            {},
            logger,
            MagicMock(),
            {"target_rpm": 500, "duration": 2.5},
        )()

    mock_patch.assert_called_once_with(
        "/api/workers/unit1/jobs/update/job_name/stirring/experiments/_testing_experiment",
        json={"settings": {"target_rpm": 500, "duration": 2.5}},
    )
    logger.error.assert_called_once_with("Error in action: HTTP 500: unable to update settings")


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_label_fires_a_relabel_to_leader_endpoint(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(label="label1"),
            "unit2": PioreactorSpecificBlock(label="label2"),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].path == "/api/experiments/_testing_experiment/unit_labels"
    assert bucket[0].json == {"label": "label1", "unit": "unit1"}
    assert bucket[1].json == {"label": "label2", "unit": "unit2"}


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_simple_if2(mock__load_experiment_profile) -> None:
    experiment = "_testing_experiment"
    action_true = Start(hours_elapsed=0, if_="${{1 == 1}}")

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[action_true]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 1
    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/jobbing"


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_with_unit_function(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    action_true = Start(hours_elapsed=0, if_="${{ unit() == unit1 }}")

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[action_true]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 1
    assert bucket[0].path == "/unit_api/jobs/run/job_name/jobbing"

    action_true = Start(hours_elapsed=0, if_="${{ unit() == unit2 }}")

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[action_true]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 0


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_simple_if(mock__load_experiment_profile) -> None:
    experiment = "_testing_experiment"
    action_true = Start(hours_elapsed=0, if_="1 == 1")
    action_false = Start(hours_elapsed=0, if_="False")
    action_true_conditional = Start(hours_elapsed=0.1 / 60 / 60, if_="(1 >= 0) and (0 <= 1)")

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[action_true]),
                    "not_jobbing": Job(actions=[action_false]),
                    "conditional_jobbing": Job(actions=[action_true_conditional]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 2
    assert bucket[0].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/jobbing"
    assert bucket[1].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/conditional_jobbing"


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_pause_and_resume_actions(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"
    pause = Pause(hours_elapsed=0)
    resume = Resume(hours_elapsed=0.1 / 60 / 60)

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[pause, resume]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 2
    assert bucket[0].path == "/api/workers/unit1/jobs/update/job_name/jobbing/experiments/_testing_experiment"
    assert bucket[0].json == {"settings": {"$state": "sleeping"}}
    assert bucket[1].path == "/api/workers/unit1/jobs/update/job_name/jobbing/experiments/_testing_experiment"
    assert bucket[1].json == {"settings": {"$state": "ready"}}


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_dry_run_skips_job_mutations(
    mock__load_experiment_profile: MagicMock,
) -> None:
    experiment = "_testing_experiment"

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                label="preview",
                jobs={
                    "jobbing": Job(
                        actions=[
                            Log(t="0s", options=_LogOptions(message="preview")),
                            Start(hours_elapsed=0),
                            Update(hours_elapsed=0.1 / 60 / 60, options={"target_rpm": 500}),
                            Pause(hours_elapsed=0.2 / 60 / 60),
                            Resume(hours_elapsed=0.3 / 60 / 60),
                            Stop(hours_elapsed=0.4 / 60 / 60),
                        ]
                    ),
                },
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment, dry_run=True)

    assert bucket == []


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_expression(mock__load_experiment_profile, profile_settings: dict) -> None:
    experiment = "_testing_experiment"
    unit = "unit1"
    job_name = "jobbing"
    profile_settings[unit, job_name, "target"] = 10

    action = Start(
        hours_elapsed=0,
        options={"target": "${{unit1:jobbing:target + 1}}", "dont_eval": "1.0 + 1.0"},
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            unit: PioreactorSpecificBlock(
                jobs={
                    job_name: Job(actions=[action]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].json == {
        "options": {"target": 11.0, "dont_eval": "1.0 + 1.0"},
        "env": {
            "EXPERIMENT": "_testing_experiment",
            "JOB_SOURCE": profile_job_source(),
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
        "args": [],
        "config_overrides": [],
    }


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_wrong_syntax_in_if_statement(mock__load_experiment_profile) -> None:
    experiment = "_testing_experiment"
    action = Start(hours_elapsed=0, if_="1 % 1 and ")

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[action]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with pytest.raises(SyntaxError):
        execute_experiment_profile("profile.yaml", experiment)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_repeat_block(mock__load_experiment_profile) -> None:
    repeat_num = 6
    repeat_every_hours = 0.001
    start = Start(hours_elapsed=0)
    repeat = Repeat(
        hours_elapsed=0,
        if_="1 > 0",
        repeat_every_hours=repeat_every_hours,
        max_hours=repeat_every_hours * repeat_num,
        actions=[Update(hours_elapsed=0.0, options={"setting": "1", "elapsed": "${{hours_elapsed}}"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[start, repeat]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", "_testing_experiment")

    updates = [
        b.json["settings"]
        for b in bucket
        if b.path == "/api/workers/unit1/jobs/update/job_name/jobbing/experiments/_testing_experiment"
    ]
    assert [update["setting"] for update in updates] == ["1"] * repeat_num
    assert [update["elapsed"] for update in updates] == pytest.approx(
        [i * repeat_every_hours for i in range(repeat_num)]
    )


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
@pytest.mark.parametrize(
    "every,limit,count",
    [
        ("0.01s", "0.03s", 3),
        ("0.3s", "0.9s", 3),
        ("0.09m", "0.27m", 3),
        ("5.4s", "16.2s", 3),
        ("0.3s", "0.900001s", 4),
    ],
)
def test_repeat_respects_every_and_time_literals(
    mock__load_experiment_profile: MagicMock, every: str, limit: str, count: int
) -> None:
    experiment = "_testing_experiment"

    start = Start(t="0s")
    repeat = Repeat(
        t="0s",
        every=every,
        max_time=limit,
        actions=[Update(t="0s", options={"setting": "1"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[start, repeat]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    updates = [
        b
        for b in bucket
        if b.path == "/api/workers/unit1/jobs/update/job_name/jobbing/experiments/_testing_experiment"
    ]

    assert len(updates) == count


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_common_repeat_tracks_completed_loops_independently_per_worker(
    mock__load_experiment_profile, active_workers_in_cluster
) -> None:
    experiment = "_testing_experiment"
    job_name = "jobbing"
    repeat = Repeat(
        t="0s",
        every="0.01s",
        max_time="0.03s",
        actions=[Update(t="0s", options={"setting": "1"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(jobs={job_name: Job(actions=[repeat])}),
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    for worker in active_workers_in_cluster:
        updates = [
            request
            for request in bucket
            if request.path
            == f"/api/workers/{worker}/jobs/update/job_name/{job_name}/experiments/{experiment}"
        ]
        assert len(updates) == 3


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_repeat_warns_and_skips_actions_beyond_every(mock__load_experiment_profile, caplog) -> None:
    experiment = "_testing_experiment"

    start = Start(t="0s")
    repeat = Repeat(
        t="0s",
        every="0.01s",
        max_time="0.02s",
        actions=[Update(t="0.05s", options={"setting": "1"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[start, repeat]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with caplog.at_level("WARNING"):
        with capture_requests() as bucket:
            execute_experiment_profile("profile.yaml", experiment)

    updates = [
        b
        for b in bucket
        if b.path == "/api/workers/unit1/jobs/update/job_name/jobbing/experiments/_testing_experiment"
    ]

    assert updates == []
    assert any("can't ever run" in record.message for record in caplog.records)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_repeat_logs_useful_error_for_missing_nested_key_in_while(
    mock__load_experiment_profile, caplog, profile_settings: dict
) -> None:
    experiment = "_testing_experiment"

    profile_settings["unit1", "jobbing", "rpm_snapshot"] = {"measured_rpm": 500}

    repeat = Repeat(
        t="0s",
        every="0.01s",
        max_time="0.02s",
        while_="${{unit1:jobbing:rpm_snapshot.rpm > 100}}",
        actions=[Update(t="0s", options={"setting": "1"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[repeat]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with caplog.at_level("ERROR"):
        execute_experiment_profile("profile.yaml", experiment)

    assert any("missing nested key `rpm`" in record.message for record in caplog.records)
    assert any("rpm_snapshot.rpm" in record.message for record in caplog.records)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_expression_in_common(
    mock__load_experiment_profile, active_workers_in_cluster, profile_settings: dict
) -> None:
    job_name = "jobbing"

    for worker in active_workers_in_cluster:
        profile_settings[worker, job_name, "target"] = 10

    action = Start(
        hours_elapsed=0,
        options={"target": "${{::jobbing:target + 1}}"},
        if_="::jobbing:target > 0",
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(
            jobs={
                job_name: Job(actions=[action]),
            }
        ),
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", "_testing_experiment")

    assert len(bucket) == len(active_workers_in_cluster)
    for item in bucket:
        assert item.json == {
            "args": [],
            "env": {
                "EXPERIMENT": "_testing_experiment",
                "JOB_SOURCE": profile_job_source(),
                "HOSTNAME": item.url.split("//", 1)[1].split(".local", 1)[0],
                "TESTING": "1",
            },
            "options": {
                "target": 11.0,
            },
            "config_overrides": [],
        }


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_expression_in_common_also_works_with_unit_function(
    mock__load_experiment_profile, active_workers_in_cluster, profile_settings: dict
) -> None:
    job_name = "jobbing"

    for worker in active_workers_in_cluster:
        profile_settings[worker, job_name, "target"] = 10

    action = Start(
        hours_elapsed=0,
        options={"target": "${{unit():jobbing:target + 1}}"},
        if_="unit():jobbing:target > 0",
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(
            jobs={
                job_name: Job(actions=[action]),
            }
        ),
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", "_testing_experiment")

    assert len(bucket) == len(active_workers_in_cluster)
    for item in bucket:
        assert item.json == {
            "args": [],
            "env": {
                "EXPERIMENT": "_testing_experiment",
                "JOB_SOURCE": profile_job_source(),
                "HOSTNAME": item.url.split("//", 1)[1].split(".local", 1)[0],
                "TESTING": "1",
            },
            "options": {
                "target": 11.0,
            },
            "config_overrides": [],
        }


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_when_action_simple(
    mock__load_experiment_profile,
    profile_settings: dict,
) -> None:
    profile_settings["unit1", "od_reading", "od1"] = {"od": 2.5}
    experiment = "_testing_experiment"
    action = When(
        hours_elapsed=0.1 / 60 / 60,
        condition_="${{unit1:od_reading:od1.od > 2.0}}",
        actions=[
            Log(hours_elapsed=0, options=_LogOptions(message="OD exceeded threshold")),
            Start(hours_elapsed=0, options={"target_rpm": 500}),
            Update(hours_elapsed=0.2 / 60 / 60, options={"target_rpm": 600}),
        ],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_when_action_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"stirring": Job(actions=[action])},
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 3
    assert bucket[0].path == f"/api/workers/unit1/experiments/{experiment}/logs"
    assert bucket[0].json["source_"] == "app"
    assert "_souce" not in bucket[0].json
    assert bucket[1].path == "/unit_api/jobs/run/job_name/stirring"
    assert bucket[2].path == f"/api/workers/unit1/jobs/update/job_name/stirring/experiments/{experiment}"


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_log_action_preserves_api_error_details(
    mock__load_experiment_profile, caplog: pytest.LogCaptureFixture
) -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"stirring": Job(actions=[Log(hours_elapsed=0, options=_LogOptions(message="hello"))])},
            )
        },
        metadata=Metadata(author="test_author"),
    )
    mock__load_experiment_profile.return_value = profile

    def fake_post_into_leader(endpoint: str, json: dict[str, object]) -> Response:
        assert endpoint == f"/api/workers/unit1/experiments/{experiment}/logs"
        return Response(
            endpoint,
            400,
            {},
            encode(
                {
                    "status": 400,
                    "error": "Invalid request body.",
                    "cause": "Object contains unknown field `unexpected`",
                    "remediation": "Send a JSON object with the required fields.",
                }
            ),
        )

    with (
        patch(
            "pioreactor.actions.leader.experiment_profile.post_into_leader",
            side_effect=fake_post_into_leader,
        ),
        caplog.at_level("ERROR"),
    ):
        execute_experiment_profile("profile.yaml", experiment)

    assert "Invalid request body." in caplog.text
    assert "Object contains unknown field `unexpected`" in caplog.text
    assert "Send a JSON object with the required fields." in caplog.text


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_when_action_with_if(
    mock__load_experiment_profile,
    profile_settings: dict,
) -> None:
    profile_settings["unit1", "od_reading", "od1"] = {"od": 2.5}
    experiment = "_testing_experiment"
    action = When(
        hours_elapsed=0.1 / 60 / 60,
        if_="1 == 1",
        condition_="${{unit1:od_reading:od1.od > 2.0}}",
        actions=[
            Start(hours_elapsed=0, options={"target_rpm": 500}),
            Update(hours_elapsed=0.2 / 60 / 60, options={"target_rpm": 600}),
        ],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_when_action_with_if_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"stirring": Job(actions=[action])},
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 2
    assert bucket[0].path == "/unit_api/jobs/run/job_name/stirring"
    assert (
        bucket[1].path == "/api/workers/unit1/jobs/update/job_name/stirring/experiments/_testing_experiment"
    )


@pytest.mark.parametrize("guard", ["wait_until", "if_"])
def test_when_waits_for_a_running_job_even_with_retained_state(
    local_profile_worker: None, guard: str
) -> None:
    experiment = "_testing_experiment"
    unit = "unit1"
    publish(f"pioreactor/{unit}/{experiment}/stirring/$state", "ready", retain=True, qos=2)
    condition = "${{::stirring:$state == ready}}"
    action = When(
        t="0s",
        if_=condition if guard == "if_" else True,
        wait_until=condition if guard == "wait_until" else "true",
        actions=[Log(t="0s", options=_LogOptions(message="stirring is ready"))],
    )
    now = 0.0
    schedule = scheduler(lambda: now, lambda _delay: None)
    check = experiment_profile_module.wrapped_execute_action(
        unit,
        experiment,
        {},
        "stirring",
        MagicMock(),
        schedule,
        experiment_profile_module.ActionMetrics(),
        MagicMock(exit_event=Event()),
        action,
    )

    with patch("pioreactor.actions.leader.experiment_profile.post_into_leader") as log_request:
        check()
        log_request.assert_not_called()
        (retry,) = schedule.queue
        assert retry.time > now
        with start_stirring(target_rpm=500, unit=unit, experiment=experiment):
            now = retry.time
            assert schedule.run(blocking=False) is None
        log_request.assert_called_once()
        assert log_request.call_args.kwargs["json"]["message"] == "stirring is ready"


def test_when_asks_leader_for_each_units_assignment_once_per_check(profile_settings: dict) -> None:
    profile_settings["unit1", "stirring", "target_rpm"] = 500
    profile_settings["unit1", "stirring", "measured_rpm"] = 500
    profile_settings["unit2", "stirring", "target_rpm"] = 500
    schedule = scheduler(lambda: 0.0, lambda _delay: None)
    check = experiment_profile_module.wrapped_execute_action(
        "unit1",
        "_testing_experiment",
        {},
        "stirring",
        MagicMock(),
        schedule,
        experiment_profile_module.ActionMetrics(),
        MagicMock(exit_event=Event()),
        When(
            t="0s",
            wait_until="${{::stirring:target_rpm + ::stirring:measured_rpm + unit2:stirring:target_rpm > 2000}}",
            actions=[],
        ),
    )

    with patch("pioreactor.pubsub.get_from_leader", wraps=pubsub.get_from_leader) as leader_request:
        check()
        expected = ["/api/workers/unit1/experiment", "/api/workers/unit2/experiment"]
        assert [call.args[0] for call in leader_request.call_args_list] == expected

        # The next check must see reassignments, so it asks again.
        (retry,) = schedule.queue
        retry.action()
        assert [call.args[0] for call in leader_request.call_args_list] == expected * 2


def run_profile_and_collect_rpms(experiment: str) -> list[float]:
    actions: list[float] = []

    def collect_actions(msg: MQTTMessage) -> None:
        if msg.payload:
            actions.append(float(msg.payload))

    def update_and_wait(endpoint: str, *, json: dict) -> Response:
        # A simulated retry can run before the worker has received the previous update.
        response = pubsub.patch_into_leader(endpoint, json=json)
        if not wait_for(lambda: actions[-1] == json["settings"]["target_rpm"], timeout=3):
            pytest.fail(f"Worker did not publish the update {json}. Received {actions}")
        return response

    with (
        subscribe_and_callback(
            collect_actions, f"pioreactor/unit1/{experiment}/stirring/target_rpm", allow_retained=False
        ),
        capture_requests(),
        patch.object(experiment_profile_module, "patch_into_leader", update_and_wait),
        start_stirring(target_rpm=500, unit="unit1", experiment=experiment, use_rpm=True) as worker,
    ):
        wait_for_broker(worker.sub_client)
        assert wait_for(lambda: actions == [500])
        execute_experiment_profile("profile.yaml", experiment)

    return actions


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
@pytest.mark.timeout(10)
def test_execute_experiment_profile_when_action_condition_eventually_met(
    mock__load_experiment_profile,
    local_profile_worker: None,
) -> None:
    experiment = "_testing_experiment"

    when = When(
        hours_elapsed=0.00,
        condition_="${{unit1:stirring:target_rpm > 800}}",
        actions=[
            Update(hours_elapsed=0, options={"target_rpm": 200}),
        ],
    )
    update = Update(hours_elapsed=0.002, options={"target_rpm": 1000})

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_when_action_condition_not_met_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"stirring": Job(actions=[when, update])},
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    assert run_profile_and_collect_rpms(experiment) == [500, 1000, 200]


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
@pytest.mark.timeout(10)
def test_execute_experiment_profile_when_action_nested(
    mock__load_experiment_profile,
    local_profile_worker: None,
) -> None:
    experiment = "_testing_experiment"

    when_inner = When(
        hours_elapsed=0.0001,
        condition_="${{unit1:stirring:target_rpm <= 200}}",
        actions=[
            Update(hours_elapsed=0, options={"target_rpm": 400}),
        ],
    )

    when_outer = When(
        hours_elapsed=0.0,
        condition_="${{unit1:stirring:target_rpm > 800}}",
        actions=[Update(hours_elapsed=0, options={"target_rpm": 200}), when_inner],
    )
    update = Update(hours_elapsed=0.001, options={"target_rpm": 1000})

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_when_action_condition_not_met_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={"stirring": Job(actions=[when_outer, update])},
            )
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    assert run_profile_and_collect_rpms(experiment) == [500, 1000, 200, 400]


def test_verify_rejects_quoted_string_literals_in_if() -> None:
    action = Start(hours_elapsed=0.0, if_='${{ pio02:monitor:$state == "ready" }}')
    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(jobs={"job1": Job(actions=[action])}),
        pioreactors={},
        metadata=Metadata(author="test_author"),
    )

    with pytest.raises(SyntaxError, match=r'Quoted string literals are not supported.*"ready"'):
        _verify_experiment_profile(profile)


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_api_requests_are_made(
    mock__load_experiment_profile,
) -> None:
    experiment = "_testing_experiment"

    action1 = Start(hours_elapsed=0 / 60 / 60)
    action2 = Start(hours_elapsed=0.2 / 60 / 60)
    action3 = Stop(hours_elapsed=0.4 / 60 / 60)

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        common=CommonBlock(jobs={"job1": Job(actions=[action1])}),
        pioreactors={
            "unit1": PioreactorSpecificBlock(jobs={"job2": Job(actions=[action2, action3])}, label="label1"),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert len(bucket) == 5
    assert bucket[0].path == f"/api/experiments/{experiment}/unit_labels"
    assert bucket[1].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/job1"
    assert bucket[2].url == "http://unit2.local:4999/unit_api/jobs/run/job_name/job1"
    assert bucket[3].url == "http://unit1.local:4999/unit_api/jobs/run/job_name/job2"
    assert bucket[4].url == "http://unit1.local:4999/unit_api/jobs/stop"
    assert bucket[4].json == {"job_name": "job2", "experiment": experiment}


@pytest.mark.parametrize(
    ("plugins", "satisfied"),
    [
        # my-example-plugin 0.2.0 is locally present in CI
        ([Plugin(name="my-example-plugin", version=">=0.1.0")], True),
        ([Plugin(name="my-example-plugin", version="<=0.1.0")], False),
        ([Plugin(name="doesnt-exist", version="<=0.1.0")], False),
        (
            [
                Plugin(name="my-example-plugin", version="<=0.15.1"),
                Plugin(name="my-example-plugin", version=">=0.0.1"),
                Plugin(name="my-example-plugin", version="<=1.0.1"),
            ],
            True,
        ),
    ],
    ids=["satisfied", "wrong-version", "missing", "several-constraints"],
)
@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_plugin_version_checks(
    mock__load_experiment_profile: MagicMock, plugins: list[Plugin], satisfied: bool
) -> None:
    mock__load_experiment_profile.return_value = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=plugins,
        common=CommonBlock(jobs={}),
        pioreactors={},
        metadata=Metadata(author="test_author"),
    )
    with nullcontext() if satisfied else pytest.raises(ImportError):
        execute_experiment_profile("profile.yaml", "_testing_experiment")


@pytest.mark.parametrize(
    ("constraint", "installed_version"),
    [
        ("0.2.0", "0.2.0"),
        ("==0.2.0", "0.2.0"),
        (">=0.1.0", "0.2.0"),
        ("<=0.2.0", "0.2.0"),
    ],
)
@patch(
    "pioreactor.actions.leader.experiment_profile.get_installed_plugins_and_versions",
    return_value={"example": "0.2.0"},
)
def test_check_plugins_accepts_supported_version_constraints(
    mock_get_installed_plugins_and_versions,
    constraint: str,
    installed_version: str,
) -> None:
    mock_get_installed_plugins_and_versions.return_value = {"example": installed_version}

    check_plugins([Plugin(name="example", version=constraint)])


@patch(
    "pioreactor.actions.leader.experiment_profile.get_installed_plugins_and_versions",
    return_value={"example": "0.2.0"},
)
def test_check_plugins_rejects_unmatched_version_constraint(
    mock_get_installed_plugins_and_versions,
) -> None:
    with pytest.raises(ImportError):
        check_plugins([Plugin(name="example", version="==0.1.0")])


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_repeat_actions_can_fail_syntax(mock__load_experiment_profile) -> None:
    repeat_num = 6
    repeat_every_hours = 0.001
    start = Start(hours_elapsed=0)
    repeat = Repeat(
        hours_elapsed=0,
        repeat_every_hours=repeat_every_hours,
        max_hours=repeat_every_hours * repeat_num,
        actions=[Update(hours_elapsed=0.0, if_=r"${wrong syntax}", options={"setting": "1"})],
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            "unit1": PioreactorSpecificBlock(
                jobs={
                    "jobbing": Job(actions=[start, repeat]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with pytest.raises(SyntaxError):
        # This should raise a SyntaxError because of the invalid if_ syntax
        execute_experiment_profile("profile.yaml", "_testing_experiment")


@patch("pioreactor.actions.leader.experiment_profile._load_experiment_profile")
def test_execute_experiment_profile_with_config_overrides(
    mock__load_experiment_profile, profile_settings: dict
) -> None:
    experiment = "_testing_experiment"
    unit = "unit1"
    job_name = "jobbing"
    profile_settings[unit, job_name, "target"] = 10

    action = Start(
        hours_elapsed=0,
        options={"target": "${{unit1:jobbing:target + 1}}", "dont_eval": "1.0 + 1.0"},
        config_overrides={"option1": "value1", "option2": "value2", "option3": 100},
    )

    profile = Profile(
        version="1.0",
        experiment_profile_name="test_profile",
        plugins=[],
        pioreactors={
            unit: PioreactorSpecificBlock(
                jobs={
                    job_name: Job(actions=[action]),
                }
            ),
        },
        metadata=Metadata(author="test_author"),
    )

    mock__load_experiment_profile.return_value = profile

    with capture_requests() as bucket:
        execute_experiment_profile("profile.yaml", experiment)

    assert bucket[0].json == {
        "options": {"target": 11.0, "dont_eval": "1.0 + 1.0"},
        "env": {
            "EXPERIMENT": "_testing_experiment",
            "JOB_SOURCE": profile_job_source(),
            "HOSTNAME": "unit1",
            "TESTING": "1",
        },
        "args": [],
        "config_overrides": [
            ["jobbing.config", "option1", "value1"],
            ["jobbing.config", "option2", "value2"],
            ["jobbing.config", "option3", "100"],
        ],
    }


def test_push_labels_to_ui_logs_failures_and_continues_to_remaining_labels() -> None:
    from pioreactor.actions.leader.experiment_profile import push_labels_to_ui

    error_response = Response(
        "leader.local/api/experiments/exp/unit_labels",
        500,
        {},
        encode({"status": 500, "error": "Database is locked."}),
    )
    ok_response = Response("leader.local/api/experiments/exp/unit_labels", 200, {}, b"{}")
    logger = MagicMock()

    with patch(
        "pioreactor.actions.leader.experiment_profile.put_into_leader",
        side_effect=[HTTPException("connection refused"), error_response, ok_response],
    ) as mock_put:
        push_labels_to_ui("exp", {"unit1": "a", "unit2": "b", "unit3": "c"}, logger)

    assert [call.kwargs["json"]["unit"] for call in mock_put.call_args_list] == ["unit1", "unit2", "unit3"]
    assert logger.warning.call_count == 2
    first_warning, second_warning = (call.args[0] for call in logger.warning.call_args_list)
    assert "unit1" in first_warning and "connection refused" in first_warning
    assert "unit2" in second_warning and "Database is locked." in second_warning


def test_common_action_paces_only_between_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | float] = []
    monkeypatch.setattr(experiment_profile_module.time, "sleep", calls.append)
    experiment_profile_module.chain_functions(lambda: calls.append("a"), lambda: calls.append("b"))()
    assert calls == ["a", 0.01, "b"]


def test_common_targets_are_per_schedule_and_assignments_are_live() -> None:
    experiment = "_testing_experiment"
    profile = Profile(
        version="1.0",
        experiment_profile_name="common",
        common=CommonBlock(
            jobs={
                "stirring": Job(actions=[Pause(t="0s")]),
                "od_reading": Job(actions=[Pause(t="1s")]),
            }
        ),
    )
    with (
        patch.object(experiment_profile_module, "load_and_verify_profile", return_value=profile),
        patch.object(
            experiment_profile_module, "get_active_workers_in_experiment", side_effect=[(), ("unit1",)]
        ) as discover,
        patch.object(
            experiment_profile_module,
            "get_assignment_from_leader",
            side_effect=[{"experiment": experiment}, {"experiment": "moved"}],
        ) as assignment,
        capture_requests() as requests,
    ):
        execute_experiment_profile("profile.yaml", experiment)
        assert discover.call_count == 1
        assignment.assert_not_called()
        execute_experiment_profile("profile.yaml", experiment)
    assert discover.call_count == 2
    assert assignment.call_count == 2
    assert len(requests) == 1
    assert "stirring" in requests[0].path


def test_profile_waits_until_deadline_and_refreshes_workers_on_stop() -> None:
    profile = Profile(
        version="1.0",
        experiment_profile_name="sparse",
        common=CommonBlock(jobs={"stirring": Job(actions=[Pause(t="60s")])}),
    )
    event = Event()
    waits: list[float] = []

    def cancel(timeout: float) -> bool:
        waits.append(timeout)
        event.set()
        return True

    with (
        patch.object(experiment_profile_module, "load_and_verify_profile", return_value=profile),
        patch.object(
            experiment_profile_module, "get_active_workers_in_experiment", side_effect=[("old",), ("new",)]
        ),
        patch.object(experiment_profile_module, "ClusterJobManager") as manager,
        patch.object(experiment_profile_module, "get_assignment_from_leader") as assignment,
        patch("pioreactor.utils.Event", return_value=event),
        patch.object(event, "wait", side_effect=cancel),
    ):
        execute_experiment_profile("profile.yaml", "_testing_experiment")
    assert waits == [60.0]
    assignment.assert_not_called()
    cleanup = manager.return_value.__enter__.return_value.kill_jobs
    cleanup.assert_called_once()
    assert cleanup.call_args.args[0] == ("new",)
