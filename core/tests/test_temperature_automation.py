# -*- coding: utf-8 -*-
import pytest
from pioreactor import pubsub
from pioreactor import structs
from pioreactor.automations.temperature import OnlyRecordTemperature
from pioreactor.automations.temperature import Thermostat
from pioreactor.background_jobs.temperature_automation import TemperatureAutomationJob
from pioreactor.whoami import get_unit_name

from .utils import wait_for

unit = get_unit_name()


@pytest.mark.slow
def test_thermostat_automation() -> None:
    experiment = "test_thermostat_automation"
    with Thermostat(target_temperature=50, unit=unit, experiment=experiment) as automation_job:
        # 85 is too high - clamps to MAX_TARGET_TEMP
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/temperature_automation/target_temperature/set",
            85,
        )
        assert wait_for(
            lambda: automation_job.target_temperature == automation_job.MAX_TARGET_TEMP,
            timeout=1.0,
        )

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/temperature_automation/target_temperature/set",
            35,
        )
        assert wait_for(lambda: automation_job.target_temperature == 35, timeout=1.0)


def test_heating_is_reduced_when_set_temp_is_exceeded() -> None:
    experiment = "test_heating_is_reduced_when_set_temp_is_exceeded"
    with OnlyRecordTemperature(unit=unit, experiment=experiment) as t:
        setattr(
            t.heating_pcb_tmp_driver,
            "get_temperature",
            lambda *args: t.MAX_TEMP_TO_REDUCE_HEATING + 0.1,
        )
        t._update_heater(50)
        assert t.heater_duty_cycle == 50
        t.read_external_temperature()

        assert 0 < t.heater_duty_cycle < 50


def test_thermostat_doesnt_fail_when_initial_target_is_less_than_initial_temperature() -> None:
    experiment = "test_thermostat_doesnt_fail_when_initial_target_is_less_than_initial_temperature"
    with Thermostat(unit=unit, experiment=experiment, target_temperature=20) as t:
        assert t.state == "ready"
        assert t.heater_duty_cycle == 0


def test_heating_stops_when_max_temp_is_exceeded() -> None:
    experiment = "test_heating_stops_when_max_temp_is_exceeded"
    with Thermostat(
        unit=unit,
        experiment=experiment,
        target_temperature=25,
    ) as t:
        # monkey patch the driver
        setattr(
            t.heating_pcb_tmp_driver,
            "get_temperature",
            lambda *args: t.MAX_TEMP_TO_DISABLE_HEATING + 0.1,
        )
        t._update_heater(50)
        assert t.heater_duty_cycle == 50
        t.read_external_temperature()

        assert t.heater_duty_cycle == 0


@pytest.mark.parametrize(
    "fault", ["volume", "sensor", "invalid_sample", "model", "invalid_estimate", "control"]
)
def test_failed_inference_discards_heater_request(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor import bioreactor

    def fail(*args: object) -> float:
        raise ValueError("inference failed")

    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)
    with TemperatureAutomationJob(unit=unit, experiment="failed-inference") as job:
        job.update_heater(40)
        writes: list[float] = []
        change_duty_cycle = job.pwm.change_duty_cycle

        def record_power(duty_cycle: float) -> None:
            writes.append(duty_cycle)
            change_duty_cycle(duty_cycle)

        def fail_control() -> None:
            job.update_heater(60)
            raise ValueError("controller failed after requesting heat")

        monkeypatch.setattr(job.pwm, "change_duty_cycle", record_power)
        monkeypatch.setattr(job, "read_external_temperature", lambda: 25.0)
        with monkeypatch.context() as patch:
            if fault == "volume":
                patch.setattr(bioreactor, "get_bioreactor_value", fail)
            elif fault == "sensor":
                patch.setattr(job, "read_external_temperature", fail)
            elif fault == "invalid_sample":
                patch.setattr(job, "read_external_temperature", lambda: float("nan"))
            elif fault in ("model", "invalid_estimate"):
                estimate = fail if fault == "model" else lambda _: float("inf")
                patch.setattr(job, "approximate_temperature_20_1_0", estimate)
                patch.setattr(job, "approximate_temperature_20_2_0", estimate)
            else:
                patch.setattr(job, "execute", fail_control)
            job.infer_temperature()

        job.set_state(job.SLEEPING)
        job.set_state(job.READY)
        assert writes and all(power == 0 for power in writes)
        assert job.heater_duty_cycle == job.pwm.duty_cycle == 0

        def request_heat() -> None:
            job.update_heater(20)

        monkeypatch.setattr(job, "execute", request_heat)
        job.infer_temperature()
        assert job.heater_duty_cycle == job.pwm.duty_cycle == 20


def test_child_cant_update_heater_when_locked() -> None:
    experiment = "test_child_cant_update_heater_when_locked"
    with OnlyRecordTemperature(
        unit=unit,
        experiment=experiment,
    ) as t:
        assert t.update_heater(50)

        with t.pwm.lock_temporarily():
            assert not t.update_heater(50)
            assert not t.update_heater(50)

        assert t.update_heater(50)


