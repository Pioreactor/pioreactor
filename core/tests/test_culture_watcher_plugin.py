# -*- coding: utf-8 -*-
"""Tests for the drop-in alert logic in contrib/plugin_jobs/culture_watcher.py."""

from __future__ import annotations

import importlib.util
import sys
import typing as t
from pathlib import Path

import pytest


def _load_module() -> t.Any:
    path = Path(__file__).resolve().parents[2] / "contrib" / "plugin_jobs" / "culture_watcher.py"
    spec = importlib.util.spec_from_file_location("culture_watcher_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


watcher = _load_module()

NAN = float("nan")


@pytest.mark.parametrize("growth_rate", [0.3, 0.0001, 1.49])
def test_evaluate_growth_rate_is_quiet_within_bounds(growth_rate: float) -> None:
    assert watcher.evaluate_growth_rate("worker1", growth_rate, stalled_below=0.0, runaway_above=1.5) is None


def test_evaluate_growth_rate_flags_a_stalled_culture() -> None:
    alert = watcher.evaluate_growth_rate("worker1", -0.2, stalled_below=0.0, runaway_above=1.5)

    assert alert is not None
    assert alert.key == "worker1:growth_rate:stalled"
    assert alert.severity == "warning"
    assert "`worker1`" in alert.message


def test_evaluate_growth_rate_flags_an_implausible_rate_as_a_notice() -> None:
    alert = watcher.evaluate_growth_rate("worker1", 2.0, stalled_below=0.0, runaway_above=1.5)

    assert alert is not None
    assert alert.key == "worker1:growth_rate:runaway"
    assert alert.severity == "notice"


def test_evaluate_growth_rate_ignores_a_missing_estimate() -> None:
    assert watcher.evaluate_growth_rate("worker1", NAN, stalled_below=0.0, runaway_above=1.5) is None


def test_evaluate_od_flags_only_above_the_limit() -> None:
    assert watcher.evaluate_od("worker1", 2.9, max_od=3.0) is None
    assert watcher.evaluate_od("worker1", NAN, max_od=3.0) is None

    alert = watcher.evaluate_od("worker1", 3.5, max_od=3.0)
    assert alert is not None
    assert alert.key == "worker1:od:over_max"


def test_evaluate_temperature_needs_a_target() -> None:
    assert watcher.evaluate_temperature("worker1", 20.0, None, max_drift=2.0) is None


def test_evaluate_temperature_is_quiet_within_the_drift() -> None:
    assert watcher.evaluate_temperature("worker1", 31.5, 30.0, max_drift=2.0) is None
    assert watcher.evaluate_temperature("worker1", 28.0, 30.0, max_drift=2.0) is None


def test_evaluate_temperature_names_the_direction_of_the_drift() -> None:
    below = watcher.evaluate_temperature("worker1", 26.0, 30.0, max_drift=2.0)
    assert below is not None
    assert below.key == "worker1:temperature:below_target"
    assert "below" in below.message

    above = watcher.evaluate_temperature("worker1", 34.0, 30.0, max_drift=2.0)
    assert above is not None
    assert above.key == "worker1:temperature:above_target"
    assert "cannot cool" in above.message


def test_alert_keys_separate_units() -> None:
    first = watcher.evaluate_od("worker1", 4.0, max_od=3.0)
    second = watcher.evaluate_od("worker2", 4.0, max_od=3.0)

    assert first is not None and second is not None
    assert first.key != second.key


def test_watcher_alerts_once_then_rearms_after_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(watcher, "monotonic", lambda: now[0])

    with watcher.CultureWatcher(
        unit="unit",
        experiment="test_watcher_alerts_once_then_rearms",
        stalled_below=0.0,
        runaway_above=1.5,
        max_od=3.0,
        max_temperature_drift=2.0,
    ) as job:

        def read_od(value: float) -> int:
            job._handle("worker1:od", watcher.evaluate_od("worker1", value, max_od=job.max_od))
            return job.alerts_raised

        assert read_od(4.0) == 1
        assert read_od(4.0) == 1  # still bad, already reported

        read_od(1.0)
        assert read_od(4.0) == 1  # recovered, but too soon to repeat

        read_od(1.0)
        now[0] = watcher.REPEAT_ALERT_AFTER_SECONDS + 1
        assert read_od(4.0) == 2

        job.set_max_od(3.5)
        assert read_od(4.0) == 3  # a new threshold is judged afresh
