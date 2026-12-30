# -*- coding: utf-8 -*-
"""
A drop-in plugin job that watches a cluster's live data and raises an alert when a
culture or a unit looks wrong: growth has stalled, optical density has run away, or
the heater cannot hold its setpoint.

It only listens; it never changes a setting, dose or temperature.

Install by copying this file to `~/.pioreactor/plugins/` on the leader, then
`pio run culture_watcher`. Remove it by deleting that copy. See contrib/plugin_jobs/README.md.
"""

from __future__ import annotations

import typing as t
from time import monotonic

import click
from pioreactor.background_jobs.base import LongRunningBackgroundJobContrib
from pioreactor.config import get_config
from pioreactor.pubsub import publish
from pioreactor.types import MQTTMessage
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import UNIVERSAL_EXPERIMENT

__plugin_name__ = "culture-watcher"
__plugin_version__ = "0.1.0"
__plugin_summary__ = "Alerts when growth stalls, OD runs away, or temperature drifts."

# Severities, in the order the Pioreactor log levels are ranked.
Severity = t.Literal["notice", "warning"]


# A noisy value hovering at its threshold may re-alert at most this often.
REPEAT_ALERT_AFTER_SECONDS = 30 * 60


class Alert(t.NamedTuple):
    key: str  # identifies the condition, so repeats can be suppressed
    severity: Severity
    message: str


def evaluate_growth_rate(
    unit: str,
    growth_rate: float,
    *,
    stalled_below: float,
    runaway_above: float,
) -> Alert | None:
    """
    Growth rate is per hour. A negative rate means the culture is losing density, which
    is normal just after inoculation and worrying hours later, so the caller decides when
    to start checking rather than this function.
    """
    if growth_rate != growth_rate:  # NaN, i.e. no estimate yet
        return None
    if growth_rate < stalled_below:
        return Alert(
            key=f"{unit}:growth_rate:stalled",
            severity="warning",
            message=(
                f"Growth on `{unit}` has stalled: growth rate {growth_rate:.3f}/h is below "
                f"{stalled_below:.3f}/h."
            ),
        )
    if growth_rate > runaway_above:
        return Alert(
            key=f"{unit}:growth_rate:runaway",
            severity="notice",
            message=(
                f"Growth on `{unit}` is unusually fast: growth rate {growth_rate:.3f}/h is above "
                f"{runaway_above:.3f}/h. Check the blank and the OD calibration."
            ),
        )
    return None


def evaluate_od(unit: str, od_filtered: float, *, max_od: float) -> Alert | None:
    if od_filtered != od_filtered:
        return None
    if od_filtered > max_od:
        return Alert(
            key=f"{unit}:od:over_max",
            severity="warning",
            message=f"Normalized OD on `{unit}` is {od_filtered:.2f}, above the limit of {max_od:.2f}.",
        )
    return None


def evaluate_temperature(
    unit: str,
    temperature: float,
    target_temperature: float | None,
    *,
    max_drift: float,
) -> Alert | None:
    """
    The Pioreactor heats but cannot cool, so a culture above its setpoint in a warm room
    is a different problem from one the heater cannot reach. Both are reported, with the
    direction named.
    """
    if target_temperature is None or temperature != temperature:
        return None
    drift = temperature - target_temperature
    if abs(drift) <= max_drift:
        return None
    if drift < 0:
        return Alert(
            key=f"{unit}:temperature:below_target",
            severity="warning",
            message=(
                f"`{unit}` is {abs(drift):.1f} C below its target of {target_temperature:.1f} C "
                f"(currently {temperature:.1f} C). The heater may not keep up."
            ),
        )
    return Alert(
        key=f"{unit}:temperature:above_target",
        severity="warning",
        message=(
            f"`{unit}` is {drift:.1f} C above its target of {target_temperature:.1f} C "
            f"(currently {temperature:.1f} C). The Pioreactor cannot cool."
        ),
    )


