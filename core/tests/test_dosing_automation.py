# -*- coding: utf-8 -*-
import time
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from queue import Queue
from threading import Event
from threading import RLock
from types import SimpleNamespace
from typing import Any
from typing import Callable
from typing import cast

import pytest
from click.testing import CliRunner
from msgspec.json import decode
from msgspec.json import encode
from pioreactor import bioreactor
from pioreactor import exc
from pioreactor import pubsub
from pioreactor import pump_registry
from pioreactor import structs
from pioreactor.actions.pump import add_media
from pioreactor.automations import events
from pioreactor.automations.dosing.chemostat import Chemostat
from pioreactor.automations.dosing.fed_batch import FedBatch
from pioreactor.automations.dosing.pid_morbidostat import PIDMorbidostat
from pioreactor.automations.dosing.silent import Silent
from pioreactor.automations.dosing.turbidostat import Turbidostat
from pioreactor.background_jobs.dosing_automation import DosingAutomationJob
from pioreactor.background_jobs.dosing_automation import start_dosing_automation
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.config import temporary_config_changes
from pioreactor.types import MQTTMessage
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils import SummableDict
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.whoami import get_unit_name
from tests.utils import assert_no_retained_message
from tests.utils import dosing_events_to_bioreactor_projector
from tests.utils import FakeMQTTClient
from tests.utils import install_pumps
from tests.utils import installed_pump_pin
from tests.utils import TEST_PUMPS
from tests.utils import wait_for
from tests.utils import wait_for_broker


pytestmark = pytest.mark.usefixtures("installed_pumps")


def close(x: float, y: float) -> bool:
    return abs(x - y) < 1e-9


unit = get_unit_name()


def wait_for_automation_idle(job: DosingAutomationJob) -> None:
    # Let the MQTT callback finish scheduling any work before checking the runner.
    wait_for_broker(job.sub_client)
    assert wait_for(lambda: job._automation_runner is None)


def cancel_run_thread(job: Any) -> None:
    run_thread = getattr(job, "run_thread", None)
    if isinstance(run_thread, RepeatedTimer):
        run_thread.cancel()


def publish_turbidostat_observations(
    *,
    experiment: str,
    raw_od: float,
    normalized_od: float,
    od_fused: float | None = None,
    growth_rate: float = 0.01,
    channel: str = "2",
    angle: str = "45",
) -> None:
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/od_reading/ods",
        encode(
            structs.ODReadings(
                timestamp=current_utc_datetime(),
                ods={
                    channel: structs.RawODReading(
                        ir_led_intensity=80.0,
                        timestamp=current_utc_datetime(),
                        angle=angle,
                        od=raw_od,
                        channel=channel,
                    )
                },
            )
        ),
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=growth_rate, timestamp=current_utc_datetime())),
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=normalized_od, timestamp=current_utc_datetime())),
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/od_reading/od_fused",
        encode(
            structs.ODFused(
                od_fused=normalized_od if od_fused is None else od_fused,
                timestamp=current_utc_datetime(),
            )
        ),
    )


@pytest.fixture
def fast_dosing_timers(monkeypatch):
    def make_short_pause(seconds: float) -> Callable[[], float]:
        def _pause() -> float:
            time.sleep(seconds)
            return seconds

        return _pause

    monkeypatch.setattr(
        "pioreactor.background_jobs.dosing_automation.briefer_pause",
        make_short_pause(0.01),
    )
    monkeypatch.setattr(
        "pioreactor.background_jobs.dosing_automation.pause_between_subdoses",
        make_short_pause(0.01),
    )


def set_active_pump_calibrations(ml_per_second: float) -> None:
    cal = structs.SimplePeristalticPumpCalibration(
        calibration_name=f"fast_dosing_test_calibration_{ml_per_second:g}ml_s",
        curve_data_=structs.PolyFitCoefficients(coefficients=[ml_per_second, 0.0]),
        recorded_data={"x": [], "y": []},
        dc=60,
        hz=100,
        created_at=datetime(2010, 1, 1, tzinfo=timezone.utc),
        voltage=-1.0,
        calibrated_on_pioreactor_unit=unit,
    )
    cal.set_as_active_calibration_for_device("media_pump")
    cal.set_as_active_calibration_for_device("alt_media_pump")
    cal.set_as_active_calibration_for_device("waste_pump")


def setup_function() -> None:
    # Pump timing is covered in test_pumps.py; dosing tests only need realistic pump results.
    # Doses above 0.5 mL still take long enough to publish progress events.
    set_active_pump_calibrations(ml_per_second=10.0)


@pytest.fixture
def fastest_pumps() -> None:
    """Skip pump progress events. Only for tests that look at completed doses."""
    set_active_pump_calibrations(ml_per_second=100.0)


def test_waste_exchanging_automations_require_a_waste_pump() -> None:
    install_pumps([pump for pump in TEST_PUMPS if pump.role != "waste"])

    with pytest.raises(exc.CalibrationError, match="No installed pump assigned to `waste_pump`"):
        Chemostat(
            exchange_volume_ml=0.25,
            duration=60,
            unit=unit,
            experiment="test_chemostat_requires_a_waste_pump",
        )

    with pytest.raises(exc.CalibrationError, match="No installed pump assigned to `waste_pump`"):
        Turbidostat(
            exchange_volume_ml=0.25,
            target_biomass=1.0,
            biomass_signal="normalized_od",
            unit=unit,
            experiment="test_turbidostat_requires_a_waste_pump",
        )

    with pytest.raises(exc.CalibrationError, match="No installed pump assigned to `waste_pump`"):
        PIDMorbidostat(
            target_normalized_od=1.0,
            target_growth_rate=0.09,
            duration=60,
            unit=unit,
            experiment="test_pid_morbidostat_requires_a_waste_pump",
        )


def test_silent_automation_updates_cached_readings_without_dosing() -> None:
    experiment = "test_silent_automation"
    with Silent(exchange_volume_ml=None, duration=60, unit=unit, experiment=experiment) as algo:
        wait_for_broker(algo.sub_client)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.05,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.0, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 1.0)
        assert algo.run() is None
        assert algo.latest_normalized_od == 1.0
        assert algo.latest_growth_rate == 0.01
        assert algo.latest_od == {"2": 0.05}

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.06,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.02, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 1.1)
        assert algo.run() is None
        assert algo.latest_normalized_od == 1.1
        assert algo.previous_normalized_od == 1.0

        assert algo.latest_growth_rate == 0.02
        assert algo.previous_growth_rate == 0.01

        assert algo.latest_od == {"2": 0.06}
        assert algo.previous_od == {"2": 0.05}


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_turbidostat_doses_when_normalized_od_reaches_or_exceeds_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = "test_turbidostat_automation"
    target_biomass = 1.0
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    with Turbidostat(
        target_biomass=target_biomass,
        biomass_signal="normalized_od",
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        wait_for_broker(algo.sub_client)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.05,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.98, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.98)

        previous_event = algo.latest_event
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.06,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.0, timestamp=current_utc_datetime())),
        )
        assert wait_for(
            lambda: isinstance(algo.latest_event, events.DilutionEvent)
            and algo.latest_event is not previous_event,
            timeout=5.0,
        )

        previous_event = algo.latest_event
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.065,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.01, timestamp=current_utc_datetime())),
        )
        assert wait_for(
            lambda: isinstance(algo.latest_event, events.DilutionEvent)
            and algo.latest_event is not previous_event,
            timeout=5.0,
        )

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.04,
                            channel="2",
                        )
                    },
                )
            ),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.01, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.99, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.99 and algo.latest_event is None)


@pytest.mark.parametrize(
    ("biomass_signal", "below_threshold", "at_threshold", "above_threshold"),
    [
        ("normalized_od", 0.999, 1.0, 1.001),
        ("od", 0.099, 0.1, 0.101),
        ("od_fused", 0.499, 0.5, 0.501),
    ],
)
def test_turbidostat_triggers_at_threshold_boundary_for_biomass_signal(
    monkeypatch,
    biomass_signal: str,
    below_threshold: float,
    at_threshold: float,
    above_threshold: float,
) -> None:
    experiment = f"test_turbidostat_triggers_at_threshold_boundary_{biomass_signal}"
    target_biomass = at_threshold

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    with Turbidostat(
        target_biomass=target_biomass,
        biomass_signal=biomass_signal,
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=below_threshold,
            normalized_od=below_threshold,
            od_fused=below_threshold,
        )
        assert wait_for(lambda: algo._latest_run_at is not None)
        assert not isinstance(algo.latest_event, events.DilutionEvent)

        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=at_threshold,
            normalized_od=at_threshold,
            od_fused=at_threshold,
        )
        assert wait_for(lambda: isinstance(algo.latest_event, events.DilutionEvent), timeout=5.0)
        at_threshold_event = algo.latest_event
        assert isinstance(at_threshold_event, events.DilutionEvent)
        assert at_threshold_event.data is not None
        assert at_threshold_event.data["latest_biomass"] == at_threshold
        assert at_threshold_event.data["target_biomass"] == target_biomass
        assert at_threshold_event.data["resolved_biomass_signal"] == biomass_signal
        assert at_threshold_event.data["exchange_volume_ml"] == 0.25

        previous_event = algo.latest_event
        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=above_threshold,
            normalized_od=above_threshold,
            od_fused=above_threshold,
        )
        assert wait_for(
            lambda: isinstance(algo.latest_event, events.DilutionEvent)
            and algo.latest_event is not previous_event,
            timeout=5.0,
        )
        above_threshold_event = algo.latest_event
        assert isinstance(above_threshold_event, events.DilutionEvent)
        assert above_threshold_event.data is not None
        assert above_threshold_event.data["latest_biomass"] == above_threshold


def test_turbidostat_runs_when_selected_biomass_signal_updates(monkeypatch) -> None:
    experiment = "test_turbidostat_runs_when_selected_biomass_signal_updates"

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        # Use the subscribing connection so this observation follows its SUBSCRIBE packets.
        algo.sub_client.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
            qos=1,
        )

        assert wait_for(lambda: isinstance(algo.latest_event, events.DilutionEvent), timeout=5.0)


def test_turbidostat_ignores_unselected_biomass_signal_updates(monkeypatch) -> None:
    experiment = "test_turbidostat_ignores_unselected_biomass_signal_updates"
    doses: list[dict[str, float]] = []

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/od_fused",
            encode(structs.ODFused(od_fused=2.0, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=2.0,
                            channel="2",
                        )
                    },
                )
            ),
        )

        assert wait_for(lambda: algo.latest_od_fused == 2.0 and algo.latest_od == {"2": 2.0})
        wait_for_automation_idle(algo)
        assert doses == []
        assert algo.latest_event is None

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: len(doses) == 1, timeout=5.0)


