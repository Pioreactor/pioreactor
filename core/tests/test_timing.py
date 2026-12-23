# -*- coding: utf-8 -*-
# test_timing.py
import datetime
import time
from itertools import pairwise
from queue import Queue
from statistics import fmean
from statistics import pstdev
from threading import Event

import pytest
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import paused_timer
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.utils.timing import to_datetime
from pioreactor.utils.timing import to_iso_format


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf"), -float("inf"), 1e30])
def test_repeated_timer_rejects_invalid_interval(interval: float) -> None:
    with pytest.raises(ValueError, match="interval must be finite and positive"):
        RepeatedTimer(interval, lambda: None)


@pytest.mark.parametrize("initially_paused", [False, True])
def test_paused_timer_restores_state_after_nested_context_and_exception(initially_paused: bool) -> None:
    timer = RepeatedTimer(1, lambda: None)
    if initially_paused:
        timer.pause()

    with pytest.raises(ValueError, match="callback failed"):
        with paused_timer(timer):
            assert timer.is_paused
            with paused_timer(timer):
                assert timer.is_paused
            assert timer.is_paused
            raise ValueError("callback failed")

    assert timer.is_paused is initially_paused


def test_inverse_relationship() -> None:
    dt = current_utc_datetime()
    assert dt == to_datetime(to_iso_format(dt))


def test_to_datetime() -> None:
    assert to_datetime("2010-01-01T00:00:00Z") == datetime.datetime(
        2010, 1, 1, 0, 0, tzinfo=datetime.timezone.utc
    )
    assert to_datetime("2010-01-01T00:00:00.000Z") == datetime.datetime(
        2010, 1, 1, 0, 0, tzinfo=datetime.timezone.utc
    )


def test_repeated_timer_time_to_next_run_is_zero_before_start() -> None:
    timer = RepeatedTimer(5, lambda: None)

    assert timer.time_to_next_run == 0


def test_repeated_timer_will_not_execute_if_killed_during_run_immediately_paused() -> None:
    class Counter:
        counter = 0

        def __init__(self) -> None:
            self.thread = RepeatedTimer(5, self.run, run_immediately=True, run_after=60).start()

        def run(self) -> None:
            self.counter += 1

    c = Counter()
    c.thread.join()

    assert c.counter == 0


def measure_intervals(interval: float, samples: int) -> list[float]:
    timestamps: list[float] = []
    done = Event()

    def run() -> None:
        timestamps.append(time.perf_counter())
        if len(timestamps) == samples + 1:
            done.set()

    timer = RepeatedTimer(interval, run).start()
    try:
        assert done.wait((samples + 1) * interval + 2)
    finally:
        timer.cancel()

    return [end - start for start, end in pairwise(timestamps)]


@pytest.mark.slow
def test_repeated_timer_has_low_variance() -> None:
    for interval in (0.01, 0.04):
        deltas = measure_intervals(interval, 100)
        assert abs(fmean(deltas) - interval) < 1e-3
        assert pstdev(deltas) < 0.005


@pytest.mark.timeout(5)
def test_repeated_timer_has_low_variance_even_for_noisy_process(monkeypatch: pytest.MonkeyPatch) -> None:
    # The test above measures OS jitter. Here, vary callback work from 10 to 50 ms
    # and check that the timer compensates for it on every 200 ms deadline.
    now = 0.0
    ticks: list[float] = []

    def run() -> None:
        nonlocal now
        ticks.append(now)
        now += (len(ticks) % 5 + 1) * 0.01

    def wait(delay: float) -> bool:
        nonlocal now
        now += delay
        return len(ticks) == 25

    timer = RepeatedTimer(0.2, run)
    monkeypatch.setattr("pioreactor.utils.timing.perf_counter", lambda: now)
    monkeypatch.setattr(timer.event, "wait", wait)
    timer._target()
    assert ticks == pytest.approx([0.2 * i for i in range(1, 26)], abs=1e-6)


@pytest.mark.slow
def test_repeated_timer_run_immediately_works_as_intended() -> None:
    for immediate in (True, False):
        ticks: Queue[float] = Queue()
        interval = 0.2
        timer = RepeatedTimer(
            interval, lambda: ticks.put(time.perf_counter()), run_immediately=immediate
        ).start()
        try:
            if immediate:
                assert ticks.get(timeout=1) - timer.start_time < interval
            assert ticks.get(timeout=1) - timer.start_time == pytest.approx(interval, abs=0.05)
        finally:
            timer.cancel()


def test_repeated_timer_run_after_works_as_intended() -> None:
    for delay in (0.0, 0.2):
        ticks: Queue[float] = Queue()
        start = time.perf_counter()
        timer = RepeatedTimer(
            5, lambda: ticks.put(time.perf_counter()), run_immediately=True, run_after=delay
        ).start()
        try:
            assert ticks.get(timeout=1) - start == pytest.approx(delay, abs=0.05)
        finally:
            timer.cancel()


def test_repeated_timer_run_immediately() -> None:
    event = Event()
    timer = RepeatedTimer(2, event.set, run_immediately=True).start()
    try:
        assert event.wait(1)
    finally:
        timer.cancel()


def test_repeated_timer_pause_unpause() -> None:
    tick = Event()
    timer = RepeatedTimer(0.05, tick.set).start()
    try:
        assert tick.wait(1)
        timer.pause()
        tick.clear()
        assert not tick.wait(0.15)
        timer.unpause()
        assert tick.wait(1)
    finally:
        timer.cancel()


def test_repeated_timer_args_kwargs() -> None:
    calls: Queue[tuple[str, str]] = Queue()

    def sample_function(arg1: str, *, kwarg1: str) -> None:
        calls.put((arg1, kwarg1))

    timer = RepeatedTimer(0.05, sample_function, args=("test_arg",), kwargs={"kwarg1": "test_kwarg"}).start()
    try:
        assert calls.get(timeout=1) == ("test_arg", "test_kwarg")
    finally:
        timer.cancel()


def test_repeated_timer_cancel() -> None:
    tick = Event()
    timer = RepeatedTimer(0.05, tick.set).start()
    try:
        assert tick.wait(1)
    finally:
        timer.cancel()
    assert not timer.is_alive()
    tick.clear()
    assert not tick.wait(0.1)


def test_repeated_timer_interval_accuracy_single_interval() -> None:
    tick = Event()
    interval = 0.5
    start = time.perf_counter()
    timer = RepeatedTimer(interval, tick.set).start()
    try:
        assert tick.wait(2)
        assert time.perf_counter() - start == pytest.approx(interval, rel=0.1)
    finally:
        timer.cancel()


def test_repeated_timer_interval_accuracy_multiple_intervals() -> None:
    interval = 0.05
    deltas = measure_intervals(interval, 3)
    assert sum(deltas) == pytest.approx(3 * interval, abs=0.04)


def test_repeated_timer_interval_accuracy_with_pause_unpause() -> None:
    ticks: Queue[float] = Queue()
    interval = 0.2
    timer = RepeatedTimer(interval, lambda: ticks.put(time.perf_counter())).start()
    try:
        first = ticks.get(timeout=1)
        timer.pause()
        # Resume halfway between ticks. The timer must keep its original phase.
        time.sleep(2.5 * interval)
        assert ticks.empty()
        timer.unpause()
        second = ticks.get(timeout=1)
        assert second - first == pytest.approx(3 * interval, abs=0.05)
    finally:
        timer.cancel()