class CultureWatcher(LongRunningBackgroundJobContrib):
    job_name = "culture_watcher"

    published_settings = {
        "stalled_below": {"datatype": "float", "settable": True, "unit": "1/h"},
        "runaway_above": {"datatype": "float", "settable": True, "unit": "1/h"},
        "max_od": {"datatype": "float", "settable": True, "unit": "AU"},
        "max_temperature_drift": {"datatype": "float", "settable": True, "unit": "℃"},
        "alerts_raised": {"datatype": "integer", "settable": False},
    }

    def __init__(
        self,
        unit: str,
        experiment: str,
        stalled_below: float,
        runaway_above: float,
        max_od: float,
        max_temperature_drift: float,
    ) -> None:
        super().__init__(unit=unit, experiment=experiment, plugin_name=__plugin_name__)
        self.stalled_below = float(stalled_below)
        self.runaway_above = float(runaway_above)
        self.max_od = float(max_od)
        self.max_temperature_drift = float(max_temperature_drift)
        self.alerts_raised = 0

        # The last target each unit reported, so a temperature reading can be compared
        # against it. Retained topics mean these usually arrive before the first reading.
        self._target_temperatures: dict[str, float] = {}
        # Conditions already reported, so one that stays bad is logged once.
        self._active_alerts: set[str] = set()
        self._last_alerted_at: dict[str, float] = {}

        self.start_passive_listeners()

    def start_passive_listeners(self) -> None:
        self.subscribe_and_callback(
            self._on_growth_rate,
            "pioreactor/+/+/growth_rate_calculating/growth_rate",
        )
        self.subscribe_and_callback(
            self._on_od,
            "pioreactor/+/+/growth_rate_calculating/od_filtered",
        )
        self.subscribe_and_callback(
            self._on_target_temperature,
            "pioreactor/+/+/temperature_automation/target_temperature",
        )
        self.subscribe_and_callback(
            self._on_temperature,
            "pioreactor/+/+/temperature_automation/temperature",
        )

    @staticmethod
    def _unit_from_topic(topic: str) -> str:
        return topic.split("/")[1]

    @staticmethod
    def _value(message: MQTTMessage, key: str) -> float | None:
        """Settings arrive either as a bare number or as JSON carrying a timestamp."""
        payload = message.payload
        if not payload:
            return None
        text = payload.decode().strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            from json import loads

            value = loads(text)
        except ValueError:
            return None
        if isinstance(value, dict):
            value = value.get(key)
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    def _on_growth_rate(self, message: MQTTMessage) -> None:
        value = self._value(message, "growth_rate")
        if value is None:
            return
        unit = self._unit_from_topic(message.topic)
        self._handle(
            f"{unit}:growth_rate",
            evaluate_growth_rate(
                unit,
                value,
                stalled_below=self.stalled_below,
                runaway_above=self.runaway_above,
            ),
        )

    def _on_od(self, message: MQTTMessage) -> None:
        value = self._value(message, "od_filtered")
        if value is None:
            return
        unit = self._unit_from_topic(message.topic)
        self._handle(f"{unit}:od", evaluate_od(unit, value, max_od=self.max_od))

    def _on_target_temperature(self, message: MQTTMessage) -> None:
        value = self._value(message, "target_temperature")
        unit = self._unit_from_topic(message.topic)
        if value is None:
            self._target_temperatures.pop(unit, None)
        else:
            self._target_temperatures[unit] = value

    def _on_temperature(self, message: MQTTMessage) -> None:
        value = self._value(message, "temperature")
        if value is None:
            return
        unit = self._unit_from_topic(message.topic)
        self._handle(
            f"{unit}:temperature",
            evaluate_temperature(
                unit,
                value,
                self._target_temperatures.get(unit),
                max_drift=self.max_temperature_drift,
            ),
        )

    def _handle(self, condition: str, alert: Alert | None) -> None:
        """`condition` is `<unit>:<measurement>`, the prefix shared by its alert keys."""
        key = alert.key if alert is not None else None
        # Re-arm whatever this reading shows is no longer true.
        self._active_alerts = {
            active
            for active in self._active_alerts
            if active == key or not active.startswith(f"{condition}:")
        }
        if alert is None or alert.key in self._active_alerts:
            return

        now = monotonic()
        last_alerted_at = self._last_alerted_at.get(alert.key)
        if last_alerted_at is not None and now - last_alerted_at < REPEAT_ALERT_AFTER_SECONDS:
            return

        self._active_alerts.add(alert.key)
        self._last_alerted_at[alert.key] = now
        self.alerts_raised = self.alerts_raised + 1
        getattr(self.logger, alert.severity)(alert.message)
        publish(
            f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/alert",
            alert.message,
            retain=False,
        )

    def _rearm(self, measurement: str) -> None:
        """Forget reported alerts, so a changed threshold is judged afresh."""
        self._active_alerts = {key for key in self._active_alerts if f":{measurement}:" not in key}
        self._last_alerted_at = {
            key: at for key, at in self._last_alerted_at.items() if f":{measurement}:" not in key
        }

    def set_stalled_below(self, value: float) -> None:
        self.stalled_below = float(value)
        self._rearm("growth_rate")

    def set_runaway_above(self, value: float) -> None:
        self.runaway_above = float(value)
        self._rearm("growth_rate")

    def set_max_od(self, value: float) -> None:
        value = float(value)
        if value <= 0:
            raise ValueError("max_od must be > 0")
        self.max_od = value
        self._rearm("od")

    def set_max_temperature_drift(self, value: float) -> None:
        value = float(value)
        if value <= 0:
            raise ValueError("max_temperature_drift must be > 0")
        self.max_temperature_drift = value
        self._rearm("temperature")

    def on_disconnected(self) -> None:
        self._active_alerts.clear()
        self._target_temperatures.clear()


def _config_default(option: str, fallback: float) -> float:
    return get_config().getfloat("culture_watcher.config", option, fallback=fallback)


@click.command(name="culture_watcher")
@click.option("--stalled-below", type=float, default=lambda: _config_default("stalled_below", 0.0))
@click.option("--runaway-above", type=float, default=lambda: _config_default("runaway_above", 1.5))
@click.option("--max-od", type=float, default=lambda: _config_default("max_od", 3.0))
@click.option(
    "--max-temperature-drift", type=float, default=lambda: _config_default("max_temperature_drift", 2.0)
)
def click_culture_watcher(
    stalled_below: float, runaway_above: float, max_od: float, max_temperature_drift: float
) -> None:
    """Watch the cluster's live data and log an alert when a culture or unit looks wrong."""
    with CultureWatcher(
        unit=get_unit_name(),
        experiment=UNIVERSAL_EXPERIMENT,  # watches every experiment, like the other logs2x jobs
        stalled_below=stalled_below,
        runaway_above=runaway_above,
        max_od=max_od,
        max_temperature_drift=max_temperature_drift,
    ) as job:
        job.block_until_disconnected()