def test_turbidostat_switches_selected_biomass_signal_over_mqtt(monkeypatch) -> None:
    experiment = "test_turbidostat_switches_selected_biomass_signal_over_mqtt"
    doses: list[dict[str, float]] = []

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/biomass_signal/set", "od_fused")
        assert wait_for(lambda: algo.resolved_biomass_signal == "od_fused", timeout=5.0)

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.2, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 1.2)
        wait_for_automation_idle(algo)
        assert doses == []

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/od_fused",
            encode(structs.ODFused(od_fused=1.2, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: len(doses) == 1, timeout=5.0)
        assert wait_for(lambda: isinstance(algo.latest_event, events.DilutionEvent), timeout=5.0)
        event = algo.latest_event
        assert isinstance(event, events.DilutionEvent)
        assert event.data is not None
        assert event.data["resolved_biomass_signal"] == "od_fused"


def test_turbidostat_empty_selected_biomass_payload_does_not_trigger(monkeypatch) -> None:
    experiment = "test_turbidostat_empty_selected_biomass_payload_does_not_trigger"
    doses: list[dict[str, float]] = []

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.9, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo._latest_run_at is not None)
        first_run = algo._latest_run_at

        pubsub.publish(f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered", None, qos=1)
        wait_for_automation_idle(algo)
        assert algo._latest_run_at is first_run
        assert doses == []
        assert algo.latest_event is None


def test_turbidostat_coalesces_rapid_updates_while_dosing(monkeypatch) -> None:
    experiment = "test_turbidostat_coalesces_rapid_updates_while_dosing"
    doses: list[dict[str, float]] = []
    first_dose_started = Event()
    release_dose = Event()

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    def fake_execute_io_action(**kwargs: float) -> dict[str, float]:
        doses.append(kwargs)
        first_dose_started.set()
        assert release_dose.wait(timeout=5.0)
        return {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]}

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(algo, "execute_io_action", fake_execute_io_action)

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
        )
        assert first_dose_started.wait(timeout=5.0)

        for value in (1.2, 1.3, 1.4):
            pubsub.publish(
                f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
                encode(structs.ODFiltered(od_filtered=value, timestamp=current_utc_datetime())),
            )

        try:
            assert wait_for(lambda: algo.latest_normalized_od == 1.4)
            wait_for_broker(algo.sub_client)
            assert len(doses) == 1
        finally:
            release_dose.set()

        wait_for_automation_idle(algo)
        assert len(doses) == 2
        assert isinstance(algo.latest_event, events.DilutionEvent)


def test_turbidostat_biomass_update_while_sleeping_does_not_dose_until_fresh_ready_update(
    monkeypatch,
) -> None:
    experiment = "test_turbidostat_biomass_update_while_sleeping_does_not_dose_until_fresh_ready_update"
    doses: list[dict[str, float]] = []

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        algo.set_state(algo.SLEEPING)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 1.1)
        wait_for_automation_idle(algo)
        assert doses == []
        assert algo.latest_event is None

        algo.set_state(algo.READY)
        wait_for_automation_idle(algo)
        assert doses == []

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=1.2, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: len(doses) == 1, timeout=5.0)
        assert wait_for(lambda: isinstance(algo.latest_event, events.DilutionEvent), timeout=5.0)


def test_turbidostat_waits_for_settling_time_before_retriggering(monkeypatch) -> None:
    experiment = "test_turbidostat_waits_for_settling_time_before_retriggering"
    doses: list[dict[str, float]] = []

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 5.0)

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        monkeypatch.setattr(
            algo,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=0.2,
            normalized_od=1.1,
            od_fused=0.2,
        )
        assert wait_for(lambda: isinstance(algo.latest_event, events.DilutionEvent))
        assert len(doses) == 1

        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=0.21,
            normalized_od=1.2,
            od_fused=0.21,
        )
        assert wait_for(lambda: algo.latest_normalized_od == 1.2)
        wait_for_automation_idle(algo)
        assert len(doses) == 1

        algo._settling_until = current_utc_datetime() - timedelta(seconds=1)
        publish_turbidostat_observations(
            experiment=experiment,
            raw_od=0.22,
            normalized_od=1.3,
            od_fused=0.22,
        )
        assert wait_for(lambda: len(doses) == 2, timeout=5.0)


def test_turbidostat_ignores_retained_biomass_signal(monkeypatch) -> None:
    experiment = "test_turbidostat_ignores_retained_biomass_signal"

    monkeypatch.setattr("pioreactor.background_jobs.base.get_running_pio_job_id", lambda _: None)

    topic = f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered"
    pubsub.publish(topic, None, retain=True)
    pubsub.publish(
        topic,
        encode(structs.ODFiltered(od_filtered=1.1, timestamp=current_utc_datetime())),
        retain=True,
    )

    with Turbidostat(
        target_biomass=1.0,
        biomass_signal="normalized_od",
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
    ) as algo:
        assert wait_for(lambda: algo.latest_normalized_od == 1.1)
        wait_for_automation_idle(algo)
        assert algo.latest_event is None

    pubsub.publish(topic, None, retain=True)


def test_rejects_invalid_biomass_signal_in_turbidostat() -> None:
    experiment = "test_rejects_invalid_biomass_signal_in_turbidostat"

    with pytest.raises(ValueError):
        with Turbidostat(
            target_biomass=0.5,
            biomass_signal="garbage",
            duration=60,
            exchange_volume_ml=0.25,
            unit=unit,
            experiment=experiment,
            skip_first_run=True,
        ):
            pass


def test_turbidostat_uses_config_default_biomass_signal() -> None:
    experiment = "test_turbidostat_uses_config_default_biomass_signal"
    with temporary_config_change(config, "dosing_automation.turbidostat", "biomass_signal", "od"):
        with Turbidostat(
            target_biomass=0.5,
            duration=60,
            exchange_volume_ml=0.25,
            unit=unit,
            experiment=experiment,
            skip_first_run=True,
        ) as algo:
            assert algo.biomass_signal == "od"


@pytest.mark.parametrize(
    ("biomass_signal", "has_estimator", "has_calibration", "resolved_signal"),
    [
        ("od_fused", False, False, "od_fused"),
        ("normalized_od", False, False, "normalized_od"),
        ("od", False, False, "od"),
        ("auto", True, False, "od_fused"),
        ("auto", False, False, "normalized_od"),
        ("auto", False, True, "od"),
    ],
)
def test_turbidostat_multiple_channel_warning_only_for_single_channel_od(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    biomass_signal: str,
    has_estimator: bool,
    has_calibration: bool,
    resolved_signal: str,
) -> None:
    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_estimator",
        lambda device: object() if has_estimator else None,
    )
    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_calibration",
        lambda device: object() if has_calibration else None,
    )

    with temporary_config_changes(
        config,
        [("od_config.photodiode_channel", channel, "90") for channel in ("2", "3", "4")],
    ):
        with Turbidostat(
            target_biomass=0.5,
            biomass_signal=biomass_signal,
            exchange_volume_ml=0.25,
            unit=unit,
            experiment="test_turbidostat_multiple_channel_warning",
            skip_first_run=True,
        ) as algo:
            assert algo.resolved_biomass_signal == resolved_signal
            algo._latest_od = {"2": 0.1}
            algo._latest_normalized_od = 0.1
            algo._latest_od_fused = 0.1
            algo.latest_od_at = current_utc_datetime()
            algo.latest_normalized_od_at = current_utc_datetime()
            algo.latest_od_fused_at = current_utc_datetime()
            assert algo.execute() is None

    warnings = [message for message in caplog.messages if "Multiple OD signal channels" in message]
    assert len(warnings) == (1 if resolved_signal == "od" else 0)
    if warnings:
        assert "Using channel 2." in warnings[0]


def test_turbidostat_auto_prefers_active_od_fused_estimator(monkeypatch) -> None:
    experiment = "test_turbidostat_auto_prefers_active_od_fused_estimator"

    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_estimator",
        lambda device: object(),
    )
    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_calibration",
        lambda device: object(),
    )

    with Turbidostat(
        target_biomass=0.5,
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        assert algo.biomass_signal == "od_fused"
        assert algo.resolved_biomass_signal == "od_fused"


def test_turbidostat_auto_uses_active_od_calibration_without_estimator(monkeypatch) -> None:
    experiment = "test_turbidostat_auto_uses_active_od_calibration_without_estimator"

    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_estimator",
        lambda device: None,
    )
    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_calibration",
        lambda device: object(),
    )

    with Turbidostat(
        target_biomass=0.5,
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        assert algo.biomass_signal == "od"
        assert algo.resolved_biomass_signal == "od"


def test_turbidostat_auto_falls_back_to_normalized_od_without_active_models(monkeypatch) -> None:
    experiment = "test_turbidostat_auto_falls_back_to_normalized_od_without_active_models"

    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_estimator",
        lambda device: None,
    )
    monkeypatch.setattr(
        "pioreactor.automations.dosing.turbidostat.load_active_calibration",
        lambda device: None,
    )

    with Turbidostat(
        target_biomass=0.5,
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        assert algo.biomass_signal == "normalized_od"
        assert algo.resolved_biomass_signal == "normalized_od"


def test_turbidostat_allows_target_biomass_changes() -> None:
    experiment = "test_cant_change_target_in_turbidostat"

    with Turbidostat(
        target_biomass=0.5,
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        assert algo.target_biomass == 0.5

        algo.set_target_biomass(2.0)

        assert algo.target_biomass == 2.0


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_turbidostat_doses_when_raw_od_reaches_or_exceeds_target(monkeypatch: pytest.MonkeyPatch) -> None:
    experiment = "test_turbidostat_targeting_od"
    monkeypatch.setattr("pioreactor.automations.dosing.turbidostat.SETTLING_TIME_SECONDS", 0)

    target_biomass = 0.2
    with Turbidostat(
        target_biomass=target_biomass,
        biomass_signal="od",
        duration=60,
        exchange_volume_ml=0.25,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    ) as algo:
        wait_for_broker(algo.sub_client)
        assert algo.target_biomass == target_biomass
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.05,
                            channel="2",
                        )
                    },
                )
            ),
        )
        assert wait_for(lambda: algo.latest_od == {"2": 0.05})

        previous_event = algo.latest_event
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.250,
                            channel="2",
                        )
                    },
                )
            ),
        )
        assert wait_for(
            lambda: isinstance(algo.latest_event, events.DilutionEvent)
            and algo.latest_event is not previous_event,
            timeout=5.0,
        )

        previous_event = algo.latest_event
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.500,
                            channel="2",
                        )
                    },
                )
            ),
        )
        assert wait_for(
            lambda: isinstance(algo.latest_event, events.DilutionEvent)
            and algo.latest_event is not previous_event,
            timeout=5.0,
        )

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/od_reading/ods",
            encode(
                structs.ODReadings(
                    timestamp=current_utc_datetime(),
                    ods={
                        "2": structs.RawODReading(
                            ir_led_intensity=80.0,
                            timestamp=current_utc_datetime(),
                            angle="45",
                            od=0.100,
                            channel="2",
                        )
                    },
                )
            ),
        )
        assert wait_for(lambda: algo.latest_od == {"2": 0.1} and algo.latest_event is None)


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers", "fastest_pumps")
def test_pid_morbidostat_adds_alt_media_when_od_is_near_target_and_growth_rate_is_low() -> None:
    experiment = "test_pid_morbidostat_automation"
    target_growth_rate = 0.09
    with PIDMorbidostat(
        target_normalized_od=1.0,
        target_growth_rate=target_growth_rate,
        duration=60,
        skip_first_run=True,
        unit=unit,
        experiment=experiment,
    ) as algo:
        wait_for_broker(algo.sub_client)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.5, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.5 and algo.latest_growth_rate == 0.08)
        assert isinstance(algo.run(), events.NoEvent)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.95, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.95 and algo.latest_growth_rate == 0.08)
        assert isinstance(algo.run(), events.AddAltMediaEvent)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.07, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.95, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.95 and algo.latest_growth_rate == 0.07)
        assert isinstance(algo.run(), events.AddAltMediaEvent)
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.065, timestamp=current_utc_datetime())),
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.95, timestamp=current_utc_datetime())),
        )
        assert wait_for(lambda: algo.latest_normalized_od == 0.95 and algo.latest_growth_rate == 0.065)
        assert isinstance(algo.run(), events.AddAltMediaEvent)


