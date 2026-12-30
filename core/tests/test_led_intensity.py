# -*- coding: utf-8 -*-
from queue import Queue
from unittest.mock import call
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from pioreactor.actions.led_intensity import ALL_LED_CHANNELS
from pioreactor.actions.led_intensity import change_leds_intensities_temporarily
from pioreactor.actions.led_intensity import click_led_intensity
from pioreactor.actions.led_intensity import is_led_channel_locked
from pioreactor.actions.led_intensity import led_intensity
from pioreactor.actions.led_intensity import LedChannel
from pioreactor.actions.led_intensity import lock_leds_temporarily
from pioreactor.exc import HardwareNotFoundError
from pioreactor.pubsub import QOS
from pioreactor.pubsub import subscribe_and_callback
from pioreactor.types import MQTTMessage
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.job_manager import JobManager
from pioreactor.whoami import get_unit_name


def test_led_change_event_publishes_at_qos_one() -> None:
    unit = get_unit_name()
    experiment = "test_led_change_event_publishes_at_qos_one"
    messages: Queue[MQTTMessage] = Queue()
    with subscribe_and_callback(messages.put, f"pioreactor/{unit}/{experiment}/events/led_change"):
        assert led_intensity({"A": 25.0}, unit=unit, experiment=experiment)
        assert messages.get(timeout=2).qos == QOS.AT_LEAST_ONCE


def test_led_intensity_reuses_one_dac_for_multiple_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    dac = MagicMock(A=8, B=9, C=10, D=11)
    dac_constructor = MagicMock(return_value=dac)
    monkeypatch.setattr("pioreactor.utils.mock.Mock_DAC", dac_constructor)

    assert led_intensity({"A": 10.0, "C": 30.5}, verbose=False, source_of_event="test")

    dac_constructor.assert_called_once_with()
    assert dac.set_intensity_to.call_args_list == [call(8, 10.0), call(10, 30.5)]


def test_led_intensity_does_not_construct_dac_without_an_eligible_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dac_constructor = MagicMock()
    monkeypatch.setattr("pioreactor.utils.mock.Mock_DAC", dac_constructor)

    assert led_intensity({}, verbose=False, source_of_event="test")

    with lock_leds_temporarily(["A", "C"]):
        assert not led_intensity({"A": 10.0, "C": 30.5}, verbose=False, source_of_event="test")

    dac_constructor.assert_not_called()


def test_led_intensity_tracks_completed_writes_on_hardware_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dac = MagicMock(A=8, B=9, C=10, D=11)
    dac.set_intensity_to.side_effect = [None, HardwareNotFoundError()]
    dac_constructor = MagicMock(return_value=dac)
    monkeypatch.setattr("pioreactor.utils.mock.Mock_DAC", dac_constructor)

    assert CliRunner().invoke(click_led_intensity, ["--A", "10", "--C", "30.5"]).exit_code == 1

    dac_constructor.assert_called_once_with()
    assert dac.set_intensity_to.call_args_list == [call(8, 10.0), call(10, 30.5)]
    with local_intermittent_storage("leds") as cache:
        assert cache.getfloat("A") == 10.0
        assert cache.get("C", 0.0) == pytest.approx(0.0)
    with JobManager() as jobs:
        assert jobs.is_job_running("led_intensity")


def test_led_intensity_validates_every_channel_before_touching_the_dac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dac = MagicMock(A=8, B=9, C=10, D=11)
    monkeypatch.setattr("pioreactor.utils.mock.Mock_DAC", MagicMock(return_value=dac))

    assert not led_intensity({"A": 10.0, "C": 150.0}, verbose=False, source_of_event="test")

    dac.set_intensity_to.assert_not_called()


def test_lock_will_prevent_led_from_updating() -> None:
    channel: LedChannel = "A"

    unit = get_unit_name()
    exp = "test_lock_will_prevent_led_from_updating"

    assert led_intensity({"A": 20}, unit=unit, experiment=exp)

    with lock_leds_temporarily([channel]):
        assert not led_intensity({"A": 10}, unit=unit, experiment=exp)

    with local_intermittent_storage("leds") as cache:
        assert float(cache[channel]) == 20


