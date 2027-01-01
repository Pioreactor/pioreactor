# -*- coding: utf-8 -*-
import json
from contextlib import ExitStack
from threading import RLock

import pioreactor.background_jobs.stirring as stirring_mod
import pytest
from click.testing import CliRunner
from pioreactor.background_jobs.od_reading import start_od_reading
from pioreactor.background_jobs.stirring import start_stirring
from pioreactor.background_jobs.stirring import Stirrer
from pioreactor.exc import JobPresentError
from pioreactor.pubsub import collect_all_logs_of_level
from pioreactor.pubsub import publish
from pioreactor.pubsub import subscribe
from pioreactor.pubsub import subscribe_and_callback
from pioreactor.states import JobState as job_state
from pioreactor.structs import SimpleStirringCalibration
from pioreactor.types import MQTTMessage
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.mock import MockRpmCalculator as RpmCalculator
from pioreactor.utils.timing import catchtime
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_unit_name

from .utils import assert_no_retained_message
from .utils import wait_for
from .utils import wait_for_broker


unit = get_unit_name()


def test_rpm_calculator_uses_gpio_event_timestamps() -> None:
    rpm_calculator = stirring_mod.RpmFromFrequency()
    rpm_calculator.clear_aggregates()
    rpm_calculator.collecting = True

    rpm_calculator.callback(0, 0, 0, 1_000_000_000)
    rpm_calculator.callback(0, 0, 0, 1_020_000_000)
    rpm_calculator.callback(0, 0, 0, 1_040_000_000)

    assert rpm_calculator._running_count == 2
    assert rpm_calculator._running_sum == pytest.approx(0.04)


def test_stirring_runs() -> None:
    st = start_stirring(target_rpm=500)
    assert st.duty_cycle > 0
    st.clean_up()


def test_duplicate_start_does_not_setup_or_clean_up_rpm_calculator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exp = "test_duplicate_start_does_not_setup_or_clean_up_rpm_calculator"

    class TrackingRpmCalculator(RpmCalculator):
        setup_calls = 0
        clean_up_calls = 0

        def setup(self) -> None:
            type(self).setup_calls += 1

        def clean_up(self) -> None:
            type(self).clean_up_calls += 1

    monkeypatch.setattr(stirring_mod, "MockRpmCalculator", TrackingRpmCalculator)

    with start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=False):
        with pytest.raises(JobPresentError):
            start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=True)

    assert TrackingRpmCalculator.setup_calls == 0
    assert TrackingRpmCalculator.clean_up_calls == 0


def test_rpm_calculator_is_cleaned_up_when_setup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_rpm_calculator_is_cleaned_up_when_setup_fails"

    class FailingRpmCalculator(RpmCalculator):
        clean_up_calls = 0

        def setup(self) -> None:
            raise RuntimeError("rpm setup failed")

        def clean_up(self) -> None:
            type(self).clean_up_calls += 1

    monkeypatch.setattr(stirring_mod, "MockRpmCalculator", FailingRpmCalculator)

    with pytest.raises(RuntimeError, match="rpm setup failed"):
        start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=True)

    assert FailingRpmCalculator.clean_up_calls == 1
    assert not is_pio_job_running("stirring")


def test_direct_stirrer_construction_does_not_setup_rpm_calculator() -> None:
    exp = "test_direct_stirrer_construction_does_not_setup_rpm_calculator"

    class TrackingRpmCalculator(RpmCalculator):
        setup_calls = 0

        def setup(self) -> None:
            type(self).setup_calls += 1

    rpm_calculator = TrackingRpmCalculator()
    rpm_calculator.setup()

    with Stirrer(500, unit, exp, rpm_calculator=rpm_calculator):
        assert TrackingRpmCalculator.setup_calls == 1


def test_initial_startup_publishes_kick_to_pwm(monkeypatch) -> None:
    exp = "test_initial_startup_publishes_kick_to_pwm"
    observed_dc_payloads: list[dict[str, float]] = []
    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.hardware.voltage_in_aux", lambda: 5.0)

    def collect_pwm_dc(msg) -> None:
        payload = msg.payload.decode()
        if payload:
            observed_dc_payloads.append(json.loads(payload)["channels"])

    subscribe_and_callback(collect_pwm_dc, f"pioreactor/{unit}/{exp}/pwms/channel_dc", allow_retained=False)

    with start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=False):
        assert wait_for(
            lambda: any(100.0 in payload.values() for payload in observed_dc_payloads),
            timeout=3.0,
        )