def test_pid_morbidostat_updates_target_growth_rate_over_mqtt() -> None:
    experiment = "test_changing_morbidostat_parameters_over_mqtt"
    target_growth_rate = 0.05
    algo = PIDMorbidostat(
        target_growth_rate=target_growth_rate,
        target_normalized_od=1.0,
        duration=60,
        unit=unit,
        experiment=experiment,
    )
    assert algo.target_growth_rate == target_growth_rate
    wait_for_broker(algo.sub_client)
    new_target = 0.07
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/dosing_automation/target_growth_rate/set",
        new_target,
    )
    assert wait_for(lambda: algo.target_growth_rate == new_target and algo.pid.setpoint == new_target)
    algo.clean_up()


def test_turbidostat_updates_exchange_volume_and_target_biomass_over_mqtt() -> None:
    experiment = "test_changing_turbidostat_params_over_mqtt"
    og_volume = 0.5
    og_target_biomass = 1.0
    algo = Turbidostat(
        exchange_volume_ml=og_volume,
        target_biomass=og_target_biomass,
        biomass_signal="normalized_od",
        duration=60,
        unit=unit,
        experiment=experiment,
        skip_first_run=True,
    )
    assert algo.exchange_volume_ml == og_volume
    wait_for_broker(algo.sub_client)

    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=0.05, timestamp=current_utc_datetime())),
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=1.0, timestamp=current_utc_datetime())),
    )
    assert wait_for(lambda: algo.latest_normalized_od == 1.0 and algo.latest_growth_rate == 0.05)
    algo.run()

    pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/exchange_volume_ml/set", 1.0)
    assert wait_for(lambda: algo.exchange_volume_ml == 1.0)

    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=0.05, timestamp=current_utc_datetime())),
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=1.0, timestamp=current_utc_datetime())),
    )
    algo.run()

    assert algo.exchange_volume_ml == 1.0

    new_target_biomass = 1.5
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/dosing_automation/target_biomass/set",
        new_target_biomass,
    )
    assert wait_for(lambda: algo.target_biomass == new_target_biomass)
    algo.clean_up()


def test_changing_parameters_over_mqtt_with_unknown_parameter() -> None:
    experiment = "test_changing_parameters_over_mqtt_with_unknown_parameter"
    with pubsub.collect_all_logs_of_level("DEBUG", unit, experiment) as bucket:
        with DosingAutomationJob(
            target_growth_rate=0.05,
            target_od=1.0,
            duration=60,
            unit=unit,
            experiment=experiment,
        ) as job:
            wait_for_broker(job.sub_client)
            pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/garbage/set", 0.07)
            assert wait_for(lambda: any("Unable to set `garbage`" in log["message"] for log in bucket))
            assert not hasattr(job, "garbage")


def test_run_returns_no_event_when_latest_required_reading_is_stale() -> None:
    experiment = "test_old_readings_will_not_execute_io"
    with DosingAutomationJob(
        target_growth_rate=0.05,
        target_od=1.0,
        duration=60,
        unit=unit,
        experiment=experiment,
    ) as algo:
        algo._latest_growth_rate = 1
        algo._latest_normalized_od = 1

        algo.latest_normalized_od_at = current_utc_datetime() - timedelta(minutes=10)
        algo.latest_growth_rate_at = current_utc_datetime() - timedelta(minutes=4)

        assert algo.most_stale_time == algo.latest_normalized_od_at

        assert isinstance(algo.run(), events.NoEvent)


@pytest.mark.parametrize(
    ("age", "expect_stale"),
    [
        (timedelta(minutes=1), False),
        (timedelta(minutes=10), True),
        (timedelta(days=1, minutes=1), True),
    ],
)
def test_latest_readings_reject_stale_timestamps(age: timedelta, expect_stale: bool) -> None:
    job = DosingAutomationJob.__new__(DosingAutomationJob)
    job._latest_growth_rate = 0.1
    job._latest_normalized_od = 1.0
    job._latest_od = {"2": 0.05}
    job._latest_od_fused = 1.1

    reading_at = current_utc_datetime() - age
    job.latest_growth_rate_at = reading_at
    job.latest_normalized_od_at = reading_at
    job.latest_od_at = reading_at
    job.latest_od_fused_at = reading_at

    if expect_stale:
        with pytest.raises(exc.JobRequiredError, match="too stale"):
            job.latest_growth_rate
        with pytest.raises(exc.JobRequiredError, match="too stale"):
            job.latest_normalized_od
        with pytest.raises(exc.JobRequiredError, match="too stale"):
            job.latest_od
        with pytest.raises(exc.JobRequiredError, match="too stale"):
            job.latest_od_fused
    else:
        assert job.latest_growth_rate == 0.1
        assert job.latest_normalized_od == 1.0
        assert job.latest_od == {"2": 0.05}
        assert job.latest_od_fused == 1.1


@pytest.mark.parametrize(
    ("property_name", "message"),
    [
        ("latest_growth_rate", "growth_rate"),
        ("latest_normalized_od", "od_filtered"),
        ("latest_od", "raw OD"),
        ("latest_od_fused", "fused OD"),
    ],
)
def test_latest_readings_timeout_when_first_reading_never_arrives(
    monkeypatch, property_name: str, message: str
) -> None:
    experiment = f"test_latest_readings_timeout_when_first_reading_never_arrives_{property_name}"
    monkeypatch.setattr("pioreactor.automations.base.FIRST_READING_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        "pioreactor.automations.base.is_pio_job_running",
        lambda jobs: [True for _ in jobs] if isinstance(jobs, list) else True,
    )

    with DosingAutomationJob(unit=unit, experiment=experiment, current_volume_ml=10.0) as job:
        with pytest.raises(exc.JobRequiredError, match=message):
            getattr(job, property_name)


def test_missing_first_reading_becomes_error_event(monkeypatch) -> None:
    experiment = "test_missing_first_reading_becomes_error_event"
    monkeypatch.setattr("pioreactor.automations.base.FIRST_READING_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        "pioreactor.automations.base.is_pio_job_running",
        lambda jobs: [True for _ in jobs] if isinstance(jobs, list) else True,
    )

    with DosingAutomationJob(unit=unit, experiment=experiment, current_volume_ml=10.0) as job:

        def execute_with_missing_reading() -> events.NoEvent:
            job.latest_normalized_od
            return events.NoEvent()

        monkeypatch.setattr(job, "execute", execute_with_missing_reading)
        result = job.run(timeout=1.0)

    assert isinstance(result, events.ErrorOccurred)
    assert "od_filtered" in result.message


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers", "fastest_pumps")
def test_execute_io_action_preserves_current_volume_for_balanced_transfers() -> None:
    experiment = "test_execute_io_action"

    with Silent(unit=unit, experiment=experiment, current_volume_ml=15.0, efflux_tube_volume_ml=15.0) as ca:
        ca.execute_io_action(media_ml=0.50, alt_media_ml=0.35, waste_ml=0.50 + 0.35)
        assert ca.current_volume_ml == 15.0

        ca.execute_io_action(media_ml=0.15, alt_media_ml=0.15, waste_ml=0.3)
        assert ca.current_volume_ml == 15.0

        ca.execute_io_action(media_ml=0.6, alt_media_ml=0, waste_ml=0.6)
        assert ca.current_volume_ml == 15.0

        ca.execute_io_action(media_ml=0.0, alt_media_ml=0.6, waste_ml=0.6)
        assert ca.current_volume_ml == 15.0

        ca.execute_io_action(media_ml=0.0, alt_media_ml=0.0, waste_ml=0.0)
        assert ca.current_volume_ml == 15.0


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_updates_alt_media_fraction_from_dosing_results() -> None:
    experiment = "test_execute_io_action2"

    with dosing_events_to_bioreactor_projector(unit, experiment):
        with Silent(unit=unit, experiment=experiment, current_volume_ml=14.0) as ca:
            results = ca.execute_io_action(media_ml=1.25, alt_media_ml=0.01, waste_ml=1.26)
            assert results["media_ml"] == 1.25
            assert results["alt_media_ml"] == 0.01
            assert results["waste_ml"] == 1.26
            assert wait_for(
                lambda: ca.current_volume_ml == 14.0
                and ca.alt_media_fraction == pytest.approx(0.0006688099108144436, abs=0.0001)
            )