def test_lock_owner_can_update_its_locked_led() -> None:
    unit = get_unit_name()
    experiment = "test_lock_owner_can_update_its_locked_led"

    with lock_leds_temporarily(["A"]) as lock_owner:
        assert led_intensity({"A": 40}, unit=unit, experiment=experiment, lock_owner=lock_owner)
        assert not led_intensity({"A": 30}, unit=unit, experiment=experiment)
        assert not led_intensity({"A": 20}, unit=unit, experiment=experiment, lock_owner="different-owner")

        with local_intermittent_storage("leds") as cache:
            assert float(cache["A"]) == 40


def test_lock_will_prevent_led_from_updating_single_channel_but_not_others_passed_in() -> None:
    unit = get_unit_name()
    exp = "test_lock_will_prevent_led_from_updating_single_channel_but_not_others_passed_in"

    assert led_intensity({"A": 20, "B": 20}, unit=unit, experiment=exp)

    with local_intermittent_storage("leds") as cache:
        assert float(cache["B"]) == 20
        assert float(cache["A"]) == 20

    with lock_leds_temporarily(["A"]):
        assert not led_intensity({"A": 10, "B": 10}, unit=unit, experiment=exp)

    with local_intermittent_storage("leds") as cache:
        assert float(cache["B"]) == 10
        assert float(cache["A"]) == 20


def test_change_leds_intensities_temporarily() -> None:
    unit = get_unit_name()
    exp = "test_change_leds_intensities_temporarily"

    original_settings: dict[LedChannel, float] = {"A": 20, "B": 20, "D": 1.0, "C": 0.0}
    led_intensity(original_settings, unit=unit, experiment=exp)

    with change_leds_intensities_temporarily({"A": 10}, unit=unit, experiment=exp):
        with local_intermittent_storage("leds") as cache:
            assert float(cache["A"]) == 10
            assert float(cache["B"]) == original_settings["B"]

    with local_intermittent_storage("leds") as cache:
        assert float(cache["A"]) == original_settings["A"]
        assert float(cache["B"]) == original_settings["B"]
        assert float(cache["C"]) == original_settings["C"]
        assert float(cache["D"]) == original_settings["D"]

    with change_leds_intensities_temporarily({"A": 10, "C": 10, "D": 0}, unit=unit, experiment=exp):
        with local_intermittent_storage("leds") as cache:
            assert float(cache["A"]) == 10
            assert float(cache["B"]) == original_settings["B"]
            assert float(cache["C"]) == 10
            assert float(cache["D"]) == 0

    with local_intermittent_storage("leds") as cache:
        assert float(cache["A"]) == original_settings["A"]
        assert float(cache["B"]) == original_settings["B"]
        assert float(cache["C"]) == original_settings["C"]
        assert float(cache["D"]) == original_settings["D"]

    with change_leds_intensities_temporarily({}, unit=unit, experiment=exp):
        with local_intermittent_storage("leds") as cache:
            assert float(cache["A"]) == original_settings["A"]
            assert float(cache["B"]) == original_settings["B"]
            assert float(cache["C"]) == original_settings["C"]
            assert float(cache["D"]) == original_settings["D"]


def test_local_cache_is_updated() -> None:
    channel: LedChannel = "B"

    unit = get_unit_name()
    exp = "test_local_cache_is_updated"

    assert led_intensity({channel: 20}, unit=unit, experiment=exp)

    with local_intermittent_storage("leds") as cache:
        assert float(cache[channel]) == 20


def test_partial_led_command_is_tracked_and_can_be_stopped() -> None:
    from pioreactor.cli.pio import kill

    runner = CliRunner()
    with lock_leds_temporarily(["B"]), JobManager() as jobs:
        assert runner.invoke(click_led_intensity, ["--A", "10", "--B", "10"]).exit_code == 1
        assert jobs.is_job_running("led_intensity")
        result = runner.invoke(kill, ["--job-name", "led_intensity"])
        assert result.exit_code == 0, result.output
        assert not jobs.is_job_running("led_intensity")


