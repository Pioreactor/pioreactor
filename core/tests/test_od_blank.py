# -*- coding: utf-8 -*-
import json
from types import SimpleNamespace
from types import TracebackType

import pytest
from pioreactor import pubsub
from pioreactor import structs
from pioreactor import whoami
from pioreactor.actions.od_blank import delete_od_blank
from pioreactor.actions.od_blank import od_blank
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.timing import current_utc_datetime


@pytest.mark.slow
def test_od_blank_saves_and_clears_cached_and_retained_means() -> None:
    unit = whoami.get_unit_name()
    experiment = "test_od_blank_saves_and_clears_cached_and_retained_means"
    topic = f"pioreactor/{unit}/{experiment}/od_blank/means"
    with temporary_config_change(config, "od_config.photodiode_channel", "1", "90"):
        output = od_blank(n_samples=10, experiment=experiment)
    assert "1" in output

    with local_persistent_storage("od_blank") as cache:
        assert json.loads(cache[experiment])["1"] == output["1"]

    message = pubsub.subscribe(topic, timeout=2)
    assert message is not None and message.retain
    assert json.loads(message.payload) == output

    delete_od_blank(unit, experiment)
    with local_persistent_storage("od_blank") as cache:
        assert experiment not in cache
    assert pubsub.subscribe(topic, timeout=0.5) is None


def test_clears_temporary_ir_led_reference_normalization_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.background_jobs.od_reading as od_reading_module

    experiment = "test_clears_temporary_ir_led_reference_normalization_cache"
    testing_experiment = whoami.get_testing_experiment_name()

    with local_persistent_storage("ir_led_reference_normalization") as cache:
        cache[testing_experiment] = "999.0"

    class FakeODStream:
        calibration_transformer = od_reading_module.ODCalibrationTransformer("photodiodes")
        device = SimpleNamespace(estimator_transformer=od_reading_module.NullEstimatorTransformer())

        def __init__(self) -> None:
            self._count = 0

        def __enter__(self) -> "FakeODStream":
            with local_persistent_storage("ir_led_reference_normalization") as cache:
                assert testing_experiment not in cache
                cache[testing_experiment] = "0.123"
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            exc: BaseException | None,
            _traceback: TracebackType | None,
        ) -> None:
            return None

        def __iter__(self) -> "FakeODStream":
            return self

        def __next__(self) -> structs.ODReadings:
            if self._count >= 7:
                raise StopIteration

            self._count += 1
            timestamp = current_utc_datetime()
            return structs.ODReadings(
                timestamp=timestamp,
                ods={
                    "2": structs.ODReading(
                        timestamp=timestamp,
                        angle="90",
                        od=0.2,
                        channel="2",
                        calibrated=0,
                    )
                },
            )

    def fake_start_photodiode_od_reading(*args: object, **kwargs: object) -> FakeODStream:
        assert kwargs["experiment"] == testing_experiment
        return FakeODStream()

    monkeypatch.setattr(od_reading_module, "start_photodiode_od_reading", fake_start_photodiode_od_reading)

    output = od_blank(n_samples=7, experiment=experiment)

    assert output == {"2": 0.2}
    with local_persistent_storage("ir_led_reference_normalization") as cache:
        assert testing_experiment not in cache


def test_od_blank_refuses_when_an_od_calibration_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    import pioreactor.background_jobs.od_reading as od_reading_module

    experiment = "test_od_blank_refuses_when_an_od_calibration_is_active"

    class FakeCalibratedODStream:
        calibration_transformer = od_reading_module.ODCalibrationTransformer("photodiodes")
        device = SimpleNamespace(estimator_transformer=od_reading_module.NullEstimatorTransformer())

        def __enter__(self) -> "FakeCalibratedODStream":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    FakeCalibratedODStream.calibration_transformer.models["2"] = object()  # type: ignore[assignment]
    monkeypatch.setattr(
        od_reading_module, "start_photodiode_od_reading", lambda *args, **kwargs: FakeCalibratedODStream()
    )

    with pytest.raises(ValueError, match="incompatible with an active OD calibration"):
        od_blank(n_samples=7, experiment=experiment)

    with local_persistent_storage("od_blank") as cache:
        assert experiment not in cache