@pytest.mark.usefixtures("fast_dosing_timers", "fastest_pumps")
def test_execute_io_action_reports_requested_pump_volumes() -> None:
    # regression test
    experiment = "test_execute_io_action_outputs1"

    with DosingAutomationJob(unit=unit, experiment=experiment) as ca:
        result = ca.execute_io_action(media_ml=1.25, alt_media_ml=0.01, waste_ml=1.26)
        assert result["media_ml"] == 1.25
        assert result["alt_media_ml"] == 0.01
        assert result["waste_ml"] == 1.26


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_preserves_requested_waste_despite_float_rounding() -> None:
    # regression test
    experiment = "test_execute_io_action_outputs1"

    with DosingAutomationJob(unit=unit, experiment=experiment) as ca:
        media = 0.1
        waste = 1.2 - 1.1  # should be ~0.09999999999999987
        assert waste < 0.1

        result = ca.execute_io_action(media_ml=media, waste_ml=waste)
        assert result["media_ml"] == media
        assert result["waste_ml"] == waste


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_preserves_requested_waste_when_subdosing() -> None:
    experiment = "test_execute_io_action_preserves_requested_waste_when_subdosing"

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_preserve_requested_waste_when_subdosing"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def execute(self):
            return None

    with StubAutomation(unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0) as job:
        result = job.execute_io_action(media_ml=2.0, waste_ml=3.0)

    assert result["media_ml"] == pytest.approx(2.0)
    assert result["waste_ml"] == pytest.approx(3.0)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_uses_cumulative_volume_for_overflow_check() -> None:
    experiment = "test_execute_io_action_uses_cumulative_volume_for_overflow_check"
    calls: list[tuple[str, float]] = []
    stop_messages: list[tuple[str, bytes, int]] = []

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_cumulative_volume_for_overflow_check"
        job_name = "test_cumulative_volume_for_overflow_check"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("media", ml))
            return ml

        def add_alt_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("alt_media", ml))
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("waste", ml))
            return ml

        def execute(self):
            return None

    with StubAutomation(
        unit=unit,
        experiment=experiment,
        duration=None,
        current_volume_ml=StubAutomation.MAX_VIAL_VOLUME_TO_STOP - 0.7,
    ) as job:
        job.pub_client = FakeMQTTClient(on_publish=record_stop_message)
        result = job.execute_io_action(media_ml=0.4, alt_media_ml=0.4, waste_ml=0.8)

        assert job.state == job.SLEEPING

    # the media already added this round is still balanced by waste before pausing
    assert calls == [("media", 0.4), ("waste", 0.8)]
    assert job._stop_pumping_event.is_set()
    assert stop_messages == []
    assert result["media_ml"] == pytest.approx(0.4)
    assert result["alt_media_ml"] == pytest.approx(0.0)
    assert result["waste_ml"] == pytest.approx(0.8)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_validates_all_pumps_before_any_dosing() -> None:
    experiment = "test_execute_io_action_validates_all_pumps_before_any_dosing"
    calls: list[tuple[str, float]] = []

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_validate_all_pumps_before_any_dosing"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("media", ml))
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("waste", ml))
            return ml

        def execute(self):
            return None

    with StubAutomation(unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0) as job:
        with pytest.raises(exc.CalibrationError, match="salty_media"):
            job.execute_io_action(media_ml=0.5, salty_media_ml=0.5, waste_ml=1.0)

    assert calls == []


def test_sleeping_state_stops_active_pumps() -> None:
    experiment = "test_sleeping_state_stops_active_pumps"
    stop_messages: list[tuple[str, bytes, int]] = []

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))

    job = DosingAutomationJob.__new__(DosingAutomationJob)
    object.__setattr__(job, "unit", unit)
    object.__setattr__(job, "experiment", experiment)
    object.__setattr__(job, "pub_client", FakeMQTTClient(on_publish=record_stop_message))
    object.__setattr__(job, "_automation_timer", None)
    object.__setattr__(job, "_stop_pumping_event", Event())

    job.on_sleeping()

    assert job._stop_pumping_event.is_set()
    assert stop_messages == []


def test_current_volume_mqtt_update_at_stop_threshold_sleeps_and_stops_active_pumps() -> None:
    experiment = "test_current_volume_mqtt_update_at_stop_threshold_sleeps"
    stop_messages: list[tuple[str, bytes, int]] = []
    errors: list[str] = []

    class FakeLogger:
        def error(self, msg: str, *args: object, **kwargs: object) -> None:
            errors.append(msg)

        def debug(self, msg: str, *args: object, **kwargs: object) -> None:
            pass

    class Message:
        payload = bioreactor.encode_bioreactor_payload(
            DosingAutomationJob.MAX_VIAL_VOLUME_TO_STOP, current_utc_datetime()
        )

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))

    job = DosingAutomationJob.__new__(DosingAutomationJob)
    object.__setattr__(job, "unit", unit)
    object.__setattr__(job, "experiment", experiment)
    object.__setattr__(job, "pub_client", FakeMQTTClient(on_publish=record_stop_message))
    object.__setattr__(job, "logger", FakeLogger())
    object.__setattr__(job, "state", job.READY)
    object.__setattr__(job, "_automation_timer", None)
    object.__setattr__(job, "_stop_pumping_event", Event())
    object.__setattr__(job, "_shutdown_started", False)

    job._set_current_volume_ml_from_mqtt(Message())

    assert job.current_volume_ml == pytest.approx(DosingAutomationJob.MAX_VIAL_VOLUME_TO_STOP)
    assert job.state == job.SLEEPING
    assert job._stop_pumping_event.is_set()
    assert stop_messages == []
    assert errors


def test_current_volume_mqtt_update_at_warning_threshold_warns_without_stopping() -> None:
    experiment = "test_current_volume_mqtt_update_at_warning_threshold"
    stop_messages: list[tuple[str, bytes, int]] = []
    warnings: list[str] = []

    class FakeLogger:
        def warning(self, msg: str, *args: object, **kwargs: object) -> None:
            warnings.append(msg)

    warning_volume = (
        DosingAutomationJob.MAX_VIAL_VOLUME_TO_WARN + DosingAutomationJob.MAX_VIAL_VOLUME_TO_STOP
    ) / 2

    class Message:
        payload = bioreactor.encode_bioreactor_payload(warning_volume, current_utc_datetime())

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))

    job = DosingAutomationJob.__new__(DosingAutomationJob)
    object.__setattr__(job, "unit", unit)
    object.__setattr__(job, "experiment", experiment)
    object.__setattr__(job, "pub_client", FakeMQTTClient(on_publish=record_stop_message))
    object.__setattr__(job, "logger", FakeLogger())
    object.__setattr__(job, "state", job.READY)
    object.__setattr__(job, "_last_vial_volume_warning_at", None)

    job._set_current_volume_ml_from_mqtt(Message())

    assert job.current_volume_ml == pytest.approx(warning_volume)
    assert job.state == job.READY
    assert stop_messages == []
    assert warnings


def test_disconnected_state_stops_active_pumps() -> None:
    experiment = "test_disconnected_state_stops_active_pumps"
    stop_messages: list[tuple[str, bytes, int]] = []
    disconnect_order: list[str] = []

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))
            disconnect_order.append("stop_pumps")

    class FakeAutomationTimer:
        def cancel(self, timeout: float | None = None) -> None:
            assert job._stop_pumping_event.is_set()
            disconnect_order.append("cancel_timer")

        def is_alive(self) -> bool:
            return False

    class FakeRunThread:
        def join(self, timeout: float | None = None) -> None:
            self.timeout = timeout

        def is_alive(self) -> bool:
            return False

    job = DosingAutomationJob.__new__(DosingAutomationJob)
    object.__setattr__(job, "unit", unit)
    object.__setattr__(job, "experiment", experiment)
    object.__setattr__(job, "pub_client", FakeMQTTClient(on_publish=record_stop_message))
    object.__setattr__(job, "_stop_pumping_event", Event())
    object.__setattr__(job, "run_thread", FakeRunThread())
    object.__setattr__(job, "_automation_timer", FakeAutomationTimer())
    object.__setattr__(job, "_automation_stopping", Event())
    object.__setattr__(job, "_automation_runner_lock", RLock())
    object.__setattr__(job, "_automation_runner", None)
    object.__setattr__(job, "_automation_execution_thread", None)
    done = Event()
    done.set()
    object.__setattr__(job, "_automation_execution_done", done)

    job.on_disconnected()

    assert job._stop_pumping_event.is_set()
    assert disconnect_order == ["cancel_timer"]
    assert job._stop_pumping_event.is_set()
    assert stop_messages == []


def test_fed_batch_skips_dose_that_would_overflow() -> None:
    experiment = "test_fed_batch_skips_dose_that_would_overflow"
    stop_messages: list[tuple[str, bytes, int]] = []

    def record_stop_message(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        if topic.endswith("/$state/set"):
            stop_messages.append((topic, payload, qos))

    with FedBatch(
        unit=unit,
        experiment=experiment,
        duration=60,
        dosing_volume_ml=0.2,
        current_volume_ml=FedBatch.MAX_VIAL_VOLUME_TO_STOP - 0.1,
    ) as job:
        cancel_run_thread(job)
        job.pub_client = FakeMQTTClient(on_publish=record_stop_message)
        event = job.execute()

        assert isinstance(event, events.NoEvent)
        assert job.state == job.SLEEPING
        assert job.current_volume_ml == pytest.approx(FedBatch.MAX_VIAL_VOLUME_TO_STOP - 0.1)

    assert job._stop_pumping_event.is_set()
    assert stop_messages == []


def test_execute_io_action_raises_when_required_pump_calibration_is_missing() -> None:
    # regression test
    experiment = "test_execute_io_action_outputs_will_be_null_if_calibration_is_not_defined"

    with local_persistent_storage("active_calibrations") as cache:
        cache.pop("media_pump")
        cache.pop("alt_media_pump")

    with pytest.raises(exc.CalibrationError):
        with DosingAutomationJob(unit=unit, experiment=experiment, skip_first_run=True) as ca:
            ca.execute_io_action(media_ml=0.1, alt_media_ml=0.1, waste_ml=0.2)


def test_execute_io_action_returns_zero_volumes_when_disconnected() -> None:
    # regression test
    experiment = "test_execute_io_action_outputs_will_shortcut_if_disconnected"

    ca = DosingAutomationJob(unit=unit, experiment=experiment)
    ca.clean_up()
    result = ca._execute_io_action(media_ml=1.25, alt_media_ml=0.01, waste_ml=1.26)
    assert result["media_ml"] == 0.0
    assert result["alt_media_ml"] == 0.0
    assert result["waste_ml"] == 0.0


@pytest.mark.usefixtures("fast_dosing_timers")
def test_pid_morbidostat_run_updates_latest_event_from_growth_rate_and_od() -> None:
    experiment = "test_PIDMorbidostat"
    algo = PIDMorbidostat(
        target_normalized_od=1.0,
        target_growth_rate=0.01,
        duration=5 / 60,
        unit=unit,
        experiment=experiment,
    )
    assert algo.latest_event is None
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
        retain=True,
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=0.5, timestamp=current_utc_datetime())),
        retain=True,
    )
    cancel_run_thread(algo)
    assert wait_for(lambda: close(algo.latest_normalized_od, 0.5), timeout=5.0)
    assert wait_for(lambda: close(algo.latest_growth_rate, 0.08), timeout=5.0)
    algo.run()
    assert isinstance(algo.latest_event, events.NoEvent)

    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
        retain=True,
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        encode(structs.ODFiltered(od_filtered=0.95, timestamp=current_utc_datetime())),
        retain=True,
    )
    assert wait_for(lambda: close(algo.latest_normalized_od, 0.95), timeout=5.0)
    assert wait_for(lambda: close(algo.latest_growth_rate, 0.08), timeout=5.0)
    algo.run()
    assert isinstance(algo.latest_event, events.AddAltMediaEvent)
    algo.clean_up()


