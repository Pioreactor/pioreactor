# -*- coding: utf-8 -*-
"""Job history is emitted by the job that owns the effective values."""
from datetime import datetime
from logging import getLogger
from threading import RLock
from typing import Any
from uuid import uuid4

from msgspec import Raw
from msgspec.json import decode
from msgspec.json import encode
from pioreactor import types as pt
from pioreactor.pubsub import Client
from pioreactor.pubsub import QOS
from pioreactor.structs import JobRun
from pioreactor.structs import JobSettingChange
from pioreactor.utils.timing import current_utc_datetime


def tracks_setting(name: str, props: pt.PublishableSetting) -> bool:
    return name != "state" and props.get("record_history", props["settable"])


def encode_setting_snapshot(value: Any) -> bytes:
    # Use the same JSON representation as MQTT before sorting. msgspec accepts
    # integer keys on publication but only sorts objects with string keys.
    data = encode(value)
    if data.startswith((b"{", b"[")):
        return encode(decode(data), order="deterministic")
    return data


class JobHistory:
    def __init__(
        self,
        client: Client,
        unit: str,
        experiment: str,
        job_name: str,
        job_source: str,
        automation_name: str | None = None,
    ) -> None:
        self.client = client
        self.topic = f"pioreactor/{unit}/{experiment}/events"
        self.run = JobRun(str(uuid4()), job_name, automation_name, job_source, current_utc_datetime(), None)
        self.sequence = 0
        self.lock = RLock()
        self.values: dict[str, bytes] = {}
        self._publish("job_run", self.run)

    def _publish(self, event: str, message: JobRun | JobSettingChange) -> None:
        # History is best-effort telemetry. In particular, a failing publisher
        # must never prevent a job from running its shutdown hooks.
        try:
            self.client.publish(f"{self.topic}/{event}", encode(message), qos=QOS.EXACTLY_ONCE, retain=False)
        except (OSError, RuntimeError, ValueError, TypeError):
            getLogger(__name__).warning("Could not publish %s for %s", event, self.run.job_name)

    def finish(self) -> None:
        with self.lock:
            if self.run.ended_at is None:
                self.run.ended_at = current_utc_datetime()
                self._publish("job_run", self.run)

    def record(
        self,
        name: str,
        props: pt.PublishableSetting,
        value: Any,
        *,
        removed: bool = False,
        timestamp: datetime | None = None,
    ) -> None:
        """Called under lock. Snapshot mutable values, including a genuine JSON null."""
        if self.run.ended_at is not None or not tracks_setting(name, props):
            return

        previous = self.values.get(name)
        payload = None
        if removed:
            if previous is None:
                return
            del self.values[name]
        else:
            # A float setting can be initialized with an integer and later
            # received as a float through the MQTT setter.
            if props["datatype"] == "float" and type(value) is int:
                value = float(value)
            data = encode_setting_snapshot(value)
            if previous == data:
                return
            self.values[name] = data
            payload = Raw(data)

        self.sequence += 1
        change = JobSettingChange(
            job_run_id=self.run.job_run_id,
            job_name=self.run.job_name,
            automation_name=self.run.automation_name,
            sequence=self.sequence,
            timestamp=timestamp or current_utc_datetime(),
            setting=name,
            datatype=props["datatype"],
            settable=props["settable"],
            unit=props.get("unit"),
            change_type="removed" if removed else "initial" if previous is None else "updated",
            value=payload,
        )
        self._publish("job_setting_changed", change)