@pytest.mark.parametrize("disconnect_job", [False, True], ids=["pwm-cleanup", "job-disconnected"])
def test_update_heater_ignores_pwm_cleanup_race(
    monkeypatch: pytest.MonkeyPatch, disconnect_job: bool
) -> None:
    with OnlyRecordTemperature(unit=unit, experiment="test_update_heater_ignores_pwm_cleanup_race") as job:
        assert job.update_heater(20.0)
        pwm = job.pwm
        change_duty_cycle = pwm.change_duty_cycle

        def close_before_write(duty_cycle: float) -> None:
            monkeypatch.setattr(pwm, "change_duty_cycle", change_duty_cycle)
            if disconnect_job:
                job.clean_up()
            else:
                pwm.clean_up()
            change_duty_cycle(duty_cycle)

        monkeypatch.setattr(pwm, "change_duty_cycle", close_before_write)
        assert job.update_heater(30.0) is False
        assert job.heater_duty_cycle == pwm.duty_cycle == 0.0


def test_heater_reports_applied_power_when_pwm_telemetry_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_telemetry() -> None:
        raise RuntimeError("PWM telemetry unavailable")

    with OnlyRecordTemperature(unit=unit, experiment="test_heater_reports_applied_power") as job:
        with monkeypatch.context() as patch:
            patch.setattr(job.pwm, "_serialize", fail_telemetry)
            with pytest.raises(RuntimeError, match="PWM telemetry unavailable"):
                job.update_heater(30.0)

        assert job.heater_duty_cycle == job.pwm.duty_cycle == 30.0


def test_temperature_timer_execution_waits_until_subclass_init_finishes(monkeypatch) -> None:
    from pioreactor.utils.timing import current_utc_datetime

    execution_observed_subclass_state = []

    class ImmediatelyRunningTimer:
        def __init__(
            self,
            interval: float,
            function,
            job_name: str | None = None,
            run_immediately: bool = False,
            run_after: float | None = None,
            logger=None,
            args=(),
            kwargs=None,
        ) -> None:
            self.interval = interval
            self.function = function
            self.run_immediately = run_immediately
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            if self.run_immediately:
                self.function(*self.args, **self.kwargs)
            return self

        def pause(self) -> None:
            pass

        def unpause(self) -> None:
            pass

        def cancel(self, timeout: float | None = None) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    def infer_temperature(self: TemperatureAutomationJob) -> None:
        self._set_latest_temperature(structs.Temperature(temperature=30, timestamp=current_utc_datetime()))

    monkeypatch.setattr(
        "pioreactor.background_jobs.temperature_automation.RepeatedTimer",
        ImmediatelyRunningTimer,
    )
    monkeypatch.setattr(TemperatureAutomationJob, "infer_temperature", infer_temperature)

    class StartupProbe(TemperatureAutomationJob):
        automation_name = "_test_temperature_timer_startup_probe"

        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.subclass_field = True

        def execute(self):
            execution_observed_subclass_state.append(hasattr(self, "subclass_field"))
            return None

    with StartupProbe(
        unit=unit, experiment="test_temperature_timer_execution_waits_until_subclass_init_finishes"
    ):
        pass

    assert execution_observed_subclass_state
    assert all(execution_observed_subclass_state)


def test_setting_pid_control_after_startup_will_start_some_heating() -> None:
    # this test tries to replicate what a user does in the UI
    experiment = "test_setting_pid_control_after_startup_will_start_some_heating"
    with Thermostat(unit=unit, experiment=experiment, target_temperature=35) as t:
        assert t.state == "ready"
        assert t.heater_duty_cycle > 0


def test_setting_heat_is_turned_off_when_paused() -> None:
    # this test tries to replicate what a user does in the UI
    experiment = "test_setting_pid_control_after_startup_will_start_some_heating"
    with Thermostat(unit=unit, experiment=experiment, target_temperature=35) as t:
        assert t.state == t.READY
        assert t.heater_duty_cycle > 0

        t.set_state(t.SLEEPING)

        assert t.state == t.SLEEPING
        assert t.heater_duty_cycle == 0


def test_inference_leaves_heater_off_when_temperature_automation_sleeps(monkeypatch) -> None:
    experiment = "test_inference_leaves_heater_off_when_temperature_automation_sleeps"
    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)

    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)

        def sleep_during_temperature_reading() -> float:
            t.set_state(t.SLEEPING)
            return 25.0

        monkeypatch.setattr(t, "read_external_temperature", sleep_during_temperature_reading)

        t.infer_temperature()

        assert t.state == t.SLEEPING
        assert t.heater_duty_cycle == 0