@pytest.mark.usefixtures("fast_dosing_timers")
def test_pid_morbidostat_updates_duration_and_timer_interval_over_mqtt() -> None:
    experiment = "test_changing_duration_over_mqtt"
    with PIDMorbidostat(
        target_normalized_od=1.0,
        target_growth_rate=0.01,
        duration=5 / 60,
        unit=unit,
        experiment=experiment,
    ) as algo:
        assert algo.latest_event is None
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
            retain=True,
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.5, timestamp=current_utc_datetime())),
            retain=True,
        )
        cancel_run_thread(algo)
        assert wait_for(lambda: close(algo.latest_normalized_od, 0.5), timeout=5.0)
        assert wait_for(lambda: close(algo.latest_growth_rate, 0.08), timeout=5.0)
        algo.run()
        assert isinstance(algo.latest_event, events.NoEvent)

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/dosing_automation/duration/set",
            1,  # in minutes
        )
        assert wait_for(lambda: close(algo.duration, 1.0), timeout=10.0)
        assert wait_for(lambda: close(algo.run_thread.interval, 60.0), timeout=10.0)  # in seconds


@pytest.mark.usefixtures("fast_dosing_timers")
def test_pid_morbidostat_duration_change_reschedules_next_run_from_now() -> None:
    experiment = "test_changing_duration_over_mqtt_will_start_next_run_earlier"
    with PIDMorbidostat(
        target_normalized_od=1.0,
        target_growth_rate=0.01,
        duration=10 / 60,
        unit=unit,
        experiment=experiment,
    ) as algo:
        assert algo.latest_event is None
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
            encode(structs.GrowthRate(growth_rate=0.08, timestamp=current_utc_datetime())),
            retain=True,
        )
        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
            encode(structs.ODFiltered(od_filtered=0.5, timestamp=current_utc_datetime())),
            retain=True,
        )
        cancel_run_thread(algo)
        assert wait_for(lambda: close(algo.latest_normalized_od, 0.5), timeout=5.0)
        assert wait_for(lambda: close(algo.latest_growth_rate, 0.08), timeout=5.0)
        algo.run()
        assert isinstance(algo.latest_event, events.NoEvent)

        pubsub.publish(
            f"pioreactor/{unit}/{experiment}/dosing_automation/duration/set",
            15 / 60,  # in minutes
        )
        assert wait_for(lambda: close(algo.duration, 15 / 60), timeout=10.0)
        assert wait_for(lambda: close(algo.run_thread.interval, 15.0), timeout=10.0)  # in seconds
        assert wait_for(lambda: algo.run_thread.run_after > 0, timeout=5.0)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_turbidostat_transitions_to_disconnected_state_over_mqtt() -> None:
    experiment = "test_disconnect_cleanly"
    algo = Turbidostat(
        unit=unit,
        experiment=experiment,
        target_biomass=1.0,
        duration=50,
        exchange_volume_ml=1.0,
    )
    assert algo.automation_name == "turbidostat"
    assert isinstance(algo, Turbidostat)
    pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/$state/set", "disconnected")
    assert wait_for(lambda: algo.state == algo.DISCONNECTED, timeout=5.0)
    algo.clean_up()


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_transitions_to_disconnected_state_over_mqtt() -> None:
    experiment = "test_disconnect_cleanly_during_pumping_execution"
    algo = Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=5.0,
        duration=10,
    )
    assert algo.automation_name == "chemostat"
    assert wait_for(lambda: algo.state == algo.READY, timeout=5.0)
    pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/$state/set", "disconnected")
    assert wait_for(lambda: algo.state == algo.DISCONNECTED, timeout=5.0)
    algo.clean_up()


def test_custom_dosing_automation_subclass_can_be_instantiated_and_registered() -> None:
    experiment = "test_custom_class_will_register_and_run"

    class NaiveTurbidostat(DosingAutomationJob):
        automation_name = "_test_naive_turbidostat"
        published_settings = {
            "target_od": {"datatype": "float", "settable": True, "unit": "AU"},
            "duration": {"datatype": "float", "settable": True, "unit": "min"},
        }

        def __init__(self, target_od: float, **kwargs: Any) -> None:
            super(NaiveTurbidostat, self).__init__(**kwargs)
            self.target_od = target_od

        def execute(self) -> None:
            if self.latest_normalized_od > self.target_od:
                self.execute_io_action(media_ml=1.0, waste_ml=1.0)

    with NaiveTurbidostat(
        unit=get_unit_name(),
        experiment=experiment,
        target_od=2.0,
        duration=10,
    ):
        pass


def test_turbidostat_returns_error_event_when_required_readings_are_missing() -> None:
    experiment = "test_what_happens_when_no_od_data_is_coming_in"
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/growth_rate",
        None,
        retain=True,
    )
    pubsub.publish(
        f"pioreactor/{unit}/{experiment}/growth_rate_calculating/od_filtered",
        None,
        retain=True,
    )

    with Turbidostat(
        target_biomass=0.1, duration=40 / 60, exchange_volume_ml=0.25, unit=unit, experiment=experiment
    ) as algo:
        wait_for_broker(algo.sub_client)
        event = algo.run()
        assert isinstance(event, events.ErrorOccurred)


def test_automation_event_publishes_once_across_reconnect() -> None:
    experiment = "test_automation_event_publishes_once_across_reconnect"
    root = f"pioreactor/{unit}/{experiment}"
    topic = f"{root}/events/dosing_automation"
    messages: Queue[MQTTMessage] = Queue()
    snapshots: Queue[MQTTMessage] = Queue()

    class FakeAutomation(DosingAutomationJob):
        automation_name = "_test_fake_automation"

        def execute(self) -> events.NoEvent:
            return events.NoEvent(message="demo", data={"d": 1.0, "s": "test"})

    with FakeAutomation(unit=unit, experiment=experiment) as job:
        assert job.published_settings["latest_event"]["settable"] is False
        with pubsub.subscribe_and_callback(messages.put, topic):
            event = job.run()
            msg = messages.get(timeout=2)
            assert decode(msg.payload, type=events.NoEvent) == event
            assert pubsub.subscribe(topic, timeout=0.3) is None

            with pubsub.subscribe_and_callback(snapshots.put, f"{root}/dosing_automation/latest_event"):
                snapshot = snapshots.get(timeout=2)
                assert snapshot.retain and snapshot.payload == msg.payload
                job.sub_client.disconnect()
                job.sub_client.loop_stop()
                job.sub_client.reconnect()
                job.sub_client.loop_start()
                refreshed = snapshots.get(timeout=5)
                assert not refreshed.retain and refreshed.payload == snapshot.payload
                assert job.run() == decode(messages.get(timeout=2).payload, type=events.NoEvent)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_dosing_start_and_stop_events_publish_to_mqtt() -> None:
    experiment = "test_dosing_start_and_stop_events_publish_to_mqtt"
    received_events: list[dict] = []

    def on_message(message) -> None:
        if message.payload:
            received_events.append(decode(message.payload))

    client = pubsub.subscribe_and_callback(
        on_message,
        f"pioreactor/{unit}/{experiment}/events/dosing_automation",
        allow_retained=False,
        client_id=f"{unit}_{experiment}_event_listener",
    )

    class FakeAutomation(DosingAutomationJob):
        automation_name = "_test_fake_dosing_events"

        def _execute_io_action(self, waste_ml: float = 0.0, **all_pumps_ml: float) -> SummableDict:
            return SummableDict(waste_ml=waste_ml, **all_pumps_ml)

        def execute(self):
            return events.NoEvent()

    try:
        with FakeAutomation(unit=unit, experiment=experiment, duration=None) as automation:
            automation.execute_io_action(waste_ml=0.2, media_ml=0.1)
            assert wait_for(lambda: len(received_events) >= 2, timeout=2.0)
    finally:
        client.shutdown()

    event_names = [event["event_name"] for event in received_events[:2]]
    assert event_names == ["DosingStarted", "DosingStopped"]
    assert received_events[0]["data"]["waste_ml"] == pytest.approx(0.2)
    assert received_events[0]["data"]["media_ml"] == pytest.approx(0.1)
    assert received_events[1]["data"]["waste_ml"] == pytest.approx(0.2)
    assert received_events[1]["data"]["media_ml"] == pytest.approx(0.1)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_subdosing_only_emits_top_level_dosing_events() -> None:
    experiment = "test_subdosing_only_emits_top_level_dosing_events"
    received_events: list[dict] = []

    def on_message(message) -> None:
        if message.payload:
            received_events.append(decode(message.payload))

    client = pubsub.subscribe_and_callback(
        on_message,
        f"pioreactor/{unit}/{experiment}/events/dosing_automation",
        allow_retained=False,
        client_id=f"{unit}_{experiment}_subdose_event_listener",
    )

    class FakeAutomation(DosingAutomationJob):
        automation_name = "_test_fake_subdose_dosing_events"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def execute(self):
            return events.NoEvent()

    try:
        with FakeAutomation(
            unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0
        ) as automation:
            automation.execute_io_action(waste_ml=2.0, media_ml=2.0)
            assert wait_for(lambda: len(received_events) >= 2, timeout=2.0)
        wait_for_broker(client)
    finally:
        client.shutdown()

    assert len(received_events) == 2
    event_names = [event["event_name"] for event in received_events]
    assert event_names == ["DosingStarted", "DosingStopped"]
    assert received_events[0]["data"]["waste_ml"] == pytest.approx(2.0)
    assert received_events[0]["data"]["media_ml"] == pytest.approx(2.0)
    assert received_events[1]["data"]["waste_ml"] == pytest.approx(2.0)
    assert received_events[1]["data"]["media_ml"] == pytest.approx(2.0)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_does_not_report_extra_waste_in_result() -> None:
    experiment = "test_execute_io_action_does_not_report_extra_waste_in_result"

    class FakeAutomation(DosingAutomationJob):
        automation_name = "_test_report_extra_waste_in_result"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            return ml

        def execute(self):
            return events.NoEvent()

    with temporary_config_change(config, "dosing_automation.config", "waste_removal_multiplier", "2.0"):
        with FakeAutomation(
            unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0
        ) as automation:
            result = automation.execute_io_action(waste_ml=0.5, media_ml=0.5)

            assert isinstance(automation.latest_event, events.DosingStopped)
            assert automation.latest_event.data is not None
            assert result["waste_ml"] == pytest.approx(0.5)
            assert automation.latest_event.data["waste_ml"] == pytest.approx(0.5)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_start_dosing_automation_coerces_string_inputs_for_chemostat() -> None:
    unit = get_unit_name()
    experiment = "test_strings_are_okay_for_chemostat"

    with start_dosing_automation(
        "chemostat",
        unit=unit,
        experiment=experiment,
        duration="0.1",
        exchange_volume_ml="0.7",
    ) as chemostat_job:
        chemostat = cast(Chemostat, chemostat_job)  # type: ignore[arg-type]
        assert chemostat.exchange_volume_ml == 0.7  # type: ignore
        cancel_run_thread(chemostat)
        assert isinstance(chemostat.run(), events.DilutionEvent)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_duration_starts_periodic_timer_without_immediate_dose_when_skipped(
    monkeypatch,
) -> None:
    experiment = "test_chemostat_duration_starts_periodic_timer_without_immediate_dose_when_skipped"
    doses: list[dict[str, float]] = []

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration="0.05",
        skip_first_run=True,
    ) as chemostat:
        monkeypatch.setattr(
            chemostat,
            "execute_io_action",
            lambda **kwargs: doses.append(kwargs)
            or {"media_ml": kwargs["media_ml"], "waste_ml": kwargs["waste_ml"]},
        )

        assert isinstance(chemostat.run_thread, RepeatedTimer)
        assert chemostat.duration == 0.05
        assert chemostat.run_thread.interval == pytest.approx(3.0)
        assert chemostat.run_thread.run_immediately is False
        assert chemostat.run_thread.run_after == 0.0

        assert wait_for(lambda: chemostat.run_thread.time_to_next_run > 0)
        cancel_run_thread(chemostat)
        assert doses == []


