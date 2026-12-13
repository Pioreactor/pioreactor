# -*- coding: utf-8 -*-
from datetime import datetime
from datetime import timedelta
from threading import current_thread
from threading import Event
from threading import Lock
from threading import RLock
from threading import Thread
from typing import Any
from typing import Callable

from msgspec.json import decode
from msgspec.json import encode
from paho.mqtt.client import error_string
from paho.mqtt.client import MQTT_ERR_SUCCESS
from pioreactor import exc
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.automations import events
from pioreactor.background_jobs.base import BackgroundJob
from pioreactor.pubsub import QOS
from pioreactor.utils import is_pio_job_running
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import RepeatedTimer

DISALLOWED_AUTOMATION_NAMES = {
    "config",
}

STALE_READING_LIMIT = timedelta(minutes=5)
FIRST_READING_TIMEOUT_SECONDS = 10.0


class AutomationJob(BackgroundJob):
    automation_name = "automation_job"
    latest_event: structs.AutomationEvent | None = None
    _latest_settings_ended_at = None

    previous_normalized_od: None | float = None
    previous_growth_rate: None | float = None
    previous_od: None | dict[pt.PdChannel, float] = None
    previous_od_fused: None | float = None
    # latest_normalized_od: float  // defined as properties
    # latest_growth_rate: float  // defined as properties
    # latest_od: dict[pt.PdChannel, float]  // defined as properties
    _latest_growth_rate: None | float = None
    _latest_normalized_od: None | float = None
    _latest_od: None | dict[pt.PdChannel, float] = None
    _latest_od_fused: None | float = None

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment) -> None:
        self._automation_runner_lock = RLock()
        self._automation_runner: Thread | None = None
        self._automation_stopping = Event()
        self._automation_execution_done = Event()
        self._automation_execution_done.set()
        self._automation_execution_thread: Thread | None = None
        super().__init__(unit, experiment)
        if self.automation_name in DISALLOWED_AUTOMATION_NAMES:
            raise NameError(f"{self.automation_name} is not allowed.")

        self.logger.info(f"Starting {self.automation_name}.")

        self.add_to_published_settings(
            "automation_name",
            {
                "datatype": "string",
                "settable": False,
            },
        )
        self.add_to_published_settings("latest_event", {"datatype": "AutomationEvent", "settable": False})
        self._publish_setting("automation_name")

        self._latest_settings_started_at = current_utc_datetime()
        self._latest_run_at: datetime | None = None
        self.latest_normalized_od_at = current_utc_datetime()
        self.latest_growth_rate_at = current_utc_datetime()
        self.latest_od_at = current_utc_datetime()
        self.latest_od_fused_at = current_utc_datetime()
        self._latest_growth_rate_event = Event()
        self._latest_normalized_od_event = Event()
        self._latest_od_event = Event()
        self._latest_od_fused_event = Event()
        self._automation_execution_lock = Lock()
        self._automation_trigger_pending = False
        self._automation_strategy_start_callback: Callable[[], None] | None = None
        self._automation_timer: RepeatedTimer | None = None

    def __post__init__(self) -> None:
        super().__post__init__()
        if self._automation_strategy_start_callback is not None:
            self._automation_strategy_start_callback()

    def execute(self) -> structs.AutomationEvent | None:
        """
        Overwrite in subclass
        """
        return events.NoEvent()

    def run_once(
        self,
        timeout: float = 60.0,
        *,
        wait_for_ready: bool = True,
        allowed_states: tuple[object, ...] | None = None,
    ) -> structs.AutomationEvent | None:
        """
        Execute the automation body once, with shared state gating and event handling.
        """
        if self._shutdown_started or self.state == self.DISCONNECTED:
            return None

        if not self._automation_execution_lock.acquire(blocking=False):
            return None

        try:
            self._automation_execution_thread = current_thread()
            self._automation_execution_done.clear()
            # Shutdown may have started between the first check and lock acquisition.
            if self._shutdown_started:
                return None
            if wait_for_ready:
                if not self.block_until_ready(timeout=timeout):
                    return None
            elif self.state not in (allowed_states or (self.READY,)):
                return None

            try:
                event = self.execute()
                if event and not self._is_cleaned_up:
                    self.logger.info(event.display())
            except exc.JobRequiredError as e:
                self.logger.debug(e, exc_info=True)
                self.logger.warning(e)
                event = events.ErrorOccurred(str(e))
            except Exception as e:
                self.logger.debug(e, exc_info=True)
                self.logger.error(e)
                event = events.ErrorOccurred(str(e))

            if not self._is_cleaned_up:
                self.record_event(event)
                self._latest_run_at = current_utc_datetime()
            return event
        finally:
            self._automation_execution_thread = None
            self._automation_execution_done.set()
            self._automation_execution_lock.release()

    def record_event(self, event: structs.AutomationEvent | None) -> None:
        self.latest_event = event
        if event is not None:
            msg = self.publish(
                f"pioreactor/{self.unit}/{self.experiment}/events/{self.job_name}",
                encode(event),
                qos=QOS.EXACTLY_ONCE,
                retain=False,
            )
            if msg.rc != MQTT_ERR_SUCCESS:
                raise RuntimeError(f"Automation event publish failed: {error_string(msg.rc)}")

    def run_every(
        self,
        duration_minutes: float | str,
        *,
        skip_first_run: bool | str | int = False,
        run_after_seconds: float | None = None,
    ) -> None:
        duration_minutes = float(duration_minutes)
        if duration_minutes <= 0:
            raise ValueError("Automation duration must be greater than 0 minutes.")
        self.duration = duration_minutes

        def start_periodic_timer() -> None:
            skip_first_run_bool = self._coerce_bool(skip_first_run)
            self._set_periodic_timer(
                duration_minutes,
                skip_first_run=skip_first_run_bool,
                run_after_seconds=0.0 if skip_first_run_bool else run_after_seconds,
            )

        self._automation_strategy_start_callback = start_periodic_timer

    def set_duration(self, duration: float | str) -> None:
        duration = float(duration)
        if duration <= 0:
            raise ValueError("Automation duration must be greater than 0 minutes.")
        self.duration = duration
        self._set_periodic_timer(
            self.duration,
            skip_first_run=False,
            run_after_seconds=self._seconds_until_next_periodic_run(self.duration),
        )

    def trigger_run_once_from_event(self, *, timeout: float = 5.0) -> None:
        """
        Start a non-overlapping automation execution from an MQTT callback.
        """

        def runner() -> None:
            try:
                while not self._automation_stopping.is_set():
                    self.run_once(timeout=timeout, wait_for_ready=False)
                    with self._automation_runner_lock:
                        if not self._automation_trigger_pending:
                            self._automation_runner = None
                            return
                        self._automation_trigger_pending = False
            finally:
                with self._automation_runner_lock:
                    if self._automation_runner is current_thread():
                        self._automation_runner = None

        with self._automation_runner_lock:
            if self._shutdown_started or self._automation_stopping.is_set() or self.state != self.READY:
                return
            if self._automation_runner is not None or self._automation_execution_lock.locked():
                self._automation_trigger_pending = True
                return
            self._automation_runner = Thread(target=runner, daemon=True)
            self._automation_runner.start()

    def on_disconnected(self) -> None:
        self._automation_stopping.set()
        self.cancel_automation_timer(timeout=None)
        with self._automation_runner_lock:
            runner = self._automation_runner
        # Never hold the runner mutex while joining: the runner needs it to exit.
        if runner is not None and runner is not current_thread() and runner.ident is not None:
            runner.join()
        # Also drain an execution from a rescheduled timer or an external caller.
        if self._automation_execution_thread is not current_thread():
            self._automation_execution_done.wait()

    def on_sleeping(self) -> None:
        if self._automation_timer is not None:
            self._automation_timer.pause()

    def on_sleeping_to_ready(self) -> None:
        if self._automation_timer is not None:
            self._automation_timer.unpause()

    def cancel_automation_timer(self, timeout: float | None = 10) -> None:
        if self._automation_timer is None:
            return

        self._automation_timer.cancel(timeout=timeout)
        if self._automation_timer.is_alive():
            self.logger.debug("automation timer still alive!")
        self._automation_timer = None

    @staticmethod
    def _coerce_bool(value: bool | str | int) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _set_periodic_timer(
        self,
        duration_minutes: float,
        *,
        skip_first_run: bool,
        run_after_seconds: float | None,
    ) -> None:
        self.cancel_automation_timer()
        timer = RepeatedTimer(
            duration_minutes * 60,
            self.run_once,
            job_name=self.job_name,
            run_immediately=not skip_first_run,
            run_after=run_after_seconds,
            logger=self.logger,
        ).start()
        self._automation_timer = timer
        self.run_thread = timer

    def _seconds_until_next_periodic_run(self, duration_minutes: float) -> float:
        if self._latest_run_at is None:
            return 0.0

        return max(
            0.0,
            (duration_minutes * 60) - (current_utc_datetime() - self._latest_run_at).total_seconds(),
        )

    def _start_general_passive_listeners(self) -> None:
        super()._start_general_passive_listeners()

        self.subscribe_and_callback(
            self._set_normalized_od,
            f"pioreactor/{self.unit}/{self.experiment}/growth_rate_calculating/od_filtered",
        )
        self.subscribe_and_callback(
            self._set_growth_rate,
            f"pioreactor/{self.unit}/{self.experiment}/growth_rate_calculating/growth_rate",
        )
        self.subscribe_and_callback(
            self._set_ods,
            f"pioreactor/{self.unit}/{self.experiment}/od_reading/ods",
        )
        self.subscribe_and_callback(
            self._set_od_fused,
            f"pioreactor/{self.unit}/{self.experiment}/od_reading/od_fused",
        )

    def _set_growth_rate(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.previous_growth_rate = self._latest_growth_rate
        payload = decode(message.payload, type=structs.GrowthRate)
        self._latest_growth_rate = payload.growth_rate
        self.latest_growth_rate_at = payload.timestamp
        self._latest_growth_rate_event.set()

    def _set_normalized_od(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.previous_normalized_od = self._latest_normalized_od
        payload = decode(message.payload, type=structs.ODFiltered)
        self._latest_normalized_od = payload.od_filtered
        self.latest_normalized_od_at = payload.timestamp
        self._latest_normalized_od_event.set()

    def _set_ods(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.previous_od = self._latest_od
        payload = decode(message.payload, type=structs.ODReadings)
        self._latest_od: dict[pt.PdChannel, float] = {c: payload.ods[c].od for c in payload.ods}
        self.latest_od_at = payload.timestamp
        self._latest_od_event.set()

    def _set_od_fused(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return

        self.previous_od_fused = self._latest_od_fused
        payload = decode(message.payload, type=structs.ODFused)
        self._latest_od_fused = payload.od_fused
        self.latest_od_fused_at = payload.timestamp
        self._latest_od_fused_event.set()

    @property
    def latest_growth_rate(self) -> float:
        # check if None
        if self._latest_growth_rate is None:
            # this should really only happen on the initialization.
            self.logger.debug("Waiting for OD and growth rate data to arrive")
            if not all(is_pio_job_running(["od_reading", "growth_rate_calculating"])):
                raise exc.JobRequiredError("`od_reading` and `growth_rate_calculating` should be Ready.")
            self._latest_growth_rate_event.wait(FIRST_READING_TIMEOUT_SECONDS)
            if self._latest_growth_rate is None:
                raise exc.JobRequiredError("`growth_rate_calculating` should publish a growth_rate reading.")

        if current_utc_datetime() - self.latest_growth_rate_at > STALE_READING_LIMIT:
            raise exc.JobRequiredError(
                "readings are too stale (over 5 minutes old) - are `od_reading` and `growth_rate_calculating` running?"
            )

        return self._latest_growth_rate

    @property
    def latest_normalized_od(self) -> float:
        # check if None
        if self._latest_normalized_od is None:
            # this should really only happen on the initialization.
            self.logger.debug("Waiting for OD and growth rate data to arrive")
            if not all(is_pio_job_running(["od_reading", "growth_rate_calculating"])):
                raise exc.JobRequiredError("`od_reading` and `growth_rate_calculating` should be running.")
            self._latest_normalized_od_event.wait(FIRST_READING_TIMEOUT_SECONDS)
            if self._latest_normalized_od is None:
                raise exc.JobRequiredError("`growth_rate_calculating` should publish an od_filtered reading.")

        if current_utc_datetime() - self.latest_normalized_od_at > STALE_READING_LIMIT:
            raise exc.JobRequiredError(
                "readings are too stale (over 5 minutes old) - are `od_reading` and `growth_rate_calculating` running?"
            )

        return self._latest_normalized_od

    @property
    def latest_od(self) -> dict[pt.PdChannel, float]:
        # check if None
        if self._latest_od is None:
            # this should really only happen on the initialization.
            self.logger.debug("Waiting for OD and growth rate data to arrive")
            if not is_pio_job_running("od_reading"):
                raise exc.JobRequiredError("`od_reading` should be Ready.")
            self._latest_od_event.wait(FIRST_READING_TIMEOUT_SECONDS)
            if self._latest_od is None:
                raise exc.JobRequiredError("`od_reading` should publish raw OD readings.")

        if current_utc_datetime() - self.latest_od_at > STALE_READING_LIMIT:
            raise exc.JobRequiredError(
                f"readings are too stale (over 5 minutes old) - is `od_reading` running?. Last reading occurred at {self.latest_od_at}."
            )

        assert self._latest_od is not None
        return self._latest_od

    @property
    def latest_od_fused(self) -> float:
        # check if None
        if self._latest_od_fused is None:
            self.logger.debug("Waiting for fused OD data to arrive")
            if not is_pio_job_running("od_reading"):
                raise exc.JobRequiredError("`od_reading` should be Ready.")
            self._latest_od_fused_event.wait(FIRST_READING_TIMEOUT_SECONDS)
            if self._latest_od_fused is None:
                raise exc.JobRequiredError("`od_reading` should publish fused OD readings.")

        if current_utc_datetime() - self.latest_od_fused_at > STALE_READING_LIMIT:
            raise exc.JobRequiredError(
                f"fused readings are too stale (over 5 minutes old) - is `od_reading` running?. Last reading occurred at {self.latest_od_fused_at}."
            )

        return self._latest_od_fused

    def latest_biomass_value(
        self,
        biomass_signal: str,
        od_channel: pt.PdChannel | None = None,
    ) -> float:
        if biomass_signal == "normalized_od":
            return self.latest_normalized_od
        elif biomass_signal == "od_fused":
            return self.latest_od_fused
        elif biomass_signal == "od":
            if od_channel is None:
                raise ValueError("od_channel is required when biomass_signal is 'od'.")
            return self.latest_od[od_channel]
        else:
            raise ValueError(
                f"Unsupported biomass_signal={biomass_signal}. Use one of: normalized_od, od_fused, od."
            )

    @property
    def most_stale_time(self) -> datetime:
        return min(self.latest_normalized_od_at, self.latest_growth_rate_at, self.latest_od_at)

    def _send_details_to_mqtt(self) -> None:
        self.publish(
            f"pioreactor/{self.unit}/{self.experiment}/events/{self.job_name}_settings_changed",
            encode(
                structs.AutomationSettings(
                    pioreactor_unit=self.unit,
                    experiment=self.experiment,
                    started_at=self._latest_settings_started_at,
                    ended_at=self._latest_settings_ended_at,
                    automation_name=self.automation_name,
                    settings=encode(
                        {
                            attr: getattr(self, attr, None)
                            for attr, metadata in self.published_settings.items()
                            if metadata["settable"]
                        }
                    ),
                )
            ),
            qos=QOS.EXACTLY_ONCE,
            retain=False,
        )

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in self.published_settings and name != "state" and self.published_settings[name]["settable"]:
            self._latest_settings_ended_at = current_utc_datetime()
            self._send_details_to_mqtt()
            self._latest_settings_started_at, self._latest_settings_ended_at = (
                current_utc_datetime(),
                None,
            )
