# -*- coding: utf-8 -*-
from contextlib import contextmanager
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from time import sleep
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from msgspec.json import decode
from pioreactor.actions import self_test as self_test_mod
from pioreactor.actions.self_test import click_self_test
from pioreactor.actions.self_test import get_all_tests
from pioreactor.actions.self_test import register_self_tests
from pioreactor.actions.self_test import run_tests


class FakeLifecycle(self_test_mod.SelfTestLifecycle):
    def __init__(self) -> None:
        self.unit = "unit"
        self.experiment = "$experiment"
        self.exit_event = Event()
        self.publish_setting = MagicMock()
        self.mqtt_client = MagicMock()


@pytest.fixture(autouse=True)
def reset_self_test_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(self_test_mod, "REGISTERED_SELF_TESTS", [])
    self_test_mod._ensure_plugin_self_tests_registered.cache_clear()
    monkeypatch.setattr(self_test_mod.plugin_management, "get_plugins", lambda: {})


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("detection_status", ["detected", "configured_camera_not_detected", "unknown"])
def test_camera_self_test_requires_detected_camera(
    monkeypatch: pytest.MonkeyPatch, enabled: str, detection_status: str
) -> None:
    monkeypatch.setitem(self_test_mod.config["camera"], "enabled", enabled)
    monkeypatch.setitem(self_test_mod.config["camera"], "capture_backend", "rpicam")
    monkeypatch.setattr("pioreactor.camera.dev_camera_stills_are_available", lambda *_args: False)
    monkeypatch.setattr("pioreactor.camera.find_camera_capture_command", lambda _backend: "rpicam-still")
    monkeypatch.setattr(
        "pioreactor.camera.get_cached_rpicam_camera_detection_status",
        lambda _command, _index: detection_status,
    )

    assert (self_test_mod.test_camera_capture in get_all_tests()) == (detection_status == "detected")


@pytest.mark.parametrize("capture_result", ["photo", "empty", "error"])
def test_camera_self_test_reports_capture_result_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture_result: str
) -> None:
    image_path = tmp_path / "camera.jpg"

    @contextmanager
    def capture(unit: str, *, experiment: str, capture_focus_score: bool) -> Iterator[tuple[Path, None]]:
        image_path.write_bytes(b"photo" if capture_result == "photo" else b"")
        try:
            if capture_result == "error":
                raise RuntimeError("Camera capture failed")
            yield image_path, None
        finally:
            image_path.unlink()

    monkeypatch.setattr(self_test_mod, "camera_captured_image", capture)
    managed_state = FakeLifecycle()
    results = run_tests(
        [self_test_mod.test_camera_capture],
        managed_state,
        MagicMock(),
        unit="unit",
        testing_experiment="experiment",
    )

    assert results["count_passed"] == int(capture_result == "photo")
    managed_state.publish_setting.assert_called_once_with(
        "test_camera_capture", int(capture_result == "photo")
    )
    assert not image_path.exists()