@pytest.mark.parametrize("duration", [0, -1, "0", "-0.1"])
@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_rejects_non_positive_duration(duration: float | str) -> None:
    with pytest.raises(ValueError, match="duration must be greater than 0"):
        Chemostat(
            unit=unit,
            experiment="test_chemostat_rejects_non_positive_duration",
            exchange_volume_ml=0.25,
            duration=duration,
        )


@pytest.mark.parametrize("duration", [0, -1, "0", "-0.1"])
@pytest.mark.usefixtures("fast_dosing_timers")
def test_changing_duration_rejects_non_positive_values(duration: float | str) -> None:
    experiment = f"test_changing_duration_rejects_non_positive_values_{duration}"

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration=0.05,
        skip_first_run=True,
    ) as chemostat:
        original_timer = chemostat.run_thread
        assert isinstance(original_timer, RepeatedTimer)

        with pytest.raises(ValueError, match="duration must be greater than 0"):
            chemostat.set_duration(duration)

        assert chemostat.duration == 0.05
        assert chemostat.run_thread is original_timer
        assert chemostat.run_thread.interval == pytest.approx(3.0)
        cancel_run_thread(chemostat)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_changing_duration_over_mqtt_rejects_non_positive_values() -> None:
    experiment = "test_changing_duration_over_mqtt_rejects_non_positive_values"

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration=0.05,
        skip_first_run=True,
    ) as chemostat:
        original_timer = chemostat.run_thread
        assert isinstance(original_timer, RepeatedTimer)

        wait_for_broker(chemostat.sub_client)
        with pubsub.collect_all_logs_of_level("ERROR", unit, experiment) as errors:
            pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/duration/set", 0)
            assert wait_for(lambda: any("duration must be greater than 0" in e["message"] for e in errors))

        assert chemostat.duration == 0.05
        assert chemostat.run_thread is original_timer
        assert chemostat.run_thread.interval == pytest.approx(3.0)
        cancel_run_thread(chemostat)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_default_schedule_waits_before_first_immediate_run() -> None:
    experiment = "test_chemostat_default_schedule_waits_before_first_immediate_run"

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration=0.05,
    ) as chemostat:
        assert isinstance(chemostat.run_thread, RepeatedTimer)
        assert chemostat.run_thread.interval == pytest.approx(3.0)
        assert chemostat.run_thread.run_immediately is True
        assert chemostat.run_thread.run_after == pytest.approx(2.0)
        cancel_run_thread(chemostat)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_seeds_explicit_current_volume_before_retained_volume_listener(
    monkeypatch,
) -> None:
    experiment = "test_chemostat_seeds_explicit_volume_before_listener"
    stale_volume = Chemostat.MAX_VIAL_VOLUME_TO_STOP + 0.5
    explicit_start_volume = 19.0
    delivered_current_volume_payloads: list[float] = []

    bioreactor.set_bioreactor_value(experiment, "current_volume_ml", stale_volume)

    original_subscribe_and_callback = DosingAutomationJob.subscribe_and_callback

    class Message:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

    def subscribe_and_immediately_deliver_retained_value(
        self: DosingAutomationJob,
        callback: Callable[[Any], None],
        subscriptions: list[str] | str,
        allow_retained: bool = True,
        qos: int = 2,
    ) -> None:
        original_subscribe_and_callback(self, callback, subscriptions, allow_retained, qos)

        subscribed_topics = [subscriptions] if isinstance(subscriptions, str) else subscriptions
        for topic in subscribed_topics:
            if topic == bioreactor.get_bioreactor_topic(unit, experiment, "current_volume_ml"):
                retained_value = bioreactor.get_bioreactor_value(experiment, "current_volume_ml")
                delivered_current_volume_payloads.append(retained_value)
                callback(
                    Message(bioreactor.encode_bioreactor_payload(retained_value, current_utc_datetime()))
                )

    monkeypatch.setattr(
        DosingAutomationJob,
        "subscribe_and_callback",
        subscribe_and_immediately_deliver_retained_value,
    )

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration=0.05,
        current_volume_ml=explicit_start_volume,
        skip_first_run=True,
    ) as chemostat:
        assert delivered_current_volume_payloads == [explicit_start_volume]
        assert chemostat.current_volume_ml == pytest.approx(explicit_start_volume)
        cancel_run_thread(chemostat)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_duration_change_before_first_run_reschedules_from_now(
    monkeypatch,
) -> None:
    experiment = "test_chemostat_duration_change_before_first_run_reschedules_from_now"
    run_once_calls: list[object] = []

    with Chemostat(
        unit=unit,
        experiment=experiment,
        exchange_volume_ml=0.25,
        duration=10,
        skip_first_run=True,
    ) as chemostat:
        original_timer = chemostat.run_thread
        wait_for_broker(chemostat.sub_client)
        monkeypatch.setattr(chemostat, "run_once", lambda *args, **kwargs: run_once_calls.append(None))

        pubsub.publish(f"pioreactor/{unit}/{experiment}/dosing_automation/duration/set", 0.05)

        assert wait_for(lambda: close(chemostat.duration, 0.05), timeout=5.0)
        assert wait_for(lambda: close(chemostat.run_thread.interval, 3.0), timeout=5.0)
        assert isinstance(chemostat.run_thread, RepeatedTimer)
        assert chemostat.run_thread.run_immediately is True
        assert chemostat.run_thread.run_after == 0.0
        assert wait_for(lambda: len(run_once_calls) == 1, timeout=5.0)
        assert not original_timer.is_alive()
        cancel_run_thread(chemostat)
        assert len(run_once_calls) == 1


@pytest.mark.slow
@pytest.mark.timeout(15)
@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_from_cli() -> None:
    from pioreactor.cli.pio import pio

    root = f"pioreactor/{unit}/_testing_experiment"
    results: list[dict] = []

    def stop_after_first_run(message: MQTTMessage) -> None:
        event = decode(message.payload)
        if event["event_name"] in ("DosingStarted", "DosingStopped"):
            return
        results.append(event)
        pubsub.publish(f"{root}/dosing_automation/$state/set", "disconnected")

    with (
        pubsub.collect_all_logs_of_level("ERROR", unit, "_testing_experiment") as errors,
        pubsub.subscribe_and_callback(
            stop_after_first_run, f"{root}/events/dosing_automation", allow_retained=False
        ),
    ):
        result = CliRunner().invoke(
            pio, ["run", "dosing_automation", "--automation-name", "chemostat", "--exchange-volume-ml", "1.5"]
        )

    assert result.exit_code == 0, result.output
    assert not errors
    (run,) = results
    assert run["event_name"] == "DilutionEvent"
    assert run["data"]["exchange_volume_ml"] == 1.5


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_reuses_persisted_alt_media_fraction_between_runs() -> None:
    experiment = "test_pass_in_alt_media_fraction"
    unit = get_unit_name()

    with dosing_events_to_bioreactor_projector(unit, experiment):
        with start_dosing_automation(
            "chemostat",
            unit=unit,
            experiment=experiment,
            exchange_volume_ml=0.25,
            alt_media_fraction=0.5,
            duration=60,
        ) as chemostat_job:
            chemostat = cast(Chemostat, chemostat_job)
            cancel_run_thread(chemostat)
            assert chemostat.alt_media_fraction == 0.5
            chemostat.run()
            alt_media_fraction_post_dosing = 0.5 / (1 + 0.25 / chemostat.current_volume_ml)
            assert wait_for(
                lambda: chemostat.alt_media_fraction
                == pytest.approx(alt_media_fraction_post_dosing, abs=0.0001),
                timeout=5.0,
            )

        # test that the latest alt_media_fraction is saved and reused if dosing automation is recreated in the same experiment.
        with start_dosing_automation(
            "chemostat",
            unit=unit,
            experiment=experiment,
            exchange_volume_ml=0.35,
            duration=60,
        ) as chemostat_job:
            chemostat = cast(Chemostat, chemostat_job)
            cancel_run_thread(chemostat)
            assert chemostat.alt_media_fraction == pytest.approx(alt_media_fraction_post_dosing, abs=0.0001)
            chemostat.run()
            target = alt_media_fraction_post_dosing / (1 + 0.35 / 14)
            assert wait_for(
                lambda: chemostat.alt_media_fraction == pytest.approx(target, abs=0.0001), timeout=5.0
            )