def test_led_adjustments_share_one_running_job() -> None:
    runner = CliRunner()
    with JobManager() as jobs:
        jobs.register_and_set_running(
            get_unit_name(), "_testing_experiment", "led_intensity", "CLI", 12345, "", False
        )
        assert runner.invoke(click_led_intensity, ["--A", "10"]).exit_code == 0
        assert runner.invoke(click_led_intensity, ["--A", "20"]).exit_code == 0
        assert len([job for job in jobs.list_jobs() if job[0] == "led_intensity"]) == 1


def test_inactive_led_start_reports_failure() -> None:
    from pioreactor.unit_active import save_local_active

    save_local_active(False, stop_activities=False)
    runner = CliRunner()
    assert runner.invoke(click_led_intensity, ["--A", "10"]).exit_code == 1
    assert runner.invoke(click_led_intensity, ["--A", "0"]).exit_code == 0


def test_led_intensity_can_be_killed_by_pio_kill() -> None:
    from pioreactor.cli.pio import kill

    runner = CliRunner()
    assert runner.invoke(click_led_intensity, ["--A", "10"]).exit_code == 0
    with JobManager() as job_manager:
        assert job_manager.is_job_running("led_intensity")

    result = runner.invoke(kill, ["--job-name", "led_intensity"])
    assert result.exit_code == 0, result.output
    with JobManager() as job_manager, local_intermittent_storage("leds") as cache:
        assert not job_manager.is_job_running("led_intensity")
        assert cache.getfloat("A") == 0.0


def test_pio_kill_reports_leds_that_could_not_be_turned_off() -> None:
    from pioreactor.cli.pio import kill
    from pioreactor.unit_active import save_local_active

    runner = CliRunner()
    assert runner.invoke(click_led_intensity, ["--A", "10"]).exit_code == 0
    with lock_leds_temporarily(["A"]):
        result = runner.invoke(kill, ["--job-name", "led_intensity"])

    assert result.exit_code == 1, result.output
    assert "Requested stop for 0 jobs." in result.output
    assert "Unable to stop led_intensity" in result.output
    with JobManager() as job_manager, local_intermittent_storage("leds") as cache:
        assert job_manager.is_job_running("led_intensity")
        assert cache.getfloat("A") == 10.0

    save_local_active(False, stop_activities=False)
    retry = runner.invoke(kill, ["--job-name", "led_intensity"])
    assert retry.exit_code == 0, retry.output
    assert "Requested stop for 1 job." in retry.output
    with JobManager() as job_manager, local_intermittent_storage("leds") as cache:
        assert not job_manager.is_job_running("led_intensity")
        assert cache.getfloat("A") == 0.0


def test_turning_all_leds_off_from_the_cli_ends_the_led_intensity_job() -> None:

    runner = CliRunner()
    runner.invoke(click_led_intensity, ["--A", "10"])
    with JobManager() as job_manager:
        assert job_manager.is_job_running("led_intensity")

    runner.invoke(click_led_intensity, ["--A", "0"])
    with JobManager() as job_manager:
        assert not job_manager.is_job_running("led_intensity")


def test_internal_led_intensity_call_is_not_registered_as_a_running_job() -> None:
    assert led_intensity(
        {"A": 25.0},
        unit=get_unit_name(),
        experiment="test_internal_led_intensity_call",
        source_of_event="camera",
        verbose=False,
    )

    with JobManager() as job_manager:
        assert not job_manager.is_job_running("led_intensity")


def test_invalid_channel_leaves_state_unchanged_and_returns_false() -> None:
    unit = get_unit_name()
    exp = "test_invalid_channel_leaves_state_unchanged"

    # initialize a known state for channel A
    assert led_intensity({"A": 50}, unit=unit, experiment=exp)
    with local_intermittent_storage("leds") as cache:
        initial_a = float(cache["A"])

    # attempt to set an invalid channel
    assert not led_intensity({"Z": 10.0}, unit=unit, experiment=exp)  # type: ignore
    with local_intermittent_storage("leds") as cache:
        # channel A remains unchanged, and invalid channel Z is not added
        assert float(cache["A"]) == initial_a
        assert "Z" not in cache