def test_run_tests_success_and_failure_counts() -> None:
    managed_state = FakeLifecycle()
    logger = MagicMock()
    called_tests: list[str] = []

    def passes(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("passes")

    def fails(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("fails")
        raise RuntimeError("boom")

    results = run_tests([passes, fails], managed_state, logger, unit="unit", testing_experiment="experiment")

    assert called_tests == ["passes", "fails"]
    assert results["count_tested"] == 2
    assert results["count_passed"] == 1
    assert results["failed_tests"] == ["fails"]
    managed_state.publish_setting.assert_any_call("passes", 1)
    managed_state.publish_setting.assert_any_call("fails", 0)


def test_run_tests_stops_when_exit_event_is_set() -> None:
    managed_state = FakeLifecycle()
    logger = MagicMock()
    called_tests: list[str] = []

    def first_test(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("first")
        managed_state.exit_event.set()

    def second_test(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("second")

    results = run_tests(
        [first_test, second_test], managed_state, logger, unit="unit", testing_experiment="experiment"
    )

    assert called_tests == ["first"]
    assert results["count_tested"] == 1
    assert results["count_passed"] == 1
    assert results["failed_tests"] == []
    managed_state.publish_setting.assert_called_once_with("first_test", 1)


def test_run_tests_times_out_and_continues_to_next_test(monkeypatch: pytest.MonkeyPatch) -> None:
    managed_state = FakeLifecycle()
    logger = MagicMock()
    called_tests: list[str] = []
    monkeypatch.setattr("pioreactor.actions.self_test.SELF_TEST_TIMEOUT_SECONDS", 0.01)

    def times_out(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("times_out")
        sleep(0.1)

    def passes(managed_state, logger, unit: str, experiment: str) -> None:
        called_tests.append("passes")

    results = run_tests(
        [times_out, passes], managed_state, logger, unit="unit", testing_experiment="experiment"
    )

    assert called_tests == ["times_out", "passes"]
    assert results["count_tested"] == 2
    assert results["count_passed"] == 1
    assert results["failed_tests"] == ["times_out"]
    managed_state.publish_setting.assert_any_call("times_out", 0)
    managed_state.publish_setting.assert_any_call("passes", 1)


def test_run_tests_timeout_still_executes_test_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    managed_state = FakeLifecycle()
    logger = MagicMock()
    cleaned_up = False
    monkeypatch.setattr("pioreactor.actions.self_test.SELF_TEST_TIMEOUT_SECONDS", 0.01)

    class Resource:
        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
            nonlocal cleaned_up
            cleaned_up = True

    def times_out(managed_state, logger, unit: str, experiment: str) -> None:
        with Resource():
            sleep(0.1)

    results = run_tests([times_out], managed_state, logger, unit="unit", testing_experiment="experiment")

    assert cleaned_up is True
    assert results["count_tested"] == 1
    assert results["count_passed"] == 0
    assert results["failed_tests"] == ["times_out"]


def test_run_tests_does_not_swallow_keyboard_interrupt() -> None:
    managed_state = FakeLifecycle()
    logger = MagicMock()

    def interrupted(managed_state, logger, unit: str, experiment: str) -> None:
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        run_tests([interrupted], managed_state, logger, unit="unit", testing_experiment="experiment")
    managed_state.mqtt_client.publish.assert_not_called()

    managed_state.publish_setting.assert_not_called()


def test_get_all_tests_includes_registered_plugin_tests_once(monkeypatch: pytest.MonkeyPatch) -> None:
    def test_air_bubble_is_running(managed_state, logger, unit: str, experiment: str) -> None:
        pass

    calls = 0

    def fake_get_plugins() -> dict:
        nonlocal calls
        calls += 1
        register_self_tests(test_air_bubble_is_running)
        return {}

    monkeypatch.setattr(self_test_mod.plugin_management, "get_plugins", fake_get_plugins)

    first_result = get_all_tests()
    second_result = get_all_tests()

    assert first_result.count(test_air_bubble_is_running) == 1
    assert second_result.count(test_air_bubble_is_running) == 1
    assert calls == 1


@pytest.mark.parametrize(
    ("args", "prior_results", "expected_checks", "exit_code", "summary"),
    [
        (["-k", "display"], {}, ["display"], 0, 1),
        ([], {}, ["display", "connection"], 1, 0),
        (["-k", "unknown"], {}, [], 2, 1),
        (["--retry-failed"], {"display": 0, "connection": 1}, ["display"], 0, 1),
        (["--retry-failed"], {"display": 1, "connection": 1}, [], 0, 1),
    ],
)
def test_self_test_cli_reports_results_for_selected_checks(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    prior_results: dict[str, int],
    expected_checks: list[str],
    exit_code: int,
    summary: int | None,
) -> None:
    checks: list[str] = []
    retained: dict[str, int | None] = {"all_tests_passed": 1}
    managed_state = FakeLifecycle()
    managed_state.publish_setting.side_effect = retained.__setitem__

    def display(*_args: object) -> None:
        checks.append("display")

    def connection(*_args: object) -> None:
        checks.append("connection")
        raise RuntimeError("Device is offline")

    monkeypatch.setattr(self_test_mod, "get_all_tests", lambda: [display, connection])
    monkeypatch.setattr(self_test_mod, "local_persistent_storage", lambda _name: nullcontext(prior_results))
    monkeypatch.setattr(self_test_mod, "SelfTestLifecycle", lambda *_args: nullcontext(managed_state))
    monkeypatch.setattr(self_test_mod, "create_logger", lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(self_test_mod, "is_pio_job_running", lambda _jobs: [False])

    result = CliRunner().invoke(click_self_test, args)

    assert checks == expected_checks
    assert result.exit_code == exit_code
    assert retained["all_tests_passed"] == summary
    if exit_code == 2:
        assert "No selected self-tests match 'unknown'" in result.output


def test_measurement_history(monkeypatch: pytest.MonkeyPatch) -> None:
    state = FakeLifecycle()
    monkeypatch.setattr(self_test_mod, "is_HAT_present", lambda: True)
    monkeypatch.setattr(self_test_mod, "voltage_in_aux", lambda: 19.5)
    monkeypatch.setattr(self_test_mod.version, "get_firmware_version", lambda: (1, 2))
    monkeypatch.setattr(self_test_mod, "local_persistent_storage", lambda _: nullcontext({}))
    monkeypatch.setattr(
        self_test_mod,
        "get_pioreactor_model",
        lambda: SimpleNamespace(model_name="example", model_version="2.0"),
    )
    tests = [self_test_mod.test_aux_power_is_not_too_high, self_test_mod.test_pioreactor_HAT_present]
    run_tests(tests, state, MagicMock(), state.unit, state.experiment)

    calls = state.mqtt_client.publish.call_args_list
    assert len(calls) == 2
    assert all(
        c.args[0] == "pioreactor/unit/$experiment/events/self_test" and not c.kwargs["retain"] for c in calls
    )
    failed, passed = [decode(c.args[1]) for c in calls]
    assert failed["run_id"] == passed["run_id"]
    assert failed["measurements"] == {"aux_voltage": 19.5}
    assert failed["passed"] is False and failed["error"]
    assert passed["passed"] is True and passed["measurements"] == {}
    for row in (failed, passed):
        assert (row["model_name"], row["model_version"], row["firmware_version"]) == ("example", "2.0", "1.2")