@pytest.mark.usefixtures("fast_dosing_timers")
def test_chemostat_from_zero_volume_accumulates_current_volume_from_doses() -> None:
    experiment = "test_chemostat_from_0_volume"
    unit = get_unit_name()

    with dosing_events_to_bioreactor_projector(unit, experiment):
        with start_dosing_automation(
            "chemostat",
            unit=unit,
            experiment=experiment,
            exchange_volume_ml=0.5,
            current_volume_ml=0,
            duration=60,
        ) as chemostat_job:
            chemostat = cast(Chemostat, chemostat_job)
            cancel_run_thread(chemostat)
            chemostat.run()
            assert wait_for(
                lambda: close(
                    bioreactor.get_bioreactor_value(experiment, "cumulative_media_added_ml"),
                    0.5,
                ),
                timeout=5.0,
            )
            assert wait_for(lambda: close(chemostat.current_volume_ml, 0.5), timeout=5.0)
            chemostat.run()
            assert wait_for(
                lambda: close(
                    bioreactor.get_bioreactor_value(experiment, "cumulative_media_added_ml"),
                    1.0,
                ),
                timeout=5.0,
            )
            assert wait_for(lambda: close(chemostat.current_volume_ml, 1.0), timeout=5.0)


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_preserves_alt_media_fraction_across_mixed_media_dilutions() -> None:
    # https://forum.pioreactor.com/t/inconsistent-dosing-behavior-with-multiple-media/37/3

    unit = get_unit_name()
    experiment = "test_execute_io_respects_dilutions_ratios"

    class ChemostatAltMedia(DosingAutomationJob):
        automation_name = "_test_chemostat_alt_media"
        published_settings = {
            "exchange_volume_ml": {"datatype": "float", "settable": True, "unit": "mL"},
            "duration": {"datatype": "float", "settable": True, "unit": "min"},
        }

        def __init__(self, exchange_volume_ml: float, fraction_alt_media: float, **kwargs):
            duration = kwargs.pop("duration")
            super(ChemostatAltMedia, self).__init__(**kwargs)

            self.exchange_volume_ml = float(exchange_volume_ml)
            self.fraction_alt_media = float(fraction_alt_media)
            self.run_every(duration, skip_first_run=True)

        def execute(self) -> events.DilutionEvent:
            alt_media_ml = self.fraction_alt_media * self.exchange_volume_ml
            media_ml = (1 - self.fraction_alt_media) * self.exchange_volume_ml

            cycled = self.execute_io_action(
                alt_media_ml=alt_media_ml, media_ml=media_ml, waste_ml=self.exchange_volume_ml
            )
            return events.DilutionEvent(data=cycled)

    with dosing_events_to_bioreactor_projector(unit, experiment):
        with start_dosing_automation(
            "_test_chemostat_alt_media",
            unit=unit,
            experiment=experiment,
            exchange_volume_ml=2.0,
            alt_media_fraction=0.5,
            fraction_alt_media=0.5,
            duration=0.1,
        ) as automation_job:
            assert automation_job.alt_media_fraction == 0.5
            automation_job.run()
            assert wait_for(
                lambda: bioreactor.get_bioreactor_value(experiment, "cumulative_media_added_ml") > 0,
                timeout=5.0,
            )
            assert wait_for(lambda: close(automation_job.alt_media_fraction, 0.5), timeout=5.0)

        # change fraction_alt_media to increase alt_media being added
        with start_dosing_automation(
            "_test_chemostat_alt_media",
            unit=unit,
            experiment=experiment,
            exchange_volume_ml=2.0,
            fraction_alt_media=1.0,
            duration=0.1,
        ) as automation_job:
            assert close(automation_job.alt_media_fraction, 0.5)
            automation_job.run()
            assert wait_for(lambda: automation_job.alt_media_fraction > 0.5, timeout=5.0)


@pytest.mark.slow
@pytest.mark.usefixtures("fast_dosing_timers")
def test_public_add_media_does_not_double_count_with_running_dosing_automation() -> None:
    experiment = "test_public_add_media_does_not_double_count_with_running_dosing_automation"

    with dosing_events_to_bioreactor_projector(unit, experiment):
        with Silent(
            unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0
        ) as automation_job:
            assert bioreactor.get_bioreactor_value(experiment, "current_volume_ml") == pytest.approx(10.0)

            moved_ml = add_media(ml=1.0, unit=unit, experiment=experiment)

            assert moved_ml == pytest.approx(1.0)
            assert wait_for(lambda: close(automation_job.current_volume_ml, 11.0), timeout=5.0)
            assert wait_for(
                lambda: close(bioreactor.get_bioreactor_value(experiment, "current_volume_ml"), 11.0),
                timeout=5.0,
            )


def test_bioreactor_mqtt_updates_dosing_job() -> None:
    experiment = "test_bioreactor_mqtt_updates_dosing_job"
    callbacks: dict[str, Callable] = {}

    def register_callback(callback: Callable, topic: str, **kwargs: object) -> None:
        callbacks[topic] = callback

    job = object.__new__(DosingAutomationJob)
    object.__setattr__(job, "unit", unit)
    object.__setattr__(job, "experiment", experiment)
    object.__setattr__(job, "published_settings", {})
    object.__setattr__(job, "subscribe_and_callback", register_callback)
    job.start_passive_listeners()

    callbacks[bioreactor.get_bioreactor_topic(unit, experiment, "current_volume_ml")](
        SimpleNamespace(payload=bioreactor.encode_bioreactor_payload(12.5, current_utc_datetime()))
    )
    callbacks[bioreactor.get_bioreactor_topic(unit, experiment, "alt_media_fraction")](
        SimpleNamespace(payload=bioreactor.encode_bioreactor_payload(0.35, current_utc_datetime()))
    )

    assert job.current_volume_ml == pytest.approx(12.5)
    assert job.alt_media_fraction == pytest.approx(0.35)


@pytest.mark.usefixtures("fast_dosing_timers", "fastest_pumps")
def test_execute_io_action_uses_installed_inflow_by_name() -> None:
    glucose = pump_registry.Pump(id="alt_media_pump", name="glucose", port="4", tracking="inflow")
    install_pumps([*TEST_PUMPS[:2], glucose])

    class CustomExchange(Silent):
        automation_name = "_test_named_inflow"

        def add_glucose_to_bioreactor(self, **kwargs: Any) -> float:
            pytest.fail("Named additions must use the installed pump")

    with CustomExchange(unit=unit, experiment="named_inflow", current_volume_ml=10) as job:
        result = job.execute_io_action(waste_ml=1.0, media_ml=0.25, glucose_ml=0.75)

    assert result == pytest.approx({"waste_ml": 1.0, "media_ml": 0.25, "glucose_ml": 0.75})


def test_named_exchange_requires_waste_before_running_inflow(monkeypatch: pytest.MonkeyPatch) -> None:
    glucose = pump_registry.Pump(id="alt_media_pump", name="glucose", port="4", tracking="inflow")
    install_pumps([glucose])
    monkeypatch.setattr(
        "pioreactor.background_jobs.dosing_automation.run_named_pump",
        lambda *args, **kwargs: pytest.fail("Started before checking waste"),
    )
    with Silent(unit=unit, experiment="missing_named_waste", current_volume_ml=10) as job:
        with pytest.raises(exc.CalibrationError, match="waste_pump"):
            job.execute_io_action(waste_ml=0.5, glucose_ml=0.5)
        assert job.state == job.SLEEPING


@pytest.mark.parametrize("tracking", ["outflow", "untracked", "inflow"])
def test_named_additions_require_calibrated_inflow_before_any_dosing(tracking: str) -> None:
    install_pumps(
        [*TEST_PUMPS[:2], pump_registry.Pump(id="pump_test", name="glucose", port="4", tracking=tracking)]
    )

    class CustomExchange(Silent):
        automation_name = "_test_invalid_named_inflow"

        def add_media_to_bioreactor(self, **kwargs: Any) -> float:
            pytest.fail("No liquid should move before validation")

    with CustomExchange(unit=unit, experiment="invalid_named_inflow", current_volume_ml=10) as job:
        with pytest.raises(exc.CalibrationError, match="glucose"):
            job.execute_io_action(waste_ml=1.0, media_ml=0.25, glucose_ml=0.75)
        assert job.state == job.SLEEPING


def test_execute_io_action_rejects_invalid_pump_arguments() -> None:
    experiment = "test_execute_io_action_errors"

    with Silent(
        unit=unit,
        experiment=experiment,
    ) as ca:
        with pytest.raises(ValueError):
            # missing _ml
            ca.execute_io_action(waste_ml=1.20, salty_media=1.0)

        with pytest.raises(ValueError):
            # waste < volume
            ca.execute_io_action(waste_ml=1.0, media_ml=2.0)

        with pytest.raises(exc.CalibrationError, match="salty_media"):
            ca.execute_io_action(waste_ml=1.0, salty_media_ml=1.0)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_run_logs_timeout_when_called_while_sleeping() -> None:
    unit = get_unit_name()
    experiment = "test_timeout_in_run"

    with pubsub.collect_all_logs_of_level("DEBUG", unit, experiment) as bucket:
        with Silent(unit=unit, experiment=experiment, duration=None) as ca:
            ca.set_state(ca.SLEEPING)
            ca.run(timeout=0.05)
            assert wait_for(lambda: any("Timed out" in item["message"] for item in bucket), timeout=3.0)


@pytest.mark.slow
def test_chemostat_pauses_when_current_volume_crosses_safety_threshold() -> None:
    experiment = "test_automation_will_pause_itself_if_pumping_goes_above_safety_threshold"

    with Chemostat(
        unit=unit,
        experiment=experiment,
        duration=0.05,
        exchange_volume_ml=0.5,
        current_volume_ml=Chemostat.MAX_VIAL_VOLUME_TO_STOP - 0.05,
    ) as job:
        assert wait_for(lambda: job.state == job.SLEEPING, timeout=10)

        # job is paused. Let's remove some liquid.
        job.remove_waste_from_bioreactor(job.unit, job.experiment, ml=5.0, source_of_event="manual")

        assert wait_for(lambda: job.current_volume_ml < Chemostat.MAX_VIAL_VOLUME_TO_STOP)

        job.set_state(job.READY)
        assert job.state == job.READY


@pytest.mark.usefixtures("fast_dosing_timers")
@pytest.mark.parametrize("waste_fraction", [0.0, 0.5])
def test_under_removed_waste_pauses_and_aborts_remaining_subdoses(
    monkeypatch: pytest.MonkeyPatch, waste_fraction: float
) -> None:
    experiment = "test_under_removed_waste_pauses_and_aborts_remaining_subdoses"
    additions: list[float] = []
    removals: list[float] = []

    def add_media(**kwargs: Any) -> float:
        additions.append(kwargs["ml"])
        return kwargs["ml"]

    def remove_waste(**kwargs: Any) -> float:
        removals.append(kwargs["ml"])
        return kwargs["ml"] * waste_fraction

    with Silent(unit=unit, experiment=experiment, current_volume_ml=10.0) as job:
        monkeypatch.setattr(job, "add_media_to_bioreactor", add_media)
        monkeypatch.setattr(job, "remove_waste_from_bioreactor", remove_waste)
        with temporary_config_change(config, "dosing_automation.config", "max_subdose", "1.0"):
            with pytest.raises(RuntimeError, match="Waste was under-removed"):
                job.execute_io_action(media_ml=3.0, waste_ml=3.0)
        assert job.state == job.SLEEPING
        assert additions == [1.0]
        assert removals == [1.0]