def test_invalid_intensity_leaves_state_unchanged_and_returns_false() -> None:
    unit = get_unit_name()
    exp = "test_invalid_intensity_leaves_state_unchanged"

    # initialize a known state for channel B
    assert led_intensity({"B": 60}, unit=unit, experiment=exp)
    with local_intermittent_storage("leds") as cache:
        initial_b = float(cache["B"])

    # attempt to set out-of-range intensities
    assert not led_intensity({"B": -1}, unit=unit, experiment=exp)
    assert not led_intensity({"B": 200}, unit=unit, experiment=exp)
    with local_intermittent_storage("leds") as cache:
        assert float(cache["B"]) == initial_b


def test_is_led_channel_locked_directly() -> None:
    # Test is_led_channel_locked and lock_leds_temporarily behavior
    assert not is_led_channel_locked("A")

    with lock_leds_temporarily(["A"]):
        assert is_led_channel_locked("A")

    assert not is_led_channel_locked("A")


def test_nested_lock_leds_temporarily_does_not_release_outer_lock() -> None:
    assert not is_led_channel_locked("A")

    with lock_leds_temporarily(["A"]):
        assert is_led_channel_locked("A")
        with lock_leds_temporarily(["A"]):
            assert is_led_channel_locked("A")
        assert is_led_channel_locked("A")

    assert not is_led_channel_locked("A")


def test_change_leds_intensities_temporarily_invalid_raises_and_state_unchanged() -> None:
    unit = get_unit_name()
    exp = "test_change_leds_invalid"

    # Initialize a valid state for channel A
    assert led_intensity({"A": 30}, unit=unit, experiment=exp)

    with local_intermittent_storage("leds") as cache:
        before = {c: float(cache.get(c, 0.0)) for c in ALL_LED_CHANNELS}

    # Attempt to use invalid intensity inside context manager
    with pytest.raises(ValueError):
        with change_leds_intensities_temporarily({"A": -10}, unit=unit, experiment=exp):
            pass

    # State should remain unchanged after failure
    with local_intermittent_storage("leds") as cache:
        after = {c: float(cache.get(c, 0.0)) for c in ALL_LED_CHANNELS}

    assert after == before


def test_led_intensity_sets_storage_and_defaults_unmodified_channels() -> None:
    # Apply intensities to some channels and verify storage reflects those values
    result = led_intensity({"A": 10.0, "C": 30.5}, verbose=False, source_of_event="test")
    assert result is True
    with local_intermittent_storage("leds") as cache:
        # Modified channels
        assert cache["A"] == pytest.approx(10.0)
        assert cache["C"] == pytest.approx(30.5)


@pytest.mark.parametrize(
    "desired_state",
    [
        {"Z": 5.0},  # invalid channel
        {"A": -1.0},  # intensity below range
        {"B": 101.0},  # intensity above range
    ],
)
def test_led_intensity_invalid_inputs_do_not_modify_storage(desired_state) -> None:
    # Invalid channel names or out-of-range intensities should return False and not touch cache
    result = led_intensity(desired_state, verbose=False, source_of_event="test")
    assert result is False
    with local_intermittent_storage("leds") as cache:
        # Storage should remain empty or default for all channels
        for channel in ALL_LED_CHANNELS:
            # If present, values should be default
            assert cache.get(channel, 0.0) == pytest.approx(0.0)


def test_led_lock_left_by_a_dead_process_is_reclaimed() -> None:
    import subprocess

    dead_process = subprocess.Popen(["true"])
    dead_process.wait()

    with local_intermittent_storage("led_locks") as cache:
        cache["B"] = f"{dead_process.pid}:123"

    try:
        assert not is_led_channel_locked("B")
        assert led_intensity({"B": 20.0}, verbose=False, source_of_event="test")

        with lock_leds_temporarily(["B"]) as lock_owner:
            with local_intermittent_storage("led_locks") as cache:
                assert cache.get("B") == lock_owner
    finally:
        led_intensity({"B": 0.0}, verbose=False, source_of_event="test")
        with local_intermittent_storage("led_locks") as cache:
            cache.pop("B")