def test_inference_restores_heater_while_temperature_automation_is_ready(monkeypatch) -> None:
    experiment = "test_inference_restores_heater_while_temperature_automation_is_ready"
    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)

    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)
        monkeypatch.setattr(t, "read_external_temperature", lambda: 25.0)

        t.infer_temperature()

        assert t.state == t.READY
        assert t.heater_duty_cycle == 30


def test_heating_disabled_during_inference_stays_off_after_inference(monkeypatch) -> None:
    experiment = "test_heating_disabled_during_inference_stays_off_after_inference"
    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)

    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)
        setattr(
            t.heating_pcb_tmp_driver,
            "get_temperature",
            lambda *args: t.MAX_TEMP_TO_DISABLE_HEATING + 0.1,
        )

        t.infer_temperature()

        assert t.state == t.READY
        assert t.heater_duty_cycle == 0


def test_heating_reduced_during_inference_stays_reduced_after_inference(monkeypatch) -> None:
    experiment = "test_heating_reduced_during_inference_stays_reduced_after_inference"
    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)

    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)
        setattr(
            t.heating_pcb_tmp_driver,
            "get_temperature",
            lambda *args: t.MAX_TEMP_TO_REDUCE_HEATING + 0.1,
        )

        t.infer_temperature()

        assert t.state == t.READY
        # reduced once per inference, not once per temperature sample.
        assert t.heater_duty_cycle == 27


def test_heater_update_during_inference_is_applied_after_inference(monkeypatch) -> None:
    experiment = "test_heater_update_during_inference_is_applied_after_inference"
    monkeypatch.setattr("pioreactor.background_jobs.temperature_automation.sleep", lambda _: None)

    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)
        heater_during_inference = []

        def update_heater_during_temperature_reading() -> float:
            assert t.update_heater(40)
            heater_during_inference.append(t.heater_duty_cycle)
            return 25.0

        monkeypatch.setattr(t, "read_external_temperature", update_heater_during_temperature_reading)

        t.infer_temperature()

        assert heater_during_inference and all(dc == 0 for dc in heater_during_inference)
        assert t.heater_duty_cycle == 40


def test_heater_resumes_requested_power_after_pause() -> None:
    experiment = "test_heater_resumes_requested_power_after_pause"
    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t._update_heater(30)

        t.set_state(t.SLEEPING)
        assert t.heater_duty_cycle == 0

        t.set_state(t.READY)
        assert t.heater_duty_cycle == 30


def test_heater_update_while_paused_is_applied_on_resume() -> None:
    experiment = "test_heater_update_while_paused_is_applied_on_resume"
    with TemperatureAutomationJob(unit=unit, experiment=experiment) as t:
        t.set_state(t.SLEEPING)
        assert t.update_heater(20)
        assert t.heater_duty_cycle == 0

        t.set_state(t.READY)
        assert t.heater_duty_cycle == 20


def test_duty_cycle_is_published_and_not_settable() -> None:
    experiment = "test_duty_cycle_is_published_and_not_settable"
    topic = f"pioreactor/{unit}/{experiment}/temperature_automation/heater_duty_cycle"
    published: list[float] = []
    with OnlyRecordTemperature(unit=unit, experiment=experiment) as job:
        with pubsub.subscribe_and_callback(
            lambda msg: published.append(float(msg.payload)), topic, allow_retained=False
        ):
            assert job.update_heater(37.0)
            assert wait_for(lambda: 37.0 in published)

        with pubsub.collect_all_logs_of_level("WARNING", unit, experiment) as warnings:
            pubsub.publish(f"{topic}/set", 10)
            assert wait_for(lambda: any("heater_duty_cycle" in warning["message"] for warning in warnings))

        assert job.heater_duty_cycle == job.pwm.duty_cycle == 37.0


def test_coprime() -> None:
    # seconds in read_external_temperature_timer should be coprime to seconds in publish_temperature_timer
    # so that they don't collide often
    from math import gcd as bltin_gcd

    def coprime2(a, b):
        return bltin_gcd(a, b) == 1

    experiment = "test_coprime"
    with Thermostat(unit=unit, experiment=experiment, target_temperature=30) as tc:
        assert coprime2(
            tc.read_external_temperature_timer.interval,
            tc.publish_temperature_timer.interval,
        )


def test_using_external_thermocouple() -> None:
    from pioreactor.automations.temperature.base import TemperatureAutomationJob
    from pioreactor.utils.timing import current_utc_datetime

    class MySuperSimpleAutomation(TemperatureAutomationJob):
        automation_name = "_test_my_super_simple_automation"

        def execute(self):
            self.latest_value_arrived = self.latest_temperature
            return

    experiment = "test_using_external_thermocouple"
    with MySuperSimpleAutomation(
        unit=unit,
        experiment=experiment,
        using_third_party_thermocouple=True,
    ) as tc:
        assert tc.automation_name == "_test_my_super_simple_automation"

        # start publishing from our external temperature
        tc._set_latest_temperature(structs.Temperature(temperature=38, timestamp=current_utc_datetime()))

        assert tc.latest_value_arrived == 38
