# -*- coding: utf-8 -*-
from typing import Any

import pytest
from pioreactor.background_jobs.base import BackgroundJob
from pioreactor.job_history import JobHistory
from pioreactor.whoami import get_unit_name


def test_failed_post_init_emits_no_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(JobHistory, "_publish", lambda *_: pytest.fail("unexpected run"))

    class Failed(BackgroundJob):
        job_name = "failed_job"

        def __post__init__(self) -> None:
            super().__post__init__()
            raise ValueError("failed to start")

    with pytest.raises(ValueError, match="failed to start"):
        Failed(get_unit_name(), "history-test")


def test_history_metadata_requires_bool() -> None:
    with pytest.raises(ValueError, match="record_history"):
        BackgroundJob._check_published_settings(
            {"test": {"datatype": "string", "settable": True, "record_history": "no"}}
        )


def test_history_publish_failure_does_not_interrupt_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    class Demo(BackgroundJob):
        job_name = "history_failure"
        stopped = False

        def on_disconnected(self) -> None:
            self.stopped = True

    with Demo(get_unit_name(), "history-test") as job:
        publish = job.pub_client.publish

        def fail_history(topic: str, *args: Any, **kwargs: Any) -> Any:
            if topic.endswith("/events/job_run"):
                raise RuntimeError("history unavailable")
            return publish(topic, *args, **kwargs)

        monkeypatch.setattr(job.pub_client, "publish", fail_history)
    assert job.stopped