def test_failed_automation_start_clears_retained_duration_setting_from_mqtt() -> None:
    experiment = "test_a_failing_automation_cleans_duration_attr_in_mqtt_up"

    pubsub.publish(f"pioreactor/{get_unit_name()}/{experiment}/dosing_automation/duration", None, retain=True)

    class Failure(DosingAutomationJob):
        automation_name = "_test_failure"

        published_settings = {
            "duration": {"datatype": "float", "settable": True, "unit": "min"},
        }

        def __init__(self, exchange_volume_ml: float | str, **kwargs) -> None:
            super().__init__(**kwargs)
            raise exc.CalibrationError("Media pump calibration must be performed first.")

    with pytest.raises(exc.CalibrationError):
        with start_dosing_automation(
            "_test_failure", unit=get_unit_name(), experiment=experiment, exchange_volume_ml=10, duration=60
        ):
            pass

    assert_no_retained_message(f"pioreactor/{unit}/{experiment}/dosing_automation/duration")


def test_custom_dosing_automation_without_duration_setting_does_not_publish_duration() -> None:
    experiment = "test_custom_class_without_duration"

    class NaiveTurbidostat(DosingAutomationJob):
        automation_name = "_test_naive_turbidostat"
        published_settings = {
            "target_od": {"datatype": "float", "settable": True, "unit": "AU"},
        }

        def __init__(self, target_od: float, **kwargs: Any) -> None:
            super(NaiveTurbidostat, self).__init__(**kwargs)
            self.target_od = target_od

        def execute(self) -> None:
            if self.latest_normalized_od > self.target_od:
                self.execute_io_action(media_ml=1.0, waste_ml=1.0)

    with NaiveTurbidostat(
        unit=get_unit_name(),
        experiment=experiment,
        target_od=2.0,
        duration=10,
    ):
        assert_no_retained_message(f"pioreactor/{unit}/{experiment}/dosing_automation/duration")


@pytest.mark.usefixtures("fast_dosing_timers")
def test_dosing_automation_initial_values_for_volumes() -> None:
    exp = "test_dosing_automation_initial_values_for_volumes"

    with dosing_events_to_bioreactor_projector(unit, exp):
        with Silent(
            unit=unit,
            experiment=exp,
            alt_media_fraction=0.5,
            current_volume_ml=10.0,
            efflux_tube_volume_ml=15.0,
        ) as ca:
            assert ca.current_volume_ml == 10.0
            assert ca.efflux_tube_volume_ml == 15.0
            assert ca.alt_media_fraction == 0.5
            ca.execute_io_action(media_ml=1, alt_media_ml=0, waste_ml=1.0)
            assert wait_for(lambda: close(ca.current_volume_ml, 11.0), timeout=5.0)
            # Each progress event rounds stored fractions to four decimal places.
            assert wait_for(
                lambda: ca.alt_media_fraction == pytest.approx(5.0 / 11.0, abs=0.0001), timeout=5.0
            )


def test_dosing_automation_uses_stored_values_when_none_provided() -> None:
    exp = "test_dosing_automation_uses_stored_values_when_none_provided"

    bioreactor.set_bioreactor_value(exp, "current_volume_ml", 11.0)
    bioreactor.set_bioreactor_value(exp, "alt_media_fraction", 0.4545454545)

    with Silent(
        unit=unit,
        experiment=exp,
        alt_media_fraction=None,
        current_volume_ml=None,
        efflux_tube_volume_ml=16.0,
    ) as ca:
        assert ca.current_volume_ml == 11.0
        assert ca.efflux_tube_volume_ml == 16.0
        assert ca.alt_media_fraction == pytest.approx(0.4545)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_execute_io_action_splits_into_equal_rounds() -> None:
    experiment = "test_execute_io_action_splits_into_equal_rounds"
    calls: list[tuple[str, float]] = []

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_splits_into_equal_rounds"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("media", ml))
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("waste", ml))
            return ml

        def execute(self):
            return None

    with temporary_config_change(config, "dosing_automation.config", "max_subdose", "1.0"):
        with temporary_config_change(config, "dosing_automation.config", "waste_removal_multiplier", "2.0"):
            with StubAutomation(
                unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0
            ) as job:
                result = job.execute_io_action(media_ml=2.1, waste_ml=2.1)

    # 3 rounds of 0.7 mL, not 4 rounds of 0.525 mL
    assert [ml for name, ml in calls if name == "media"] == pytest.approx([0.7, 0.7, 0.7])
    assert [ml for name, ml in calls if name == "waste"] == pytest.approx([0.7, 1.4] * 3)
    assert result["media_ml"] == pytest.approx(2.1)
    assert result["waste_ml"] == pytest.approx(2.1)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_pausing_mid_exchange_cancels_the_rest_without_blocking() -> None:
    experiment = "test_pausing_mid_exchange_cancels_the_rest_without_blocking"
    calls: list[tuple[str, float]] = []

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_pausing_mid_exchange_cancels"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("media", ml))
            # the user pauses the automation while media is being added
            self.set_state(self.SLEEPING)
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("waste", ml))
            return ml

        def execute(self):
            return None

    with temporary_config_change(config, "dosing_automation.config", "max_subdose", "1.0"):
        with StubAutomation(unit=unit, experiment=experiment, duration=None, current_volume_ml=10.0) as job:
            started_at = time.monotonic()
            result = job.execute_io_action(media_ml=2.0, waste_ml=2.0)
            elapsed = time.monotonic() - started_at

            assert job.state == job.SLEEPING
            # resuming does not finish the old exchange
            job.set_state(job.READY)
            wait_for_automation_idle(job)

    assert elapsed < 2.0
    assert calls == [("media", 1.0)]
    assert result["media_ml"] == pytest.approx(1.0)
    assert result["waste_ml"] == pytest.approx(0.0)


@pytest.mark.usefixtures("fast_dosing_timers")
def test_overflow_check_uses_volume_tracked_during_the_exchange() -> None:
    experiment = "test_overflow_check_uses_volume_tracked_during_the_exchange"
    calls: list[tuple[str, float]] = []

    class StubAutomation(DosingAutomationJob):
        automation_name = "_test_overflow_check_tracked_volume"

        def add_media_to_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("media", ml))
            return ml

        def remove_waste_from_bioreactor(
            self, unit, experiment, ml, source_of_event, mqtt_client, logger, *, cancel_event: Event
        ) -> float:
            calls.append(("waste", ml))
            return ml

        def execute(self):
            return None

    start_ml = StubAutomation.MAX_VIAL_VOLUME_TO_STOP - 1.5
    with temporary_config_change(config, "dosing_automation.config", "max_subdose", "1.0"):
        with temporary_config_change(config, "dosing_automation.config", "waste_removal_multiplier", "0.0"):
            with StubAutomation(
                unit=unit,
                experiment=experiment,
                duration=None,
                current_volume_ml=start_ml,
                efflux_tube_volume_ml=StubAutomation.MAX_VIAL_VOLUME_TO_STOP - 0.6,
            ) as job:
                job.execute_io_action(media_ml=3.0, waste_ml=3.0)
                assert job.state == job.SLEEPING

    # waste only drains to the high efflux level, so the second round's media would overflow.
    # Nothing publishes volume updates here, so this needs the volume tracked during the exchange.
    # That round's waste is still removed before pausing.
    assert calls == [("media", 1.0), ("waste", 1.0), ("waste", 1.0)]


def test_pause_resume_does_not_revive_an_existing_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    with Silent(unit=unit, experiment="pause_resume_exchange", current_volume_ml=10) as job:
        original_remove = job.remove_waste_from_bioreactor
        start = MagicMock()
        monkeypatch.setattr("pioreactor.utils.mock.MockPWMOutputDevice.start", start)

        def pause_before_start(*, cancel_event: Event, **kwargs: Any) -> float:
            assert cancel_event is job._stop_pumping_event
            job.set_state(job.SLEEPING)
            job.set_state(job.READY)
            assert cancel_event.is_set()
            assert cancel_event is not job._stop_pumping_event
            return original_remove(cancel_event=cancel_event, **kwargs)

        monkeypatch.setattr(job, "remove_waste_from_bioreactor", pause_before_start)
        result = job.execute_io_action(waste_ml=1)
        assert result["waste_ml"] == 0
        assert not start.called
        assert job.state == job.READY
        with local_intermittent_storage("pwm_locks") as cache:
            assert installed_pump_pin("waste_pump") not in cache


def test_pump_failure_pauses_before_further_additions(monkeypatch: pytest.MonkeyPatch) -> None:
    additions: list[float] = []
    with Silent(unit=unit, experiment="failed_pump_pauses", current_volume_ml=10) as job:

        def add(**kwargs: Any) -> float:
            additions.append(kwargs["ml"])
            return kwargs["ml"]

        def fail(**kwargs: Any) -> float:
            raise exc.PWMLockedError("waste_pump: GPIO-13 is currently locked")

        monkeypatch.setattr(job, "add_media_to_bioreactor", add)
        monkeypatch.setattr(job, "remove_waste_from_bioreactor", fail)
        monkeypatch.setattr("pioreactor.background_jobs.dosing_automation.pause_between_subdoses", lambda: 0)
        with temporary_config_change(config, "dosing_automation.config", "max_subdose", "1"):
            with pytest.raises(exc.PWMLockedError, match="waste_pump: GPIO-13"):
                job.execute_io_action(media_ml=3, waste_ml=3)
        assert job.state == job.SLEEPING
        assert additions == [1]


def test_missing_pump_pauses_a_custom_automation_before_removing_waste() -> None:
    # Custom automations don't declare their pumps, so nothing checks them at startup.
    install_pumps([pump for pump in TEST_PUMPS if pump.role != "media"])
    removals: list[float] = []

    class CustomExchange(Silent):
        automation_name = "_test_custom_exchange"

        def remove_waste_from_bioreactor(self, **kwargs: Any) -> float:
            removals.append(kwargs["ml"])
            return kwargs["ml"]

    with CustomExchange(unit=unit, experiment="missing_pump_pauses", current_volume_ml=10) as job:
        with pytest.raises(exc.CalibrationError, match="No installed pump assigned to `media_pump`"):
            job.execute_io_action(media_ml=1, waste_ml=1)
        assert job.state == job.SLEEPING
        assert not removals


def test_event_runner_can_disconnect_itself_without_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = Event()
    with Silent(unit=unit, experiment="self_disconnect_runner", current_volume_ml=10) as job:

        def execute() -> None:
            job.clean_up()
            finished.set()

        monkeypatch.setattr(job, "execute", execute)
        job.trigger_run_once_from_event()
        assert finished.wait(3)
        assert wait_for(lambda: job._automation_runner is None, timeout=2)
        assert job.state == job.DISCONNECTED


def test_disconnect_drains_run_once_waiting_for_ready() -> None:
    from threading import Thread

    with Silent(unit=unit, experiment="disconnect_waiting_execution", current_volume_ml=10) as job:
        job.set_state(job.SLEEPING)
        runner = Thread(target=job.run_once, kwargs={"timeout": 30})
        runner.start()
        assert wait_for(lambda: job._automation_execution_lock.locked(), timeout=2)
        job.clean_up()
        runner.join(timeout=2)
        assert not runner.is_alive()