def test_change_target_rpm_mid_cycle() -> None:
    original_rpm = 500
    exp = "test_change_target_rpm_mid_cycle"

    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()

    with Stirrer(original_rpm, unit, exp, rpm_calculator=rpm_calculator) as st:
        assert st.target_rpm == original_rpm

        new_rpm = 750
        publish(f"pioreactor/{unit}/{exp}/stirring/target_rpm/set", new_rpm)
        assert wait_for(lambda: st.target_rpm == new_rpm, timeout=1.0)
        assert st.state == "ready"

        publish(f"pioreactor/{unit}/{exp}/stirring/target_rpm/set", 0)
        assert wait_for(lambda: st.target_rpm == 0, timeout=1.0)


def test_pause_stirring_mid_cycle() -> None:
    exp = "test_pause_stirring_mid_cycle"
    with Stirrer(500, unit, exp, rpm_calculator=None) as st:
        st.stop_stirring()
        assert st.duty_cycle == 0
        st.start_stirring()
        original_dc = st.duty_cycle
        assert original_dc > 0

        publish(f"pioreactor/{unit}/{exp}/stirring/$state/set", "sleeping")
        assert wait_for(lambda: st.state == st.SLEEPING and st.duty_cycle == 0, timeout=1.0)
        assert st.state == st.SLEEPING
        assert st.duty_cycle == 0

        publish(f"pioreactor/{unit}/{exp}/stirring/$state/set", "ready")
        assert wait_for(
            lambda: st.state == st.READY and st.duty_cycle == original_dc,
            timeout=1.0,
        )
        assert st.state == st.READY
        assert st.duty_cycle == original_dc


def test_sleep_blocks_direct_duty_cycle_changes_until_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    with start_stirring(use_rpm=False, duty_cycle=30) as st:
        observed_on_sleep: list[float] = []
        publish_setting = st._publish_setting

        def record_at_state_change(name: str) -> None:
            if name == "state" and st.state == st.SLEEPING:
                observed_on_sleep.append(st.pwm.duty_cycle)
            publish_setting(name)

        monkeypatch.setattr(st, "_publish_setting", record_at_state_change)
        st.set_state(st.SLEEPING)
        assert observed_on_sleep == [0]
        st.set_duty_cycle(20)
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.set_state(st.READY)
        assert st.duty_cycle == st.pwm.duty_cycle == 30


def test_kick_ends_even_if_reporting_it_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    with start_stirring(use_rpm=False, duty_cycle=20) as st:
        publish_setting = st._publish_setting

        def fail_during_kick(name: str) -> None:
            if name == "duty_cycle" and st.duty_cycle == 70:
                raise RuntimeError("broker unavailable")
            publish_setting(name)

        monkeypatch.setattr(st, "_publish_setting", fail_during_kick)
        with pytest.raises(RuntimeError, match="broker unavailable"):
            st.spin_up(25, kick_seconds=0, kick_duty_cycle=70)
        assert st.duty_cycle == st.pwm.duty_cycle == 25


def test_mqtt_disconnect_releases_pwm_lock_and_allows_restart() -> None:
    exp = "test_mqtt_disconnect_releases_pwm_lock_and_allows_restart"

    st = start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=False)

    with local_intermittent_storage("pwm_locks") as cache:
        assert cache.get(17) is not None

    publish(f"pioreactor/{unit}/{exp}/stirring/$state/set", "disconnected")

    assert wait_for(lambda: st.state == job_state.DISCONNECTED, timeout=3.0)

    with local_intermittent_storage("pwm_locks") as cache:
        assert cache.get(17) is None

    st.clean_up()

    restarted = start_stirring(target_rpm=500, unit=unit, experiment=exp, use_rpm=False)
    assert restarted.duty_cycle > 0
    restarted.clean_up()


def test_set_target_rpm_while_paused_does_not_restart_stirring(monkeypatch) -> None:
    # Unit-level regression check: while not READY, updating target RPM should not kick stirring.
    stirrer = Stirrer.__new__(Stirrer)
    object.__setattr__(stirrer, "rpm_calculator", object())
    object.__setattr__(stirrer, "target_rpm", 500.0)
    object.__setattr__(stirrer, "pid", type("PidStub", (), {"set_setpoint": lambda self, *_: None})())
    object.__setattr__(stirrer, "state", job_state.SLEEPING)
    object.__setattr__(stirrer, "duty_cycle", 0.0)
    object.__setattr__(stirrer, "_estimate_duty_cycle", 10.0)
    object.__setattr__(stirrer, "published_settings", {})
    object.__setattr__(stirrer, "duty_cycle_lock", RLock())
    set_duty_cycle_calls: list[float] = []
    object.__setattr__(
        stirrer,
        "_write_duty_cycle",
        lambda value: set_duty_cycle_calls.append(value),
    )

    Stirrer.set_target_rpm(stirrer, 750.0)

    assert stirrer.target_rpm == 750.0
    assert stirrer._estimate_duty_cycle == 10.0  # no calibration, so keep the learned estimate
    assert stirrer.duty_cycle == 0.0
    assert set_duty_cycle_calls == []


def test_set_duty_cycle_ignores_pwm_cleanup_race() -> None:
    class PwmCleanedDuringChange:
        is_cleaned_up = False

        def change_duty_cycle(self, duty_cycle: float) -> None:
            self.is_cleaned_up = True
            raise ValueError("must call .start() first!")

    class Logger:
        messages: list[str] = []

        def debug(self, message: str) -> None:
            self.messages.append(message)

    stirrer = Stirrer.__new__(Stirrer)
    object.__setattr__(stirrer, "duty_cycle_lock", RLock())
    object.__setattr__(stirrer, "state", job_state.READY)
    object.__setattr__(stirrer, "target_rpm", None)
    object.__setattr__(stirrer, "_shutdown_started", False)
    object.__setattr__(stirrer, "pwm", PwmCleanedDuringChange())
    object.__setattr__(stirrer, "logger", Logger())
    object.__setattr__(stirrer, "duty_cycle", 0.0)
    object.__setattr__(stirrer, "published_settings", {})

    Stirrer.set_duty_cycle(stirrer, 30.0)

    # A rejected PWM change must not be published as applied.
    assert stirrer.duty_cycle == 0.0
    assert stirrer.logger.messages == ["Ignoring duty cycle update after PWM cleanup."]


def test_publish_target_rpm() -> None:
    exp = "test_publish_target_rpm"
    publish(f"pioreactor/{unit}/{exp}/stirring/target_rpm", None, retain=True)
    target_rpm = 500
    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()
    with Stirrer(target_rpm, unit, exp, rpm_calculator=rpm_calculator) as st:
        assert st.target_rpm == target_rpm

        message = subscribe(f"pioreactor/{unit}/{exp}/stirring/target_rpm", timeout=1.0)
        assert message is not None
        assert float(message.payload) == 500


def test_publish_measured_rpm() -> None:
    exp = "test_publish_measured_rpm"

    publish(f"pioreactor/{unit}/{exp}/stirring/measured_rpm", None, retain=True)

    target_rpm = 500
    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()
    with Stirrer(target_rpm, unit, exp, rpm_calculator=rpm_calculator) as st:
        st.start_stirring()
        assert st.target_rpm == target_rpm

        timer = st.rpm_check_repeated_timer
        assert timer is not None and timer.is_alive() and timer.run_immediately
        timer.function(*timer.args, **timer.kwargs)
        wait_for_broker(st.pub_client)

        message = subscribe(f"pioreactor/{unit}/{exp}/stirring/measured_rpm", timeout=3)
        assert message is not None
        assert json.loads(message.payload)["measured_rpm"] == 500


def test_rpm_isnt_updated_if_there_is_no_rpm_measurement() -> None:
    exp = "test_rpm_isnt_updated_if_there_is_no_rpm_measurement"

    publish(f"pioreactor/{unit}/{exp}/stirring/measured_rpm", None, retain=True)

    target_rpm = 500

    with Stirrer(target_rpm, unit, exp, rpm_calculator=None) as st:
        st.start_stirring()
        assert st.target_rpm is None

        timer = st.rpm_check_repeated_timer
        assert timer is not None and timer.is_alive() and timer.run_immediately
        timer.function(*timer.args, **timer.kwargs)
        wait_for_broker(st.pub_client)

        assert_no_retained_message(f"pioreactor/{unit}/{exp}/stirring/measured_rpm")


def test_publish_measured_rpm_in_measure_rpm_only_mode() -> None:
    exp = "test_publish_measured_rpm_in_measure_rpm_only_mode"

    publish(f"pioreactor/{unit}/{exp}/stirring/measured_rpm", None, retain=True)

    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()

    with Stirrer(
        target_rpm=None, unit=unit, experiment=exp, rpm_calculator=rpm_calculator, duty_cycle=100
    ) as st:
        assert st.target_rpm is None
        st.poll(0.0)

        message = subscribe(f"pioreactor/{unit}/{exp}/stirring/measured_rpm", timeout=1.0)
        assert message is not None
        assert json.loads(message.payload)["measured_rpm"] == 500


def test_stirring_with_calibration() -> None:
    exp = "test_stirring_with_calibration"
    with start_stirring(500, unit, exp, calibration=linear_stirring_calibration(exp)) as st:
        # This calibration predicts 20 RPM per percentage point of drive.
        assert st.duty_cycle == pytest.approx(25.0, abs=5.0)
        st.set_target_rpm(1000)
        assert st.duty_cycle == pytest.approx(50.0, abs=5.0)


def test_stirring_wont_fire_last_100dc_on_od_reading_end(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_stirring_wont_fire_last_100dc_on_od_reading_end"
    updates: list[dict[str, float]] = []

    def collect(msg: MQTTMessage) -> None:
        if msg.payload:
            updates.append(json.loads(msg.payload)["channels"])

    monkeypatch.setattr(stirring_mod, "SECONDS_TO_REACH_TARGET_RPM", 0.01)
    with ExitStack() as listeners:
        with start_stirring(
            target_rpm=500,
            unit=unit,
            experiment=exp,
            use_rpm=True,
            enable_dodging_od=True,
            target_rpm_during_od_reading=500,
        ) as st:
            wait_for_broker(st.sub_client)
            with start_od_reading(
                {"1": "90"}, interval=10.0, unit=unit, experiment=exp, fake_data=True, calibration=False
            ):
                # The OD state arrives asynchronously. Resume stirring between readings
                # before stopping OD, so switching back to continuous mode needs no kick.
                assert wait_for(lambda: st.sneak_in_timer is not None)
                assert st.currently_dodging_od and st.enable_dodging_od
                assert st._estimate_duty_cycle > 0
                st.action_to_do_after_od_reading()
                assert st.duty_cycle > 0
                wait_for_broker(st.pub_client)
                listeners.enter_context(
                    subscribe_and_callback(
                        collect, f"pioreactor/{unit}/{exp}/pwms/channel_dc", allow_retained=False
                    )
                )

            assert wait_for(lambda: "target_rpm_during_od_reading" not in st.published_settings)
            assert not st.currently_dodging_od
            assert st.rpm_check_repeated_timer is not None
            assert st.duty_cycle > 0

        # The final empty PWM update also tells us all earlier updates have arrived.
        assert wait_for(lambda: {} in updates)
        assert updates == [{}]


def test_stirring_will_try_to_restart_and_dodge_od_reading() -> None:
    exp = "test_stirring_will_try_to_restart_and_dodge_od_reading"

    with start_od_reading({"1": "90"}, interval=10.0, unit=unit, experiment=exp, fake_data=True):
        with start_stirring(500, unit, exp, use_rpm=True, enable_dodging_od=True) as st:
            assert st.duty_cycle == 0
            assert st._estimate_duty_cycle > 0
            assert st.currently_dodging_od
            assert st.enable_dodging_od


def test_warning_when_dodging_without_stirring_calibration() -> None:
    exp = "test_warning_when_dodging_without_stirring_calibration"

    with collect_all_logs_of_level("WARNING", unit, exp) as warnings:
        with start_stirring(
            target_rpm=500,
            unit=unit,
            experiment=exp,
            use_rpm=True,
            enable_dodging_od=True,
            calibration=False,
        ):
            pass

        # wait inside the collector: exiting it shuts down the client and drops undelivered logs.
        assert wait_for(
            lambda: any(
                "OD dodging is enabled without a stirring calibration." in w["message"] for w in warnings
            ),
            timeout=3.0,
        )


def test_target_rpm_during_od_reading_defaults_to_400_when_not_in_config() -> None:
    exp = "test_target_rpm_during_od_reading_defaults_to_400_when_not_in_config"
    from pioreactor.config import config

    original = config.get("stirring.config", "target_rpm_during_od_reading", fallback=None)
    config.remove_option("stirring.config", "target_rpm_during_od_reading")
    try:
        with start_stirring(500, unit, exp, use_rpm=True) as st:
            assert st.target_rpm_during_od_reading == 400.0
    finally:
        if original is not None:
            config.set("stirring.config", "target_rpm_during_od_reading", original)


def linear_stirring_calibration(name: str) -> SimpleStirringCalibration:
    # RPM = 20 * DC, so it predicts 50% DC for 1000 RPM.
    from pioreactor.utils.splines import spline_fit

    dcs = [0.0, 100.0]
    rpms = [20.0 * dc for dc in dcs]
    return SimpleStirringCalibration(
        calibration_name=name,
        calibrated_on_pioreactor_unit=unit,
        created_at=current_utc_datetime(),
        curve_data_=spline_fit(dcs, rpms, knots=2),
        pwm_hz=200,
        voltage=5.0,
        recorded_data={"x": dcs, "y": rpms},
    )


def start_dodging_stirrer(
    exp: str,
    calibration: bool | SimpleStirringCalibration,
    learned_duty_cycle: float,
    target_rpm_during_od_reading: float = 0,
) -> Stirrer:
    # drive the dodging hooks directly, without an od_reading job or PID updates.
    st = start_stirring(
        1000,
        unit,
        exp,
        use_rpm=True,
        calibration=calibration,
        enable_dodging_od=True,
        target_rpm_during_od_reading=target_rpm_during_od_reading,
    )
    st.rpm_check_repeated_timer.cancel()
    st.poll_and_update_dc = lambda *args, **kwargs: None  # type: ignore
    st.currently_dodging_od = True
    st._estimate_duty_cycle = learned_duty_cycle
    st.set_duty_cycle(learned_duty_cycle)
    return st


def test_dodging_restores_learned_duty_cycle_after_od_reading_without_calibration() -> None:
    exp = "test_dodging_restores_learned_duty_cycle_after_od_reading_without_calibration"

    with start_dodging_stirrer(exp, calibration=False, learned_duty_cycle=35.0) as st:
        st.action_to_do_after_od_reading()
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == 0

        st.action_to_do_after_od_reading()
        assert st.target_rpm == 1000
        assert st.duty_cycle == pytest.approx(35.0)


def test_dodging_restores_learned_duty_cycle_after_od_reading_with_calibration() -> None:
    exp = "test_dodging_restores_learned_duty_cycle_after_od_reading_with_calibration"

    # calibration predicts 50% DC for 1000 RPM, but the PID has learned 35% is correct.
    cal = linear_stirring_calibration(exp)

    with start_dodging_stirrer(exp, calibration=cal, learned_duty_cycle=35.0) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == 0

        st.action_to_do_after_od_reading()
        assert st.target_rpm == 1000
        assert st.duty_cycle == pytest.approx(35.0)


def test_dodging_turned_off_during_od_reading_restores_outside_rpm() -> None:
    exp = "test_dodging_turned_off_during_od_reading_restores_outside_rpm"

    with start_dodging_stirrer(exp, calibration=False, learned_duty_cycle=35.0) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == 0

        st.currently_dodging_od = False
        st.initialize_continuous_operation()
        assert st.target_rpm == 1000
        assert st.duty_cycle > 0


def test_dodging_with_nonzero_rpm_during_od_reading_uses_calibration_then_resumes() -> None:
    exp = "test_dodging_with_nonzero_rpm_during_od_reading_uses_calibration_then_resumes"
    cal = linear_stirring_calibration(exp)

    with start_dodging_stirrer(
        exp, calibration=cal, learned_duty_cycle=35.0, target_rpm_during_od_reading=500
    ) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == pytest.approx(25.0)  # the calibration's prediction for 500 RPM
        assert st.target_rpm == 1000

        st.action_to_do_after_od_reading()
        assert st.duty_cycle == pytest.approx(35.0)


@pytest.mark.parametrize(("target_rpm", "expected_duty_cycle"), [(100.0, 20.0), (900.0, 40.0)])
def test_dodging_clamps_to_the_measured_duty_cycles(target_rpm: float, expected_duty_cycle: float) -> None:
    from pioreactor.utils.splines import spline_fit

    exp = "test_dodging_clamps_to_the_measured_duty_cycles"
    cal = linear_stirring_calibration(exp)
    cal.recorded_data = {"x": [5.0, 20.0, 40.0, 85.0], "y": [100.0, 400.0, 600.0, 900.0]}
    cal.included = [False, True, True, False]
    cal.curve_data_ = spline_fit([20.0, 40.0], [400.0, 600.0], knots=2)

    with start_dodging_stirrer(
        exp, calibration=cal, learned_duty_cycle=35.0, target_rpm_during_od_reading=target_rpm
    ) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == pytest.approx(expected_duty_cycle)
        st.action_to_do_after_od_reading()
        assert st.duty_cycle == pytest.approx(35.0)


def test_changing_target_rpm_during_od_reading_waits_until_after_the_reading() -> None:
    exp = "test_changing_target_rpm_during_od_reading_waits_until_after_the_reading"

    with start_dodging_stirrer(exp, calibration=False, learned_duty_cycle=35.0) as st:
        st.action_to_do_before_od_reading()
        st.set_target_rpm(800)
        assert st.target_rpm == 800
        assert st.duty_cycle == 0

        st.action_to_do_after_od_reading()
        assert st.duty_cycle == pytest.approx(35.0)


def test_zero_target_stops_even_during_a_nonzero_dodging_cycle() -> None:
    exp = "test_zero_target_stops_even_during_a_nonzero_dodging_cycle"
    with start_dodging_stirrer(
        exp,
        calibration=linear_stirring_calibration(exp),
        learned_duty_cycle=35.0,
        target_rpm_during_od_reading=500,
    ) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle > 0
        st.set_target_rpm(0)
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.action_to_do_after_od_reading()
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == st.pwm.duty_cycle == 0


def test_changing_target_rpm_between_od_readings_applies_immediately() -> None:
    exp = "test_changing_target_rpm_between_od_readings_applies_immediately"
    cal = linear_stirring_calibration(exp)

    with start_dodging_stirrer(exp, calibration=cal, learned_duty_cycle=35.0) as st:
        st.action_to_do_before_od_reading()
        st.action_to_do_after_od_reading()
        assert st.duty_cycle == pytest.approx(35.0)

        st.set_target_rpm(500)
        assert st.target_rpm == 500
        assert st.duty_cycle == pytest.approx(st._estimate_duty_cycle)
        assert st.duty_cycle < 35.0


def test_dodging_turned_off_during_nonzero_od_reading_restores_learned_duty_cycle() -> None:
    exp = "test_dodging_turned_off_during_nonzero_od_reading_restores_learned_duty_cycle"
    cal = linear_stirring_calibration(exp)

    with start_dodging_stirrer(
        exp, calibration=cal, learned_duty_cycle=35.0, target_rpm_during_od_reading=500
    ) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == pytest.approx(25.0)

        st.currently_dodging_od = False
        st.initialize_continuous_operation()
        assert st.duty_cycle == pytest.approx(35.0)


def test_waking_from_sleep_while_dodging_waits_for_the_next_od_reading() -> None:
    exp = "test_waking_from_sleep_while_dodging_waits_for_the_next_od_reading"

    with start_dodging_stirrer(exp, calibration=False, learned_duty_cycle=35.0) as st:
        st.action_to_do_before_od_reading()
        st.set_state(st.SLEEPING)
        assert st.duty_cycle == 0

        st.set_state(st.READY)
        assert st.duty_cycle == 0  # might still be inside an OD reading

        st.set_target_rpm(1000)  # not deferred: the reading we slept through is over
        assert st.duty_cycle == pytest.approx(35.0)


@pytest.mark.parametrize("resume", [False, True])
def test_pause_invalidates_in_flight_rpm(monkeypatch: pytest.MonkeyPatch, resume: bool) -> None:
    with start_stirring(500, unit, "test_in_flight_rpm") as st:

        def estimate(duration: float) -> float:
            st.set_state(st.SLEEPING)
            if resume:
                st.set_state(st.READY)
            return 462.0

        monkeypatch.setattr(st.rpm_calculator, "estimate", estimate)
        assert st.poll(1) is None
        assert st.measured_rpm.measured_rpm == 0


@pytest.mark.parametrize("requested", [0.0, 23.0])
def test_manual_duty_survives_pause(requested: float) -> None:
    with start_stirring(None, unit, "test_manual_pause", use_rpm=False, duty_cycle=40) as st:
        st.set_duty_cycle(requested)
        st.set_state(st.SLEEPING)
        assert st.duty_cycle == 0
        st.set_state(st.READY)
        assert st.duty_cycle == st.pwm.duty_cycle == requested


@pytest.mark.parametrize("requested", [0.0, 23.0])
@pytest.mark.parametrize("during_rpm", [0, 400])
def test_dodging_without_rpm_feedback_pauses_and_resumes(requested: float, during_rpm: int) -> None:
    exp = "test_dodging_without_rpm_feedback_pauses_and_resumes"

    with start_stirring(
        None,
        unit,
        exp,
        use_rpm=False,
        enable_dodging_od=True,
        duty_cycle=40.0,
        target_rpm_during_od_reading=during_rpm,
    ) as st:
        st.set_duty_cycle(requested)
        st.currently_dodging_od = True
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == 0

        st.action_to_do_after_od_reading()
        assert st.duty_cycle == st.pwm.duty_cycle == requested

        st.action_to_do_before_od_reading()
        st.set_duty_cycle(25)
        assert st.pwm.duty_cycle == 0
        st.action_to_do_after_od_reading()
        assert st.duty_cycle == st.pwm.duty_cycle == 25


def test_block_until_rpm_is_close_to_target_will_timeout() -> None:
    exp = "test_block_until_rpm_is_close_to_target_will_timeout"
    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()
    with Stirrer(
        2 * RpmCalculator.ALWAYS_RETURN_RPM, unit, exp, rpm_calculator=rpm_calculator  # type: ignore
    ) as st:
        with catchtime() as delta:
            assert not st.block_until_rpm_is_close_to_target(timeout=0.3)
        assert 0.3 <= delta() < 2


def test_block_until_rpm_is_close_will_exit() -> None:
    exp = "test_block_until_rpm_is_close_will_exit"
    rpm_calculator = RpmCalculator()
    rpm_calculator.setup()
    with Stirrer(
        RpmCalculator.ALWAYS_RETURN_RPM, unit, exp, rpm_calculator=rpm_calculator  # type: ignore
    ) as st:
        with catchtime() as delta:
            st.block_until_rpm_is_close_to_target(timeout=50)
        assert delta() < 7


class DummyStirrer:
    def __enter__(self):
        return self

    def __exit__(self, _exc_type, exc, _tb):
        return False

    def block_until_rpm_is_close_to_target(self):
        pass

    def block_until_disconnected(self):
        pass


@pytest.fixture(autouse=True)
def dummy_start_stirring(monkeypatch):
    """Replace start_stirring to capture its kwargs and return a dummy context manager."""
    calls = {}

    def fake_start_stirring(**kwargs):
        calls.update(kwargs)
        return DummyStirrer()

    monkeypatch.setattr(stirring_mod, "start_stirring", fake_start_stirring)
    return calls


def test_click_stirring_accepts_new_flags(dummy_start_stirring) -> None:
    runner = CliRunner()
    result = runner.invoke(
        stirring_mod.click_stirring,
        [
            "--target-rpm",
            "250",
            "--use-rpm",
            "true",
            "--duty-cycle",
            "42.5",
            "--target-rpm-during-od-reading",
            "123.0",
        ],
    )
    assert result.exit_code == 0, result.output
    # Ensure start_stirring was called with the flag values
    assert dummy_start_stirring["target_rpm"] == 250.0
    assert dummy_start_stirring["use_rpm"] is True
    assert dummy_start_stirring["duty_cycle"] == 42.5
    assert dummy_start_stirring["target_rpm_during_od_reading"] == 123.0


def test_click_stirring_target_rpm_zero_is_not_replaced_by_config(dummy_start_stirring) -> None:
    runner = CliRunner()
    result = runner.invoke(stirring_mod.click_stirring, ["--target-rpm", "0"])
    assert result.exit_code == 0, result.output
    assert dummy_start_stirring["target_rpm"] == 0.0


def test_click_stirring_measure_rpm_only_sets_fixed_dc_mode(dummy_start_stirring) -> None:
    runner = CliRunner()
    result = runner.invoke(
        stirring_mod.click_stirring,
        [
            "--target-rpm",
            "250",
            "--use-rpm",
            "false",
            "--duty-cycle",
            "100",
            "--measure-rpm-only",
        ],
    )
    assert result.exit_code == 0, result.output
    assert dummy_start_stirring["target_rpm"] is None
    assert dummy_start_stirring["use_rpm"] is True
    assert dummy_start_stirring["duty_cycle"] == 100.0


@pytest.mark.parametrize(
    "flag",
    [
        "--duty-cycle",
        "--measure-rpm-only",
        "--target-rpm-during-od-reading",
    ],
)
def test_click_stirring_help_includes_new_flags(flag) -> None:
    runner = CliRunner()
    result = runner.invoke(stirring_mod.click_stirring, ["--help"])
    assert result.exit_code == 0
    assert flag in result.output


def test_stirring_started_at_zero_rpm_can_poll_and_update() -> None:
    exp = "test_stirring_started_at_zero_rpm_can_poll_and_update"
    with start_stirring(0.0, unit, exp, use_rpm=True) as st:
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.set_duty_cycle(20)
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.poll_and_update_dc(0.01)
        assert st.target_rpm == 0.0
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.set_target_rpm(400)
        assert st.duty_cycle > 0
        st.set_target_rpm(0)
        assert st.duty_cycle == st.pwm.duty_cycle == 0
        st.set_target_rpm(400)
        assert st.duty_cycle > 0


def test_rpm_polling_after_od_reading_fits_in_the_default_od_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pioreactor.background_jobs.base import compute_od_timing
    from pioreactor.background_jobs.stirring import START_KICK_SECONDS

    exp = "test_rpm_polling_after_od_reading_fits_in_the_default_od_interval"
    polls: list[float] = []

    with start_stirring(500, unit, exp, use_rpm=True) as st:

        def fake_poll(poll_for_seconds: float) -> float:
            polls.append(poll_for_seconds)
            return 500.0

        monkeypatch.setattr(st, "poll", fake_poll)
        st.action_to_do_after_od_reading()
        assert polls == pytest.approx([1.2])

        # the dodging timer stops the job if this raises DodgingTimingError.
        compute_od_timing(
            interval=5.0,
            first_od_obs_time=0.0,
            now=1.0,
            od_duration=st.OD_READING_DURATION,
            pre_delay=1.5,
            post_delay=0.25,
            after_action=START_KICK_SECONDS + sum(polls),
        )


def test_dodging_kicks_when_restarting_from_a_nonzero_rpm_during_od_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exp = "test_dodging_kicks_when_restarting_from_a_nonzero_rpm_during_od_reading"
    cal = linear_stirring_calibration(exp)

    with start_dodging_stirrer(
        exp, calibration=cal, learned_duty_cycle=35.0, target_rpm_during_od_reading=500
    ) as st:
        st.action_to_do_before_od_reading()
        assert st.duty_cycle == pytest.approx(25.0)

        kicks: list[float] = []
        monkeypatch.setattr(st, "spin_up", lambda dc, kick_seconds: kicks.append(dc))
        st.action_to_do_after_od_reading()
        assert kicks == [pytest.approx(35.0)]


@pytest.mark.parametrize(
    ("seconds_stirring", "duty_cycle_is_updated"),
    [(30.0, True), (2.25, False)],  # an OD reading every ~35 s vs. every 5 s
)
def test_dodging_only_corrects_the_duty_cycle_once_the_stir_bar_is_back_to_speed(
    monkeypatch: pytest.MonkeyPatch, seconds_stirring: float, duty_cycle_is_updated: bool
) -> None:
    exp = "test_dodging_only_corrects_the_duty_cycle_once_the_stir_bar_is_back_to_speed"
    monkeypatch.setattr(stirring_mod, "SECONDS_TO_REACH_TARGET_RPM", 0.01)
    polls: list[float] = []

    with start_stirring(1000, unit, exp, use_rpm=True, calibration=False) as st:

        def fake_poll(poll_for_seconds: float) -> float:
            polls.append(poll_for_seconds)
            return 500.0  # too slow

        monkeypatch.setattr(st, "poll", fake_poll)
        st.currently_dodging_od = True
        st._event_is_dodging_od.clear()
        st._seconds_stirring_between_od_readings = seconds_stirring
        st._estimate_duty_cycle = 35.0

        st.action_to_do_after_od_reading()

        assert len(polls) == 1
        if duty_cycle_is_updated:
            assert st.duty_cycle > 35.0
        else:
            assert st.duty_cycle == pytest.approx(35.0)


@pytest.mark.parametrize(
    ("voltage", "duty_cycle", "expected_kick"),
    [
        (5.0, 30.0, 100.0),
        (5.2, 30.0, 100.0),
        (5.9, 30.0, 100.0),
        (6.0, 30.0, 100.0),
        (9.0, 30.0, 64.583333),
        (9.0, 75.0, 75.0),
        (12.0, 15.0, 100 * 3.5 / 12),
        (12.0, 40.0, 40.0),  # never kick below the working duty cycle
        (14.0, 15.0, 25.0),
        (3.3, 30.0, 100.0),
    ],
)
def test_kick_duty_cycle_scales_with_supply_voltage(
    voltage: float, duty_cycle: float, expected_kick: float
) -> None:
    exp = "test_kick_duty_cycle_scales_with_supply_voltage"
    with start_stirring(500, unit, exp, use_rpm=True, calibration=False) as st:
        st._supply_voltage = voltage
        assert st.kick_duty_cycle(duty_cycle) == pytest.approx(expected_kick)


def test_supply_voltage_is_measured_once(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_supply_voltage_is_measured_once"
    reads: list[float] = []

    def fake_voltage_in_aux() -> float:
        reads.append(12.0)
        return 12.0

    monkeypatch.setattr("pioreactor.hardware.voltage_in_aux", fake_voltage_in_aux)
    with start_stirring(500, unit, exp, use_rpm=True, calibration=False) as st:
        st.spin_up(15.0, kick_seconds=0)
        st.spin_up(15.0, kick_seconds=0)
        assert reads == [12.0]


def test_stirring_starts_when_calibration_has_no_solution(monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.exc import NoSolutionsFoundError

    exp = "test_stirring_starts_when_calibration_has_no_solution"
    cal = linear_stirring_calibration(exp)

    def no_solution(*args, **kwargs) -> float:
        raise NoSolutionsFoundError("No solutions found")

    monkeypatch.setattr(SimpleStirringCalibration, "y_to_x", no_solution)

    with start_stirring(
        1000,
        unit,
        exp,
        use_rpm=True,
        calibration=cal,
        enable_dodging_od=True,
        target_rpm_during_od_reading=500,
    ) as st:
        st._estimate_duty_cycle = 40.0
        st.set_target_rpm(800)
        assert st.target_rpm == 800
        assert st.duty_cycle == pytest.approx(40.0)
        # dodging falls back to scaling the learned duty cycle.
        assert st.duty_cycle_during_od_reading() == pytest.approx(40.0 * 500 / 800)


def test_warning_when_supply_voltage_differs_from_calibration(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_warning_when_supply_voltage_differs_from_calibration"
    cal = linear_stirring_calibration(exp)  # made at 5.0 V
    monkeypatch.setattr("pioreactor.hardware.voltage_in_aux", lambda: 12.2)

    with collect_all_logs_of_level("WARNING", unit, exp) as warnings:
        with start_stirring(500, unit, exp, use_rpm=True, calibration=cal):
            pass

        assert wait_for(
            lambda: any("was made at 5.0 V" in w["message"] for w in warnings),
            timeout=3.0,
        )


def test_no_voltage_warning_within_one_volt(monkeypatch: pytest.MonkeyPatch) -> None:
    exp = "test_no_voltage_warning_within_one_volt"
    cal = linear_stirring_calibration(exp)  # made at 5.0 V
    monkeypatch.setattr("pioreactor.hardware.voltage_in_aux", lambda: 5.9)
    warnings: list[str] = []

    with start_stirring(500, unit, exp, use_rpm=True, calibration=cal) as st:
        monkeypatch.setattr(st.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
        st.load_calibration(cal)

    assert not any("was made at" in w for w in warnings)
