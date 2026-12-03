# -*- coding: utf-8 -*-
# test_od_reading.py
import signal as signal_module
import time
from collections.abc import Iterator
from contextlib import contextmanager
from queue import Queue
from threading import Event
from typing import Any

import numpy as np
import pioreactor.background_jobs.od_reading as od_reading_module
import pytest
from msgspec.json import decode
from msgspec.json import encode
from pioreactor import exc
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.actions.led_intensity import ALL_LED_CHANNELS
from pioreactor.actions.led_intensity import is_led_channel_locked
from pioreactor.background_jobs.od_reading import ADCReader
from pioreactor.background_jobs.od_reading import average_over_od_readings
from pioreactor.background_jobs.od_reading import average_over_raw_pd_readings
from pioreactor.background_jobs.od_reading import CachedBlankTransformer
from pioreactor.background_jobs.od_reading import CachedEstimatorTransformer
from pioreactor.background_jobs.od_reading import click_od_reading
from pioreactor.background_jobs.od_reading import NullEstimatorTransformer
from pioreactor.background_jobs.od_reading import ODCalibrationTransformer
from pioreactor.background_jobs.od_reading import ODReader
from pioreactor.background_jobs.od_reading import photodiode_signal_scale
from pioreactor.background_jobs.od_reading import PhotodiodeIrLedReferenceTrackerStaticInit
from pioreactor.background_jobs.od_reading import PhotodiodeIrLedReferenceTrackerUnitInit
from pioreactor.background_jobs.od_reading import PhotodiodeODDevice
from pioreactor.background_jobs.od_reading import PhotodiodeODReader
from pioreactor.background_jobs.od_reading import start_photodiode_od_reading
from pioreactor.calibrations import load_active_calibration
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.config import temporary_config_changes
from pioreactor.exc import JobPresentError
from pioreactor.pubsub import collect_all_logs_of_level
from pioreactor.pubsub import create_client
from pioreactor.pubsub import subscribe
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.adcs import ADS1114_ADC
from pioreactor.utils.adcs import ADS1115_ADC
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.od_fusion import compute_fused_od
from pioreactor.utils.od_fusion import fit_fusion_model
from pioreactor.utils.od_fusion import FUSION_ANGLES
from pioreactor.utils.timing import catchtime
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_unit_name

from .utils import wait_for


def _photodiode_outputs(readings: structs.PhotodiodeODReadings) -> dict[pt.PdChannel, structs.ODSignal]:
    return {
        channel: structs.ODSignal(
            name=reading.angle, angle=reading.angle, scale=photodiode_signal_scale(reading.ir_led_intensity)
        )
        for channel, reading in readings.ods.items()
    }


class _PhotodiodeCalibration:
    """Apply the OD job's calibration transformer to photodiode readings, as the job does."""

    def __init__(self, calibration: structs.ODCalibration) -> None:
        self.transformer = ODCalibrationTransformer("photodiodes")
        outputs = {
            calibration.pd_channel: structs.ODSignal(
                name=calibration.angle,
                angle=calibration.angle,
                scale=photodiode_signal_scale(calibration.ir_led_intensity),
            )
        }
        self.transformer.hydrate(calibration, outputs)

    def __call__(self, readings: structs.PhotodiodeODReadings) -> structs.ODReadings:
        device_readings = structs.ODDeviceReadings(
            timestamp=readings.timestamp,
            values={channel: reading.od for channel, reading in readings.ods.items()},
        )
        published, _ = self.transformer(device_readings, _photodiode_outputs(readings))
        return structs.ODReadings(timestamp=readings.timestamp, ods=published)


def make_channels(channel1: str | None, channel2: str | None) -> dict[str, str | None]:
    channels: dict[str, str | None] = {}
    if channel1 is not None:
        channels["1"] = channel1
    if channel2 is not None:
        channels["2"] = channel2
    return channels


def pause(n=1) -> None:
    time.sleep(n * 0.25)


def _poly_curve(coefficients: list[float]) -> structs.PolyFitCoefficients:
    return structs.PolyFitCoefficients(coefficients=coefficients)


def _build_fusion_estimator() -> structs.ODFusionEstimator:
    concentrations = [0.1, 0.2, 0.4, 0.8]
    records: list[tuple[pt.PdAngle, float, float]] = []
    for idx, angle in enumerate(FUSION_ANGLES, start=1):
        for concentration in concentrations:
            reading = concentration * (1 + 0.1 * idx) + 0.01
            records.append((angle, concentration, reading))
    fit = fit_fusion_model(records)
    return structs.ODFusionEstimator(
        created_at=current_utc_datetime(),
        calibrated_on_pioreactor_unit=get_unit_name(),
        estimator_name="test_fusion",
        recorded_data=fit.recorded_data,
        ir_led_intensity=80.0,
        angles=list(FUSION_ANGLES),
        mu_splines=fit.mu_splines,
        sigma_splines_log=fit.sigma_splines_log,
        min_logc=fit.min_logc,
        max_logc=fit.max_logc,
        sigma_floor=fit.sigma_floor,
    )


def _build_readings_for_concentration(concentration: float) -> dict[pt.PdAngle, float]:
    readings: dict[pt.PdAngle, float] = {}
    for idx, angle in enumerate(FUSION_ANGLES, start=1):
        readings[angle] = concentration * (1 + 0.1 * idx) + 0.01
    return readings


def _build_od_readings(readings_by_angle: dict[pt.PdAngle, float]) -> structs.PhotodiodeODReadings:
    timestamp = current_utc_datetime()
    channel_map: dict[pt.PdAngle, pt.PdChannel] = {
        "45": "1",
        "90": "2",
        "135": "3",
    }
    ods: dict[pt.PdChannel, structs.RawODReading] = {}
    for angle, reading in readings_by_angle.items():
        channel = channel_map[angle]
        ods[channel] = structs.RawODReading(
            timestamp=timestamp,
            angle=angle,
            od=reading,
            channel=channel,
            ir_led_intensity=80.0,
        )
    return structs.PhotodiodeODReadings(timestamp=timestamp, ods=ods)


def test_sin_regression_exactly_60hz() -> None:
    freq = 60
    N = 32
    C = 10.0
    A = 2.0
    phi = 1.0
    x = [i / N for i in range(N)]
    y = [C + A * np.sin(freq * 2 * np.pi * _x + phi) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])
    (C_, A_, phi_), _ = adc_reader._sin_regression_with_known_freq(x, y, freq)
    assert isinstance(A, float)
    assert isinstance(phi, float)
    assert C_ == pytest.approx(C, abs=0.15)
    assert A_ == pytest.approx(A, abs=0.15)
    assert phi_ == pytest.approx(phi, abs=0.15)


def test_duplicate_start_photodiode_od_reading_fails_before_adc_reader_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = "test_duplicate_start_photodiode_od_reading_fails_before_adc_reader_construction"

    with start_photodiode_od_reading({"1": "90"}, interval=10.0, fake_data=True, experiment=experiment):

        def fail_if_constructed(*args: object, **kwargs: object) -> object:
            raise AssertionError("ADCReader should not be constructed on duplicate od_reading start.")

        monkeypatch.setattr(od_reading_module, "ADCReader", fail_if_constructed)

        with pytest.raises(JobPresentError):
            start_photodiode_od_reading({"1": "90"}, interval=10.0, fake_data=True, experiment=experiment)


def test_fake_data_sampling_does_not_wait_for_hardware_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_sleep(_seconds: float) -> None:
        raise AssertionError("Fake ADC sampling should not wait for hardware anti-aliasing timing.")

    monkeypatch.setattr(od_reading_module, "sleep", fail_sleep)

    with start_photodiode_od_reading(
        make_channels("90", "REF"),
        interval=None,
        fake_data=True,
        calibration=False,
        estimator=False,
    ) as od:
        assert od.record() is not None


def test_sin_regression_exactly_50hz() -> None:
    freq = 50
    N = 32
    C = 10.0
    A = 2.0
    phi = 0.2
    x = [i / N for i in range(N)]
    y = [C + A * np.sin(freq * 2 * np.pi * _x + phi) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])

    (C_, A_, phi_), _ = adc_reader._sin_regression_with_known_freq(x, y, freq)
    assert isinstance(A, float)
    assert isinstance(phi, float)
    assert C_ == pytest.approx(C, abs=0.15)
    assert A_ == pytest.approx(A, abs=0.15)
    assert phi_ == pytest.approx(phi, abs=0.15)


def test_sin_regression_preserves_phase_quadrant() -> None:
    freq = 50
    phase = 2.5
    x = [i / 37 for i in range(37)]
    y = [10.0 + 2.0 * np.sin(freq * 2 * np.pi * _x + phase) for _x in x]

    adc_reader = ADCReader(channels=[])

    (_, _, phase_), _ = adc_reader._sin_regression_with_known_freq(x, y, freq)

    assert phase_ == pytest.approx(phase)


def test_sin_regression_estimator_is_consistent() -> None:
    freq = 60

    N = 40_000
    C = 0.1
    A = 0.01
    phi = 1.0

    x = [i / N for i in range(N)]
    y = [C + A * np.sin(freq * 2 * np.pi * _x + phi) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])

    (C_, A_, phi_), _ = adc_reader._sin_regression_with_known_freq(x, y, freq)
    assert C_ == pytest.approx(C, rel=5e-2, abs=1e-3)
    assert A_ == pytest.approx(A, rel=5e-2, abs=1e-2)
    assert phi_ == pytest.approx(phi, rel=5e-2, abs=0.2)

    N = N * 4

    x = [i / N for i in range(N)]
    y = [C + A * np.sin(freq * 2 * np.pi * _x + phi) + 0.1 * np.random.randn() for _x in x]

    (C_, A_, phi_), _ = adc_reader._sin_regression_with_known_freq(x, y, freq)
    assert C_ == pytest.approx(C, rel=2.5e-2, abs=5e-4)
    assert A_ == pytest.approx(A, rel=2.5e-2, abs=5e-3)
    assert phi_ == pytest.approx(phi, rel=2.5e-2, abs=0.1)


def test_fused_od_updates_with_estimator() -> None:
    estimator = _build_fusion_estimator()
    readings_by_angle = _build_readings_for_concentration(0.2)
    raw_readings = _build_od_readings(readings_by_angle)
    expected = compute_fused_od(estimator, readings_by_angle)
    assert isinstance(expected, float)
    estimator_transformer = CachedEstimatorTransformer()
    estimator_transformer.hydrate_estimator(estimator)
    channel_angle_map: dict[pt.PdChannel, pt.PdAngle] = {"1": "45", "2": "90", "3": "135"}

    with PhotodiodeODReader(
        lambda: PhotodiodeODDevice(
            channel_angle_map,
            interval=None,
            unit=get_unit_name(),
            experiment="test_fused_od_updates_with_estimator",
            adc_reader=ADCReader(channels=list(channel_angle_map.keys()), fake_data=True, dynamic_gain=False),
            estimator_transformer=estimator_transformer,
        ),
        unit=get_unit_name(),
        experiment="test_fused_od_updates_with_estimator",
        interval=None,
    ) as reader:
        fused_od = reader.device.estimator_transformer(raw_readings)
        if fused_od is not None:
            reader.od_fused = fused_od
        assert reader.od_fused is not None
        assert reader.od_fused.od_fused == pytest.approx(expected)


def test_fused_od_skips_when_angle_missing() -> None:
    estimator = _build_fusion_estimator()
    readings_by_angle = _build_readings_for_concentration(0.2)
    readings_by_angle.pop("90")
    raw_readings = _build_od_readings(readings_by_angle)
    estimator_transformer = CachedEstimatorTransformer()
    estimator_transformer.hydrate_estimator(estimator)
    channel_angle_map: dict[pt.PdChannel, pt.PdAngle] = {"1": "45", "2": "90", "3": "135"}

    with PhotodiodeODReader(
        lambda: PhotodiodeODDevice(
            channel_angle_map,
            interval=None,
            unit=get_unit_name(),
            experiment="test_fused_od_skips_when_angle_missing",
            adc_reader=ADCReader(channels=list(channel_angle_map.keys()), fake_data=True, dynamic_gain=False),
            estimator_transformer=estimator_transformer,
        ),
        unit=get_unit_name(),
        experiment="test_fused_od_skips_when_angle_missing",
        interval=None,
    ) as reader:
        fused_od = reader.device.estimator_transformer(raw_readings)
        if fused_od is not None:
            reader.od_fused = fused_od
        assert reader.od_fused is None


def test_fused_od_errors_when_ir_led_intensity_differs_from_estimator() -> None:
    estimator = _build_fusion_estimator()
    readings_by_angle = _build_readings_for_concentration(0.2)
    raw_readings = _build_od_readings(readings_by_angle)
    estimator_transformer = CachedEstimatorTransformer()
    estimator_transformer.hydrate_estimator(estimator)

    for reading in raw_readings.ods.values():
        reading.ir_led_intensity = 70.0

    with pytest.raises((exc.CalibrationError, exc.EstimatorError), match="IR LED intensity"):
        estimator_transformer(raw_readings)


def test_record_handles_estimator_ir_led_intensity_mismatch() -> None:
    estimator = _build_fusion_estimator()
    estimator_transformer = CachedEstimatorTransformer()
    estimator_transformer.hydrate_estimator(estimator)
    channel_angle_map: dict[pt.PdChannel, pt.PdAngle] = {"1": "45", "2": "90", "3": "135"}

    with PhotodiodeODReader(
        lambda: PhotodiodeODDevice(
            channel_angle_map,
            interval=None,
            unit=get_unit_name(),
            experiment="test_record_handles_estimator_ir_led_intensity_mismatch",
            adc_reader=ADCReader(channels=list(channel_angle_map.keys()), fake_data=True, dynamic_gain=False),
            estimator_transformer=estimator_transformer,
        ),
        unit=get_unit_name(),
        experiment="test_record_handles_estimator_ir_led_intensity_mismatch",
        interval=None,
    ) as reader:
        reader.set_ir_led_intensity(estimator.ir_led_intensity - 10.0)
        od_readings = reader.record()
        assert od_readings is not None
        assert reader.od_fused is None


def test_sin_regression_all_zeros_should_return_zeros() -> None:
    import numpy as np

    with np.errstate(all="raise"):
        adc_reader = ADCReader(channels=[])

        (C, A, phi), AIC = adc_reader._sin_regression_with_known_freq(
            [i / 25 for i in range(25)], [0] * 25, 60
        )
        assert C == 0
        assert A == 0
        assert np.isinf(AIC)


def test_sin_regression_with_decreasing_signal() -> None:
    # the IR led warms up over the duration, which decreases the signal (looks linear). We should still get a value closer to average.
    import numpy as np

    x = [
        0.0008298440370708704,
        0.021651222021318972,
        0.04314119496848434,
        0.06425559404306114,
        0.08625895204022527,
        0.10757809097412974,
        0.1286022289423272,
        0.15018110803794116,
        0.1714978510281071,
        0.19339219899848104,
        0.2149411819409579,
        0.2360574039630592,
        0.25775998004246503,
        0.27918078599032015,
        0.30000732000917196,
        0.32172468898352236,
        0.34277611901052296,
        0.36466900794766843,
        0.386212470009923,
        0.4071048899786547,
        0.4289396540261805,
        0.4501034809509292,
        0.47221486002672464,
        0.49366644700057805,
        0.5148165229475126,
        0.5366985789733008,
        0.558002406032756,
        0.5789992519421503,
        0.6005703710252419,
        0.6218597700353712,
        0.643724118010141,
        0.665215183980763,
        0.6863259370438755,
        0.7080741389654577,
        0.7294300489593297,
        0.7501914779422805,
        0.7718503050273284,
        0.7929848609492183,
        0.81479524995666,
        0.8362971489550546,
        0.8571722250198945,
        0.8789658440509811,
    ]
    y = [
        2532.0,
        2531.0,
        2529.0,
        2526.0,
        2525.0,
        2525.0,
        2523.0,
        2524.0,
        2523.0,
        2522.0,
        2521.0,
        2521.0,
        2520,
        2518,
        2517,
        2517,
        2516,
        2515,
        2514,
        2512,
        2511,
        2510,
        2510,
        2510,
        2509,
        2508,
        2508,
        2507,
        2507,
        2506,
        2507,
        2507,
        2505,
        2505,
        2504,
        2503,
        2503,
        2502,
        2502,
        2501,
        2500,
        2500,
    ]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), AIC = adc_reader._sin_regression_with_known_freq(x, y, 60)
    assert abs(C - np.mean(y)) < 5


def test_sin_regression_with_stable_signal() -> None:
    # like the test sin_regression_with_decreasing_signal, but we kept the IR LED on so it's stabilized
    import numpy as np

    x2 = [
        0.0008372400188818574,
        0.021714452072046697,
        0.04315682000014931,
        0.0643049170030281,
        0.08630915998946875,
        0.10759199701715261,
        0.12866321904584765,
        0.150232566986233,
        0.17160384100861847,
        0.19345522008370608,
        0.21494654600974172,
        0.2361216749995947,
        0.2578482620883733,
        0.279326880001463,
        0.3000860180472955,
        0.3219419290544465,
        0.3429933590814471,
        0.36488588398788124,
        0.3864633560879156,
        0.4075205160770565,
        0.43016210407949984,
        0.45042379410006106,
        0.47266907908488065,
        0.4941541040316224,
        0.5151724610477686,
        0.537163631990552,
        0.5584422500105575,
        0.5794853990664706,
        0.6010359440697357,
        0.6222718540811911,
        0.6442805770784616,
        0.6657215390587226,
        0.686848073033616,
        0.7084880460752174,
        0.7299391120905057,
        0.7506692920578644,
        0.7722554620122537,
        0.7935136629967019,
        0.8153043130878359,
        0.8368472020374611,
        0.8576910280389711,
        0.879548761062324,
    ]

    y2 = [
        2369.0,
        2370,
        2371,
        2371,
        2371,
        2370,
        2372,
        2370,
        2370,
        2371,
        2370,
        2370,
        2372,
        2371,
        2371,
        2370,
        2373,
        2372,
        2371,
        2373,
        2373,
        2371,
        2372,
        2371,
        2370,
        2373,
        2372,
        2372,
        2372,
        2371,
        2371,
        2372,
        2371,
        2371,
        2371,
        2371,
        2371,
        2371,
        2370,
        2370,
        2370,
        2370,
    ]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), AIC = adc_reader._sin_regression_with_known_freq(x2, y2, 60)
    assert abs(C - np.mean(y2)) < 5


def test_sin_regression_real_data_and_that_60hz_is_the_minimum() -> None:
    y = [
        8694.0,
        8622.0,
        8587.0,
        8537.0,
        8533.0,
        8529.0,
        8556.0,
        8582.0,
        8698.0,
        8734.0,
        8841.0,
        8980.0,
        9005.0,
        9050.0,
        9077.0,
        9091.0,
        9107.0,
        9118.0,
        9102.0,
        9037.0,
        9006.0,
        8893.0,
        8855.0,
        8755.0,
        8597.0,
        8565.0,
    ]
    x = [
        6.849016062915325e-05,
        0.03225604514591396,
        0.06504625407978892,
        0.09745802800171077,
        0.13046979811042547,
        0.1631201640702784,
        0.19538412615656853,
        0.22827485506422818,
        0.2607731909956783,
        0.29389490908943117,
        0.3266107430681586,
        0.35897407913580537,
        0.39195163105614483,
        0.42453178903087974,
        0.45695877098478377,
        0.48978127096779644,
        0.5222139300312847,
        0.5552757519762963,
        0.5879572120029479,
        0.6202454441227019,
        0.6531873710919172,
        0.6857172690797597,
        0.7188976851757616,
        0.751680811168626,
        0.7840821680147201,
        0.8170840430539101,
    ]

    adc_reader = ADCReader(channels=[])
    (C, A, phi), AIC_60 = adc_reader._sin_regression_with_known_freq(x, y, 60)
    assert abs(C - np.mean(y)) < 10

    for i in range(2, 75):
        # skip i=32, noise
        if i == 32:
            continue

        (C, A, phi), AIC_i = adc_reader._sin_regression_with_known_freq(x, y, i)
        assert AIC_i >= AIC_60


def test_sin_regression_real_data_and_that_60hz_is_the_minimum2() -> None:
    y = [
        6393.0,
        6470.0,
        6523.0,
        6373.0,
        6375.0,
        6234.0,
        6147.0,
        6283.0,
        6264.0,
        6206.0,
        6276.0,
        6070.0,
        6047.0,
        6018.0,
        6162.0,
        6323.0,
        6044.0,
        5887.0,
        6100.0,
        6032.0,
        5988.0,
        6021.0,
        6043.0,
        6189.0,
        6299.0,
        6279.0,
    ]
    x = [
        0.011080539086833596,
        0.043024661019444466,
        0.07600112399086356,
        0.10825863108038902,
        0.14143993705511093,
        0.17404911015182734,
        0.2063259920105338,
        0.2390361011493951,
        0.2709076199680567,
        0.30479230894707143,
        0.337737939087674,
        0.3699464879464358,
        0.40293430513702333,
        0.4354570710565895,
        0.4678043171297759,
        0.5005605730693787,
        0.5329271419905126,
        0.5661279789637774,
        0.5986463711597025,
        0.6308952320832759,
        0.6638960181735456,
        0.6964425339829177,
        0.7295078509487212,
        0.7623454600106925,
        0.7947157791350037,
        0.8276583361439407,
    ]

    adc_reader = ADCReader(channels=[])
    (C, A, phi), AIC_60 = adc_reader._sin_regression_with_known_freq(x, y, 60)
    assert abs(C - np.mean(y)) < 10

    for i in range(2, 75):
        if i == 30 or i == 31 or i == 62:
            continue

        (C_, _, _), AIC_i = adc_reader._sin_regression_with_known_freq(x, y, i)

        assert AIC_i >= AIC_60, i


def test_sin_regression_constant_should_return_constant() -> None:
    adc_reader = ADCReader(channels=[])

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq([i / 25 for i in range(25)], [1.0] * 25, 60)
    assert C == 1.0
    assert abs(A - 0.0) < 1e-10  # type: ignore


def test_sin_regression_with_linear_change_should_return_close_to_mean() -> None:
    adc_reader = ADCReader(channels=[])

    y = [float(i) for i in range(25)]

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq([i / 25 for i in range(25)], y, 60)
    assert np.abs(C - np.mean(y)) < 0.001


def test_sin_regression_with_slightly_lower_frequency() -> None:
    # https://electronics.stackexchange.com/questions/57878/how-precise-is-the-frequency-of-the-ac-electricity-network
    actual_freq = 59.5

    x = [i / 25 for i in range(25)]
    y = [10 + np.sin(actual_freq * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq(x, y, 60)
    assert np.abs(C - 10) < 0.1


def test_sin_regression_with_slightly_higher_frequency_but_correct_freq_has_better_fit() -> None:
    # https://electronics.stackexchange.com/questions/57878/how-precise-is-the-frequency-of-the-ac-electricity-network
    actual_freq = 60.5

    x = [i / 25 for i in range(25)]
    y = [10 + np.sin(actual_freq * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])

    (C_60, A, phi), aic_60 = adc_reader._sin_regression_with_known_freq(x, y, 60)
    assert np.abs(C_60 - 10) < 0.1

    (C_61, A, phi), aic_61 = adc_reader._sin_regression_with_known_freq(x, y, actual_freq)
    assert aic_61 < aic_60  # lower is better


def test_sin_regression_with_strong_penalizer() -> None:
    adc_reader = ADCReader(channels=[])

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq(
        [i / 25 for i in range(25)], [100] * 25, 60, prior_C=125, penalizer_C=1_000_000
    )
    assert abs(C - 125) < 0.01


def test_simple_trimmed_mean_with_prior() -> None:
    adc_reader = ADCReader(channels=[])
    y = [1.0, 2.0, 100.0, 3.0, 4.0]
    expected = (3 * 3.0 + 3 * 10.0) / (3 + 3)
    assert adc_reader._simple_trimmed_mean_with_prior(y, prior_C=10.0, penalizer_C=3.0) == pytest.approx(
        expected
    )


@pytest.mark.parametrize("adc_type", [ADS1114_ADC, ADS1115_ADC])
@pytest.mark.parametrize("use_dark_offsets", [True, False])
def test_dark_offset_preserves_voltage_across_gain_changes(
    monkeypatch: pytest.MonkeyPatch,
    adc_type: type[ADS1114_ADC] | type[ADS1115_ADC],
    use_dark_offsets: bool,
) -> None:
    reader = ADCReader(channels=["1"], fake_data=True, dynamic_gain=False)
    # Exercise real gain-dependent conversions without opening an I2C connection.
    adc = object.__new__(adc_type)
    adc.gain = 16.0
    monkeypatch.setattr(adc, "read_from_channel", lambda: adc.from_voltage_to_raw_precise(0.11))
    reader.adcs["1"] = adc
    reader.most_appropriate_AC_hz = None

    with temporary_config_change(config, "od_reading.config", "use_dark_offsets", str(use_dark_offsets)):
        reader.set_offsets({"1": structs.RawPDReading(channel="1", reading=0.01)})

    for gain in (16.0, 1.0, 4.0, 16.0):
        adc.gain = gain
        assert reader.take_reading()["1"].reading == pytest.approx(0.10 if use_dark_offsets else 0.11)


def test_take_reading_uses_penalized_trimmed_mean_without_an_ac_frequency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adc_reader = ADCReader(
        channels=["1"],
        fake_data=True,
        dynamic_gain=False,
        penalizer=2.0,
        oversampling_count=5,
    )
    adc_reader.most_appropriate_AC_hz = None
    calls: list[tuple[list[float], float | None, float | None]] = []

    monkeypatch.setattr(od_reading_module, "sleep", lambda _: None)
    monkeypatch.setattr(adc_reader.adcs["1"], "read_from_channel", lambda: 1.0)
    monkeypatch.setattr(adc_reader, "_check_if_over_max", lambda _: None)

    def record_trimmed_mean_call(
        readings: list[float],
        prior_C: float | None = None,
        penalizer_C: float | None = 0,
    ) -> float:
        calls.append((readings, prior_C, penalizer_C))
        return 1.0

    monkeypatch.setattr(adc_reader, "_simple_trimmed_mean_with_prior", record_trimmed_mean_call)

    adc_reader.take_reading()

    assert calls == [([1.0] * 5, None, 10.0)]


def test_adc_overvoltage_safety_does_not_require_an_assigned_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    led_calls: list[tuple[dict[str, float], dict[str, object]]] = []
    published: list[tuple[str, int]] = []
    signals: list[tuple[int, signal_module.Signals]] = []

    def raise_not_assigned(_: str) -> str:
        raise exc.NotAssignedAnExperimentError("not assigned")

    def record_led_intensity(intensities: dict[str, float], **kwargs: object) -> None:
        led_calls.append((intensities, kwargs))

    monkeypatch.setattr(od_reading_module.whoami, "get_unit_name", lambda: "unit1")
    monkeypatch.setattr(
        od_reading_module.whoami,
        "get_assigned_experiment_name",
        raise_not_assigned,
    )
    monkeypatch.setattr(od_reading_module.led_utils, "led_intensity", record_led_intensity)
    monkeypatch.setattr(
        od_reading_module,
        "publish",
        lambda topic, payload: published.append((topic, payload)),
    )
    monkeypatch.setattr(
        od_reading_module.os,
        "kill",
        lambda pid, sig: signals.append((pid, sig)),
    )
    adc_reader = ADCReader(channels=[])

    with local_intermittent_storage("led_locks") as cache:
        for channel in ALL_LED_CHANNELS:
            cache[channel] = "od_reading"

    adc_reader._check_if_over_max(3.21)

    with local_intermittent_storage("led_locks") as cache:
        assert all(cache.get(channel) is None for channel in ALL_LED_CHANNELS)

    assert led_calls == [
        (
            {channel: 0.0 for channel in ALL_LED_CHANNELS},
            {
                "source_of_event": "ADCReader",
                "unit": "unit1",
                "experiment": "$experiment",
                "verbose": True,
            },
        )
    ]
    assert published == [
        (
            "pioreactor/unit1/$experiment/monitor/commands/blink_error",
            od_reading_module.error_codes.ADC_INPUT_TOO_HIGH,
        )
    ]
    assert signals == [(od_reading_module.os.getpid(), signal_module.SIGTERM)]


def test_ADC_picks_to_correct_freq() -> None:
    actual_freq = 50.0

    x = [i / 25 + 0.005 * np.random.randn() for i in range(25)]
    y = [10 + np.sin(actual_freq * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=["1"])

    best_freq = adc_reader.determine_most_appropriate_AC_hz({"1": x}, {"1": y})
    assert best_freq == actual_freq

    actual_freq = 60.0

    x = [i / 25 + 0.005 * np.random.randn() for i in range(25)]
    y = [2 + np.sin(actual_freq * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=["1"])

    best_freq = adc_reader.determine_most_appropriate_AC_hz({"1": x}, {"1": y})
    assert best_freq == actual_freq


def test_ADC_picks_to_correct_freq_even_if_slight_noise_in_freq() -> None:
    actual_freq = 50.0

    x = [i / 25 + 0.005 * np.random.randn() for i in range(25)]
    y = [10 + np.sin((actual_freq + 0.2) * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=["1"])

    best_freq = adc_reader.determine_most_appropriate_AC_hz({"1": x}, {"1": y})
    assert best_freq == actual_freq


def test_ADC_picks_exact_frequency_for_perfect_signal() -> None:
    actual_freq = 50.0
    # Use a non-aliased sample grid so the linear solve is non-singular.
    x = [i / 29 for i in range(29)]
    y = [10.0 + np.sin(actual_freq * 2 * np.pi * _x + 0.3) for _x in x]

    adc_reader = ADCReader(channels=["1"])

    best_freq = adc_reader.determine_most_appropriate_AC_hz({"1": x}, {"1": y})
    assert best_freq == actual_freq


def test_error_thrown_if_wrong_angle() -> None:
    with pytest.raises(ValueError):
        start_photodiode_od_reading(make_channels("100", "135"), fake_data=True, experiment="test_error_thrown_if_wrong_angle")  # type: ignore

    with pytest.raises(ValueError):
        start_photodiode_od_reading(make_channels("100", None), fake_data=True, experiment="test_error_thrown_if_wrong_angle")  # type: ignore

    with pytest.raises(ValueError):
        start_photodiode_od_reading(make_channels("135", "99"), fake_data=True, experiment="test_error_thrown_if_wrong_angle")  # type: ignore

    with pytest.raises(ValueError):
        start_photodiode_od_reading(make_channels("100", "REF"), fake_data=True, experiment="test_error_thrown_if_wrong_angle")  # type: ignore

    st = start_photodiode_od_reading(
        make_channels("135", "90"), fake_data=True, experiment="test_error_thrown_if_wrong_angle"
    )
    st.clean_up()


def test_sin_regression_penalizer_C_is_independent_of_scale_of_observed_values() -> None:
    freq = 60
    C_True = 10
    x = [i / 25 for i in range(25)]
    y = [C_True + 2 * np.sin(freq * 2 * np.pi * _x) + 0.1 * np.random.randn() for _x in x]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq(x, y, freq, prior_C=12, penalizer_C=10.0)
    ratio = C / C_True

    # scale everything by 10
    factor = 10
    y = [factor * y_ for y_ in y]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), _ = adc_reader._sin_regression_with_known_freq(
        x, y, freq, prior_C=factor * 12, penalizer_C=10.0
    )
    assert np.abs(C / (factor * C_True) - ratio) < 0.01


def test_sin_regression_all_negative() -> None:
    freq = 60
    x = [i / 25 for i in range(25)]
    y = [-2.0 for _x in x]

    adc_reader = ADCReader(channels=[])

    (C, A, phi), AIC = adc_reader._sin_regression_with_known_freq(x, y, freq)
    assert C == -2
    assert AIC == -float("inf")


@pytest.mark.slow
def test_simple_API() -> None:
    od_job = start_photodiode_od_reading(
        make_channels("90", "REF"), interval=100_000, fake_data=True, calibration=False
    )

    for led_int in range(5, 70, 15):
        time.sleep(2)
        od_job.set_ir_led_intensity(led_int)
        od_job.device.start_ir_led()
        assert od_job.ir_led_intensity == led_int
        results = od_job.record()
        assert results is not None
        assert list(results.ods.keys()) == ["1"]

    od_job.clean_up()


def test_ability_to_be_iterated() -> None:
    od_stream = start_photodiode_od_reading(
        make_channels("90", "REF"),
        interval=0.01,
        fake_data=True,
        experiment="test_ability_to_be_iterated",
        calibration=False,
        estimator=False,
    )
    results = []

    for i, reading in enumerate(od_stream):
        results.append(reading)
        if i == 5:
            break

    assert len(results) > 0
    assert results[0].timestamp < results[1].timestamp < results[2].timestamp
    assert results[-1] == od_stream.ods
    assert od_stream.od1 == od_stream.ods.ods["1"]
    od_stream.clean_up()


def test_add_pre_read_callback() -> None:
    def cb(od_job):
        od_job.set_ir_led_intensity(15)

    ODReader.add_pre_read_callback(cb)

    od = start_photodiode_od_reading(make_channels("45", "REF"), interval=0.01, fake_data=True)
    assert wait_for(lambda: od.ir_led_intensity == 15, timeout=1.0)
    od.clean_up()

    # clear it again.
    ODReader._pre_read.clear()


@pytest.mark.slow
def test_add_post_read_callback() -> None:
    def cb(self, batched_readings, *args):
        self.logger.critical(f"{batched_readings=}")

    ODReader.add_post_read_callback(cb)

    with collect_all_logs_of_level(
        "CRITICAL", experiment="test_add_post_read_callback", unit="test"
    ) as bucket:
        od = start_photodiode_od_reading(
            make_channels("45", "REF"),
            interval=1,
            fake_data=True,
            experiment="test_add_post_read_callback",
            unit="test",
        )
        pause(25)
        od.clean_up()
        assert len(bucket) > 0

    # clear it again.
    ODReader._post_read.clear()


def test_outliers_are_removed_in_sin_regression() -> None:
    freq = 60
    x = [
        6.973999552428722e-05,
        0.03355777799151838,
        0.06766039799549617,
        0.1013846330170054,
        0.13573287799954414,
        0.1696973209909629,
        0.2032879629987292,
        0.23748631199123338,
        0.27130481801577844,
        0.3057407700107433,
        0.33978755699354224,
        0.373446949000936,
        0.40773284900933504,
        0.4416320839955006,
        0.4753085080010351,
        0.5095541480113752,
        0.5434022890112828,
        0.5778828249895014,
        0.6119594550109468,
        0.6456623889971524,
        0.679938810004387,
        0.7139212219917681,
        0.7484785279957578,
        0.7826525020063855,
        0.8165176229958888,
    ]
    adc_reader = ADCReader(channels=[])

    y_with_outlier = [
        11321.0,
        249.0,
        180.0,
        123.0,
        160.0,
        125.0,
        59.0,
        96.0,
        105.0,
        177.0,
        213.0,
        184.0,
        237.0,
        264.0,
        304.0,
        325.0,
        295.0,
        307.0,
        295.0,
        396.0,
        336.0,
        252.0,
        207.0,
        118.0,
        100.0,
    ]
    (C1, A, phi), _ = adc_reader._sin_regression_with_known_freq(x, y_with_outlier, freq)

    y_without_outlier = [
        211.0,
        249.0,
        180.0,
        123.0,
        160.0,
        125.0,
        59.0,
        96.0,
        105.0,
        177.0,
        213.0,
        184.0,
        237.0,
        264.0,
        304.0,
        325.0,
        295.0,
        307.0,
        295.0,
        396.0,
        336.0,
        252.0,
        207.0,
        118.0,
        100.0,
    ]
    (C2, A, phi), _ = adc_reader._sin_regression_with_known_freq(x, y_without_outlier, freq)

    assert np.abs(C1 - C2) < 5


def test_interval_is_empty() -> None:
    with start_photodiode_od_reading(make_channels("90", "REF"), interval=None, fake_data=True) as od:
        assert not hasattr(od, "record_timer")
        od.on_sleeping()
        od.on_sleeping_to_ready()


def test_calibration_not_requested() -> None:
    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False
    ) as od:
        assert od.calibration_transformer.models == {}
        ts = current_utc_datetime()
        outputs = {
            "1": structs.ODSignal(name="90", angle="90", scale=photodiode_signal_scale(80)),
            "2": structs.ODSignal(name="90", angle="90", scale=photodiode_signal_scale(80)),
        }
        published, raw = od.calibration_transformer(
            structs.ODDeviceReadings(timestamp=ts, values={"1": 0.5, "2": 0.23}), outputs
        )
        assert {channel: reading.od for channel, reading in published.items()} == {"1": 0.5, "2": 0.23}
        assert all(reading.calibrated == 0 for reading in published.values())
        assert raw == {}


def test_cached_blank_transformer_subtracts_blank_from_od_readings() -> None:
    timestamp = current_utc_datetime()
    od_readings = structs.PhotodiodeODReadings(
        timestamp=timestamp,
        ods={
            "1": structs.RawODReading(
                timestamp=timestamp,
                angle="90",
                od=0.63,
                channel="1",
                ir_led_intensity=80.0,
            ),
            "2": structs.RawODReading(
                timestamp=timestamp,
                angle="135",
                od=0.41,
                channel="2",
                ir_led_intensity=80.0,
            ),
        },
    )

    blank_transformer = CachedBlankTransformer()
    blank_transformer.od_blank = {"1": 0.13}
    blank_corrected = blank_transformer(od_readings)

    assert blank_corrected.ods["1"].od == pytest.approx(0.50)
    assert blank_corrected.ods["2"].od == pytest.approx(0.41)


def test_cached_blank_transformer_rejects_od_reading_below_blank() -> None:
    timestamp = current_utc_datetime()
    od_readings = structs.PhotodiodeODReadings(
        timestamp=timestamp,
        ods={
            "1": structs.RawODReading(
                timestamp=timestamp,
                angle="90",
                od=0.12,
                channel="1",
                ir_led_intensity=80.0,
            ),
        },
    )

    blank_transformer = CachedBlankTransformer()
    blank_transformer.od_blank = {"1": 0.13}

    with pytest.raises(ValueError) as error:
        blank_transformer(od_readings)

    assert str(error.value) == (
        "OD signal on channel 1 is below its stored blank (0.12 < 0.13). "
        "No OD reading was published. Clear or recreate this experiment's OD blank if this continues."
    )


def test_calibration_not_present() -> None:
    with local_persistent_storage("active_calibrations") as c:
        c.pop("od90")

    cal = load_active_calibration("od90")
    assert cal is None

    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=cal
    ) as od:
        assert od.calibration_transformer.models == {}
        assert len(od.calibration_transformer.models) == 0, od.calibration_transformer.models


def test_start_photodiode_od_reading_allows_blank_without_calibration_or_estimator() -> None:
    experiment = "test_start_photodiode_od_reading_allows_blank_without_calibration_or_estimator"

    with local_persistent_storage("od_blank") as cache:
        cache[experiment] = '{"2": 0.15}'

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        unit=get_unit_name(),
        calibration=False,
        estimator=False,
    ) as od:
        assert od.device.blank_transformer.od_blank == {"2": 0.15}


def test_start_photodiode_od_reading_rejects_blank_with_calibration() -> None:
    experiment = "test_start_photodiode_od_reading_rejects_blank_with_calibration"
    calibration = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    with local_persistent_storage("od_blank") as cache:
        cache[experiment] = '{"2": 0.15}'

    with pytest.raises(ValueError, match="incompatible with OD calibrations and fused estimators"):
        start_photodiode_od_reading(
            make_channels("REF", "90"),
            interval=None,
            fake_data=True,
            experiment=experiment,
            unit=get_unit_name(),
            calibration=calibration,
            estimator=False,
            ir_led_intensity=90.0,
        )


def test_start_photodiode_od_reading_logs_blank_with_calibration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = "test_start_photodiode_od_reading_logs_blank_with_calibration_error"
    logged_errors: list[str] = []

    class FakeLogger:
        def error(self, message: str) -> None:
            logged_errors.append(message)

    calibration = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    with local_persistent_storage("od_blank") as cache:
        cache[experiment] = '{"2": 0.15}'

    monkeypatch.setattr(od_reading_module, "create_logger", lambda *args, **kwargs: FakeLogger())

    with pytest.raises(ValueError, match="incompatible with OD calibrations and fused estimators"):
        start_photodiode_od_reading(
            make_channels("REF", "90"),
            interval=None,
            fake_data=True,
            experiment=experiment,
            unit=get_unit_name(),
            calibration=calibration,
            estimator=False,
            ir_led_intensity=90.0,
        )

    assert logged_errors == [
        f"Per-experiment OD blank correction exists for experiment {experiment!r} and is incompatible with OD calibrations and fused estimators."
    ]


def test_start_photodiode_od_reading_rejects_blank_with_estimator() -> None:
    experiment = "test_start_photodiode_od_reading_rejects_blank_with_estimator"

    with local_persistent_storage("od_blank") as cache:
        cache[experiment] = '{"1": 0.05, "2": 0.15, "3": 0.2}'

    with pytest.raises(ValueError, match="incompatible with OD calibrations and fused estimators"):
        start_photodiode_od_reading(
            {"1": "45", "2": "90", "3": "135"},
            interval=None,
            fake_data=True,
            experiment=experiment,
            unit=get_unit_name(),
            calibration=False,
            estimator=_build_fusion_estimator(),
            ir_led_intensity=80.0,
        )


def test_calibration_duplicate_channel_raises_value_error() -> None:
    cal_1 = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear_a",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )
    cal_2 = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([1.0, 0.0]),
        calibration_name="linear_b",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 1], "y": [0, 1]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    with pytest.raises(ValueError, match="already hydrated"):
        start_photodiode_od_reading(
            make_channels("REF", "90"),
            interval=None,
            fake_data=True,
            experiment="test_calibration_duplicate_channel_raises_value_error",
            unit=get_unit_name(),
            calibration=[cal_1, cal_2],
            ir_led_intensity=90.0,
        )


def test_calibration_multi_angle_active_calibrations() -> None:
    experiment = "test_calibration_multi_angle_active_calibrations"

    cal_90 = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear_90",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )
    cal_45 = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([4.0, 0.0]),
        calibration_name="linear_45",
        ir_led_intensity=90.0,
        angle="45",
        recorded_data={"x": [0, 1], "y": [0, 4]},
        pd_channel="3",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )
    cal_135 = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([5.0, 0.0]),
        calibration_name="linear_135",
        ir_led_intensity=90.0,
        angle="135",
        recorded_data={"x": [0, 1], "y": [0, 5]},
        pd_channel="4",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal_90.set_as_active_calibration_for_device("od90")
    cal_45.set_as_active_calibration_for_device("od45")
    cal_135.set_as_active_calibration_for_device("od135")

    channels = {"1": "REF", "2": "90", "3": "45", "4": "135"}
    with start_photodiode_od_reading(
        channels,
        interval=None,
        fake_data=True,
        experiment=experiment,
        unit=get_unit_name(),
        calibration=True,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models
        assert set(od.calibration_transformer.models.keys()) == {"2", "3", "4"}

        voltage = 1.0
        assert od.calibration_transformer.models["2"](voltage) == pytest.approx(voltage / 2)
        assert od.calibration_transformer.models["3"](voltage) == pytest.approx(voltage / 4)
        assert od.calibration_transformer.models["4"](voltage) == pytest.approx(voltage / 5)


def test_calibration_simple_linear_calibration_positive_slope() -> None:
    experiment = "test_calibration_simple_linear_calibration_positive_slope"

    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        unit=get_unit_name(),
        calibration=cal,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models

        voltage = 0.0
        assert od.calibration_transformer.models["2"](voltage) == (voltage - 0) / 2

        voltage = 0.5
        assert od.calibration_transformer.models["2"](voltage) == (voltage - 0) / 2
        with collect_all_logs_of_level("warning", unit=get_unit_name(), experiment=experiment) as bucket:
            voltage = 10.0
            assert od.calibration_transformer.models["2"](voltage) == max(cal.recorded_data["x"])
            assert wait_for(
                lambda: any("above the calibrated OD bound of 2" in log["message"] for log in bucket),
                timeout=3.0,
            )


def test_calibration_simple_linear_calibration_negative_slope() -> None:
    experiment = "test_calibration_simple_linear_calibration_negative_slope"
    maximum_voltage = 2.0
    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([-0.1, 2]),
        calibration_name="linear",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"y": [maximum_voltage, 0.0], "x": [0, 20]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        unit=get_unit_name(),
        calibration=cal,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models

        voltage = 0.0
        assert od.calibration_transformer.models["2"](voltage) == (voltage - 2) / (-0.1)

        voltage = 0.5
        assert od.calibration_transformer.models["2"](voltage) == (voltage - 2) / (-0.1)

        with collect_all_logs_of_level(
            "warning",
            unit=get_unit_name(),
            experiment=experiment,
        ) as bucket:
            voltage = 12.0
            assert voltage > maximum_voltage

            assert od.calibration_transformer.models["2"](voltage) == 0.0
            assert wait_for(
                lambda: any("below the calibrated OD bound of 0" in log["message"] for log in bucket),
                timeout=3.0,
            )


def test_calibration_simple_quadratic_calibration() -> None:
    experiment = "test_calibration_simple_quadratic_calibration"

    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([1.0, 0, -0.1]),
        calibration_name="quad_test",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 1], "y": [0, 2]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        unit=get_unit_name(),
        calibration=cal,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models
        x = 0.5
        assert abs(od.calibration_transformer.models["2"](x) - np.sqrt(3 / 5)) < 0.001


def test_calibration_multi_modal() -> None:
    experiment = "test_calibration_multi_modal"
    # note: not a realistic calibration curve, using only because it's unimodal
    poly = [0.2983, -0.585, 0.146, 0.261, 0.0]  # unimodal, peak near ~(0.74, 0.120)

    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(poly),
        calibration_name="multi_test",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 1], "y": [0, 2]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=cal,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models
        for i in range(0, 1000):
            voltage = np.polyval(poly, i / 1000)
            print(voltage)


FIXED_INTENSITY_CASES = [("90", None), ("80", 90.0)]


@pytest.mark.parametrize("calibration_source", ["active", "explicit", "list"])
@pytest.mark.parametrize("configured_intensity,intensity_override", FIXED_INTENSITY_CASES)
def test_calibration_errors_when_ir_led_differs(
    monkeypatch: pytest.MonkeyPatch,
    calibration_source: str,
    configured_intensity: str,
    intensity_override: float | None,
) -> None:
    experiment = "test_calibration_errors_when_ir_led_differs"

    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([1.0, 0, -0.1]),
        calibration_name="startup_intensity_mismatch",
        ir_led_intensity=50.0,  # here!
        angle="90",
        recorded_data={"x": [0, 1], "y": [0, 2]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")
    calibration = {"active": True, "explicit": cal, "list": [cal]}[calibration_source]

    def fail_if_constructed(*args: object, **kwargs: object) -> None:
        raise AssertionError("Mismatched calibration must fail before ADCReader construction.")

    monkeypatch.setattr(od_reading_module, "ADCReader", fail_if_constructed)
    with temporary_config_change(config, "od_reading.config", "ir_led_intensity", configured_intensity):
        with pytest.raises(
            exc.CalibrationError,
            match=r"calibration `startup_intensity_mismatch`.*50\.0.*90\.0",
        ):
            start_photodiode_od_reading(
                make_channels("REF", "90"),
                interval=1,
                fake_data=True,
                experiment=experiment,
                calibration=calibration,
                estimator=False,
                ir_led_intensity=intensity_override,
            )


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("configured_intensity,intensity_override", FIXED_INTENSITY_CASES)
def test_estimator_intensity_mismatch_skips_od_fused_but_starts(
    active: bool,
    configured_intensity: str,
    intensity_override: float | None,
) -> None:
    experiment = "test_estimator_intensity_mismatch_skips_od_fused_but_starts"
    estimator = _build_fusion_estimator()
    if active:
        estimator.set_as_active_calibration_for_device(pt.OD_FUSED_DEVICE)

    with temporary_config_change(config, "od_reading.config", "ir_led_intensity", configured_intensity):
        with start_photodiode_od_reading(
            {"1": "45", "2": "90", "3": "135"},
            interval=None,
            fake_data=True,
            experiment=experiment,
            calibration=False,
            estimator=True if active else estimator,
            ir_led_intensity=intensity_override,
        ) as od:
            assert od.device.estimator_transformer.estimator is None
            assert od.record() is not None


@pytest.mark.parametrize("contents", [None, "estimator_name: [\n"])
def test_unreadable_active_estimator_skips_od_fused_but_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path, contents: str | None
) -> None:
    from pioreactor import estimators as estimators_module

    monkeypatch.setattr(estimators_module, "ESTIMATOR_PATH", tmp_path)
    if contents is not None:
        (tmp_path / pt.OD_FUSED_DEVICE).mkdir()
        (tmp_path / pt.OD_FUSED_DEVICE / "broken.yaml").write_text(contents, encoding="utf-8")

    with local_persistent_storage("active_estimators") as c:
        previous = c.get(pt.OD_FUSED_DEVICE)
        c[pt.OD_FUSED_DEVICE] = "broken"
    try:
        with start_photodiode_od_reading(
            {"1": "45", "2": "90", "3": "135"},
            interval=None,
            fake_data=True,
            experiment="test_unreadable_active_estimator_skips_od_fused_but_starts",
            calibration=False,
            estimator=True,
        ) as od:
            assert od.device.estimator_transformer.estimator is None
            assert od.record() is not None
    finally:
        with local_persistent_storage("active_estimators") as c:
            if previous is None:
                c.pop(pt.OD_FUSED_DEVICE)
            else:
                c[pt.OD_FUSED_DEVICE] = previous


def test_non_numeric_ir_led_intensity_errors_before_hardware_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_constructed(*args: object, **kwargs: object) -> None:
        raise AssertionError("A non-numeric IR LED intensity must fail before ADCReader construction.")

    monkeypatch.setattr(od_reading_module, "ADCReader", fail_if_constructed)
    with temporary_config_change(config, "od_reading.config", "ir_led_intensity", "auto"):
        with pytest.raises(ValueError, match=r"ir_led_intensity must be a number.*`auto`"):
            start_photodiode_od_reading(
                make_channels("REF", "90"), interval=None, fake_data=True, calibration=False
            )


@pytest.mark.parametrize("use_estimator", [False, True])
@pytest.mark.parametrize("configured_intensity", ["90", "50"])
def test_matching_intensity_override_allows_od_startup(
    use_estimator: bool, configured_intensity: str
) -> None:
    calibration = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([1.0, 0.0]),
        calibration_name="matching_intensity_override",
        ir_led_intensity=80.0,
        angle="90",
        recorded_data={"x": [0, 1], "y": [0, 1]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )
    with temporary_config_change(config, "od_reading.config", "ir_led_intensity", configured_intensity):
        with start_photodiode_od_reading(
            {"1": "45", "2": "90", "3": "135"},
            interval=None,
            fake_data=True,
            calibration=False if use_estimator else calibration,
            estimator=_build_fusion_estimator() if use_estimator else False,
            ir_led_intensity=80.0,
        ) as od:
            assert od.ir_led_intensity == 80.0


def test_calibration_with_irl_data1() -> None:
    MAX_OD = 1.131
    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(
            [
                0.13015369282405273,
                -0.49893265063642067,
                0.6953041334198933,
                0.45652927538964966,
                0.0024870149666305712,
            ]
        ),
        calibration_name="quad_test",
        ir_led_intensity=70.0,
        angle="90",
        recorded_data={
            "y": [
                0.030373011520747333,
                0.0678711757682291,
                0.12972798681328354,
                0.2663836655898364,
                0.4248479170421593,
                0.5921451667865667,
                0.8995772568778957,
                0.001996680972202709,
            ],
            "x": [0.042, 0.108, 0.237, 0.392, 0.585, 0.781, 1.131, 0.0],
        },
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    cc = _PhotodiodeCalibration(cal)

    def float_to_od_readings_struct(ch: pt.PdChannel, v: float) -> structs.PhotodiodeODReadings:
        return structs.PhotodiodeODReadings(
            timestamp=current_utc_datetime(),
            ods={
                ch: structs.RawODReading(
                    ir_led_intensity=70.0, od=v, angle="90", channel=ch, timestamp=current_utc_datetime()
                )
            },
        )

    assert cc(float_to_od_readings_struct("2", 0.001)).ods["2"].od == min(cal.recorded_data["x"])
    assert cc(float_to_od_readings_struct("2", 0.002)).ods["2"].od == min(cal.recorded_data["x"])
    assert abs(cc(float_to_od_readings_struct("2", 0.004)).ods["2"].od - 0.0032975807375385234) < 1e-5
    assert abs(cc(float_to_od_readings_struct("2", 0.02)).ods["2"].od - 0.03639585015289039) < 1e-5
    assert cc(float_to_od_readings_struct("2", 1.5)).ods["2"].od == MAX_OD


def test_PhotodiodeIrLedReferenceTrackerStaticInit() -> None:
    tracker = PhotodiodeIrLedReferenceTrackerStaticInit(channel="1")

    for i in range(1000):
        v = 0.001 * np.random.randn() + 0.25
        tracker.update(v)

    assert abs(tracker.led_output_ema.get_latest() - 0.25) < 0.01
    assert abs(tracker.led_output_noise_power_ema.get_latest() ** 0.5 - 0.001) < 0.01

    # normalize a value
    assert abs(tracker.transform(1.0) - 4.0) < 0.1

    for i in range(100):
        v = 0.001 * np.random.randn() + 0.50  # a bump in IR
        tracker.update(v)


def test_PhotodiodeIrLedReferenceTrackerStaticInit_std_threshold_scales_with_interval(
    mocker,
) -> None:
    tracker = PhotodiodeIrLedReferenceTrackerStaticInit(channel="1", interval=1.25)
    mocker.patch.object(tracker.led_output_noise_power_ema, "update", return_value=0.015**2)
    ema_update_spy = mocker.spy(tracker.led_output_ema, "update")

    tracker.update(1.0)
    assert ema_update_spy.call_count == 0

    tracker.set_interval(20.0)
    tracker.update(1.0)
    assert ema_update_spy.call_count == 1


def test_PhotodiodeIrLedReferenceTrackerUnitInit() -> None:
    experiment = "test_PhotodiodeIrLedReferenceTrackerUnitInit"
    with local_persistent_storage("ir_led_reference_normalization") as cache:
        if experiment in cache:
            del cache[experiment]

    tracker = PhotodiodeIrLedReferenceTrackerUnitInit(channel="1", experiment=experiment)

    for i in range(1000):
        v = 0.001 * np.random.randn() + 0.25
        tracker.update(v)

    assert abs(tracker.led_output_ema.get_latest() - 1.0) < 0.05
    assert abs(tracker.transform(1.0) - 1.0) < 0.05

    for i in range(1000):
        v = 0.001 * np.random.randn() + 0.20  # a drop in IR
        tracker.update(v)

    assert abs(tracker.led_output_ema.get_latest() - 0.8) < 0.05
    assert abs(tracker.transform(1.0) - 1.25) < 0.1


def test_PhotodiodeIrLedReferenceTrackerUnitInit_std_threshold_scales_with_interval(
    mocker,
) -> None:
    experiment = "test_PhotodiodeIrLedReferenceTrackerUnitInit_std_threshold_scales_with_interval"
    tracker = PhotodiodeIrLedReferenceTrackerUnitInit(
        channel="1",
        experiment=experiment,
        interval=1.25,
    )
    tracker.initial_ref = 1.0
    mocker.patch.object(tracker.led_output_noise_power_ema, "update", return_value=0.015**2)
    ema_update_spy = mocker.spy(tracker.led_output_ema, "update")

    tracker.update(1.0)
    assert ema_update_spy.call_count == 0

    tracker.set_interval(20.0)
    tracker.update(1.0)
    assert ema_update_spy.call_count == 1


def test_od_reader_pauses_local_dosing_automation_when_ir_reference_is_noisy(mocker) -> None:
    experiment = "test_od_reader_pauses_local_dosing_automation_when_ir_reference_is_noisy"
    published_messages: list[tuple[str, object, int]] = []

    def record_publish(topic: str, payload=None, qos: int = 0, **kwargs) -> None:
        published_messages.append((topic, payload, qos))

    raw_pd_readings = {
        "1": structs.RawPDReading(reading=1.0, channel="1"),
        "2": structs.RawPDReading(reading=0.5, channel="2"),
    }

    od = PhotodiodeODDevice.__new__(PhotodiodeODDevice)
    object.__setattr__(od, "unit", get_unit_name())
    object.__setattr__(od, "experiment", experiment)
    object.__setattr__(od, "_logger", None)
    mocker.patch("pioreactor.background_jobs.od_reading.publish", side_effect=record_publish)
    object.__setattr__(od, "channel_angle_map", {"2": "90"})
    object.__setattr__(od, "ir_led_intensity", 80.0)
    od.adc_reader = mocker.Mock()
    od.adc_reader.take_reading.return_value = raw_pd_readings.copy()
    od.ir_led_reference_transformer = mocker.Mock()
    od.ir_led_reference_transformer.pop_reference_reading.return_value = (
        raw_pd_readings["1"].reading,
        {"2": raw_pd_readings["2"]},
    )
    od.ir_led_reference_transformer.update.return_value = False
    od.ir_led_reference_transformer.transform.side_effect = lambda reading: reading

    od._read_from_adc()

    assert published_messages == [
        (
            f"pioreactor/{get_unit_name()}/{experiment}/dosing_automation/$state/set",
            "sleeping",
            1,
        )
    ]


def test_PhotodiodeIrLedReferenceTrackerUnitInit_uses_cached_reference() -> None:
    experiment = "test_ir_led_reference_cache"
    with local_persistent_storage("ir_led_reference_normalization") as cache:
        cache[experiment] = 0.25

    try:
        tracker = PhotodiodeIrLedReferenceTrackerUnitInit(channel="1", experiment=experiment)
        assert tracker.initial_ref == 0.25
        tracker.update(0.50)
        assert tracker.initial_ref == 0.25
    finally:
        with local_persistent_storage("ir_led_reference_normalization") as cache:
            if experiment in cache:
                del cache[experiment]


@pytest.mark.parametrize("invalid_ref", [0.0, -0.1, float("nan"), float("inf")])
def test_unit_reference_rejects_invalid_initial_reading_and_recovers(invalid_ref: float) -> None:
    experiment = "test_unit_reference_rejects_invalid_initial_reading_and_recovers"
    with local_persistent_storage("ir_led_reference_normalization") as cache:
        cache.pop(experiment)
    try:
        tracker = PhotodiodeIrLedReferenceTrackerUnitInit(channel="1", experiment=experiment)
        with pytest.raises(ValueError, match="Initial IR reference must be positive and finite"):
            tracker.update(invalid_ref)
        assert tracker.initial_ref is None
        with local_persistent_storage("ir_led_reference_normalization") as cache:
            assert experiment not in cache

        assert tracker.update(0.25)
        assert tracker.transform(0.5) == pytest.approx(0.5)
        restarted = PhotodiodeIrLedReferenceTrackerUnitInit(channel="1", experiment=experiment)
        assert restarted.initial_ref == 0.25
    finally:
        with local_persistent_storage("ir_led_reference_normalization") as cache:
            cache.pop(experiment)


@pytest.mark.parametrize("invalid_ref", [0.0, -0.1, float("nan"), float("inf")])
def test_unit_reference_recovers_from_invalid_cached_baseline(invalid_ref: float) -> None:
    experiment = "test_unit_reference_recovers_from_invalid_cached_baseline"
    with local_persistent_storage("ir_led_reference_normalization") as cache:
        cache.set(experiment, invalid_ref)
    try:
        # Simulate a restart after an older version persisted an unusable denominator.
        tracker = PhotodiodeIrLedReferenceTrackerUnitInit(channel="1", experiment=experiment)
        assert tracker.initial_ref is None
        assert tracker.update(0.25)
        assert tracker.transform(0.5) == pytest.approx(0.5)
        with local_persistent_storage("ir_led_reference_normalization") as cache:
            assert cache.getfloat(experiment) == 0.25
    finally:
        with local_persistent_storage("ir_led_reference_normalization") as cache:
            cache.pop(experiment)


def test_ref_normalization_unity_uses_unit_init() -> None:
    with temporary_config_change(config, "od_reading.config", "ref_normalization", "unity"):
        with start_photodiode_od_reading(
            make_channels("90", "REF"), interval=None, fake_data=True, calibration=False
        ) as od:
            assert isinstance(od.device.ir_led_reference_transformer, PhotodiodeIrLedReferenceTrackerUnitInit)


def test_dark_offset_turns_off_all_leds(mocker) -> None:
    experiment = "test_dark_offset_turns_off_all_leds"
    unit = get_unit_name()

    adc_reader = ADCReader(
        channels=["1"],
        fake_data=True,
        dynamic_gain=False,
        oversampling_count=2,
    )

    led_states_seen: list[dict[str, float]] = []
    original_set_offsets = adc_reader.set_offsets

    def capture_led_state_during_offset(batched_readings):
        with local_intermittent_storage("leds") as cache:
            led_states_seen.append({channel: float(cache.get(channel, -1.0)) for channel in ALL_LED_CHANNELS})
        return original_set_offsets(batched_readings)

    mocker.patch.object(adc_reader, "set_offsets", side_effect=capture_led_state_during_offset)

    with PhotodiodeODReader(
        lambda: PhotodiodeODDevice(
            {"1": "90"},
            interval=None,
            unit=unit,
            experiment=experiment,
            adc_reader=adc_reader,
        ),
        unit=unit,
        experiment=experiment,
        interval=None,
    ):
        pass

    assert led_states_seen, "Expected dark offset to be set during initialization."
    assert led_states_seen[0] == {channel: pytest.approx(0.0) for channel in ALL_LED_CHANNELS}


@pytest.mark.slow
def test_ODReader_with_multiple_angles_and_a_ref() -> None:
    """
    Technically not possible, since there are only two PD channels.

    """
    experiment = "test_ODReader_with_multiple_angles_and_a_ref"

    ir_led_reference_channel = "3"  # hack
    channel_angle_map = {"1": "45", "2": "90"}
    channels = ["1", "2", ir_led_reference_channel]

    # use IR LED reference to normalize?
    ir_led_reference_tracker = PhotodiodeIrLedReferenceTrackerStaticInit(
        ir_led_reference_channel,  # type: ignore
    )

    with PhotodiodeODReader(
        lambda: PhotodiodeODDevice(
            channel_angle_map,  # type: ignore
            interval=3,
            unit=get_unit_name(),
            experiment=experiment,
            adc_reader=ADCReader(channels=channels, fake_data=True, dynamic_gain=False),  # type: ignore
            ir_led_reference_tracker=ir_led_reference_tracker,
        ),
        unit=get_unit_name(),
        experiment=experiment,
        interval=3,
    ) as odr:
        for i, signal in enumerate(odr):
            print(signal)
            if i == 3:
                break


def test_calibration_data_from_user1() -> None:
    # the problem is that the 4th degree polynomial doesn't always have a solution to the inverse problem.
    experiment = "test_calibration_data_from_user1"
    poly = [2.583, -3.447, 1.531, 0.223, 0.017]  # email correspondence

    calibration = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(poly),
        calibration_name="multi_test",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 10], "y": [0, 10]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    calibration.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=calibration,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models
        infer = od.calibration_transformer.models["2"]

        # try varying voltage up over and across the lower bound, and assert we are always non-decreasing.
        od_0 = 0.0
        for i in range(10):
            voltage = i / 5 + 0.1

            od_1 = infer(voltage)
            assert od_0 <= od_1
            od_0 = od_1


def test_calibration_data_from_user2() -> None:
    # the difference here is that the 3 degree polynomial always has a solution to the inverse problem.
    experiment = "test_calibration_data_from_user2"
    poly = [
        1.71900012,
        -1.77900665,
        0.95000656,
        -0.01770485,
    ]  # looks like the degree 4 above: https://chat.openai.com/share/2ef30900-22ef-4a7f-8f34-14a88ffc65a8

    cal = structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(poly),
        calibration_name="multi_test",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 10], "y": [0, 10]},
        pd_channel="2",
        calibrated_on_pioreactor_unit=get_unit_name(),
    )

    cal.set_as_active_calibration_for_device("od90")

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=cal,
        ir_led_intensity=90.0,
    ) as od:
        assert od.calibration_transformer.models
        infer = od.calibration_transformer.models["2"]

        # try varying voltage up over and across the lower bound, and assert we are always non-decreasing.
        od_0 = 0.0
        for i in range(10):
            voltage = i / 5 * 0.018
            od_1 = infer(voltage)
            assert od_0 <= od_1
            od_0 = od_1


def test_at_least_one_channel() -> None:
    experiment = "test_at_least_one_channel"

    with pytest.raises(ValueError):
        with start_photodiode_od_reading(
            make_channels(None, None), interval=None, fake_data=True, experiment=experiment
        ):
            pass


def test_at_least_one_signal_channel() -> None:
    experiment = "test_at_least_one_signal_channel"

    with pytest.raises(ValueError):
        with start_photodiode_od_reading(
            make_channels("REF", None), interval=None, fake_data=True, experiment=experiment
        ):
            pass


def test_only_one_ref_channel_allowed() -> None:
    experiment = "test_only_one_ref_channel_allowed"

    with pytest.raises(ValueError):
        with start_photodiode_od_reading(
            {"1": "REF", "2": "REF"}, interval=None, fake_data=True, experiment=experiment
        ):
            pass


def test_click_od_reading_errors_cleanly_when_seconds_between_readings_is_zero() -> None:
    with temporary_config_change(config, "od_reading.config", "seconds_between_readings", "0"):
        with pytest.raises(ValueError, match=r"seconds_between_readings=0\.0.*> 0"):
            click_od_reading.callback(
                fake_data=True,
                interval=None,
                ir_led_intensity=None,
                snapshot=False,
            )


def test_supports_more_photodiode_channels() -> None:
    experiment = "test_supports_more_photodiode_channels"

    with start_photodiode_od_reading(
        {"1": "90", "2": "REF", "3": "135", "4": "45"},
        interval=None,
        fake_data=True,
        experiment=experiment,
    ) as od:
        assert set(od.device.channel_angle_map.keys()) == {"1", "3", "4"}


def test_can_pass_config_section_directly() -> None:
    experiment = "test_can_pass_config_section_directly"
    with temporary_config_changes(
        config,
        [
            ("od_config.photodiode_channel", "1", "90"),
            ("od_config.photodiode_channel", "2", "REF"),
            ("od_config.photodiode_channel", "3", None),
            ("od_config.photodiode_channel", "4", None),
        ],
    ):
        section = config["od_config.photodiode_channel"]
        with start_photodiode_od_reading(
            section,
            interval=None,
            fake_data=True,
            experiment=experiment,
            calibration=False,
            estimator=False,
        ) as od:
            assert set(od.device.channel_angle_map.keys()) == {"1"}


def test_config_section_omits_empty_photodiode_channels() -> None:
    experiment = "test_config_section_omits_empty_photodiode_channels"
    with temporary_config_changes(
        config,
        [
            ("od_config.photodiode_channel", "1", "REF"),
            ("od_config.photodiode_channel", "2", "90"),
            ("od_config.photodiode_channel", "3", ""),
            ("od_config.photodiode_channel", "4", ""),
        ],
    ):
        section = config["od_config.photodiode_channel"]
        with start_photodiode_od_reading(
            section,
            interval=None,
            fake_data=True,
            experiment=experiment,
            calibration=False,
            estimator=False,
        ) as od:
            assert set(od.device.channel_angle_map.keys()) == {"2"}
            assert set(od.device.adc_reader.channels) == {"1", "2"}


def test_calibration_transformer_with_real_calibration() -> None:
    calibration = structs.OD600Calibration(
        angle="90",
        curve_data_=_poly_curve(
            [
                -0.9876751958847302,
                1.2023377416112089,
                0.2591472668916862,
                0.8385902257553322,
                0.0445071255201746,
            ]
        ),
        ir_led_intensity=50,
        pd_channel="2",
        created_at=current_utc_datetime(),
        calibrated_on_pioreactor_unit="pio1",
        recorded_data={
            "y": [
                1.359234153183015,
                1.1302469550069834,
                0.9620188870414657,
                0.8276740491499182,
                0.7190293946984384,
                0.7476589503369395,
                0.566173065500996,
                0.46932081671790027,
                0.40529520650943107,
                0.35571051870062176,
                0.3671813602478582,
                0.30365395611828694,
                0.2546057746249075,
                0.22793433386962852,
                0.20673156637999296,
                0.21349869357483414,
                0.182990681059356,
                0.15688343308939462,
                0.1576635057554899,
                0.12760694773293027,
                0.1334217593444793,
                0.12112005296098335,
                0.10527636587260703,
                0.10005326421654448,
                0.08968165025432195,
                0.0934433078631241,
                0.08568480676160387,
                0.07354768447704799,
                0.07012049853534189,
                0.06976807020449396,
                0.0692776692431696,
                0.06519934195388995,
                0.05689993752281371,
                0.06139548846791462,
                0.05434995401134063,
                0.058377357520436435,
                0.05744855604656168,
                0.051622250927144994,
                0.04809794996045024,
                0.044709852782465254,
            ],
            "x": [
                1.0,
                0.8333333333333334,
                0.7142857142857143,
                0.625,
                0.5555555555555556,
                0.58,
                0.48333333333333334,
                0.41428571428571426,
                0.3625,
                0.3222222222222222,
                0.3,
                0.25,
                0.21428571428571427,
                0.1875,
                0.16666666666666666,
                0.18,
                0.15,
                0.12857142857142856,
                0.11249999999999999,
                0.09999999999999999,
                0.1,
                0.08333333333333333,
                0.07142857142857142,
                0.0625,
                0.05555555555555555,
                0.065,
                0.05416666666666667,
                0.04642857142857143,
                0.040625,
                0.036111111111111115,
                0.04,
                0.03333333333333333,
                0.028571428571428574,
                0.025,
                0.022222222222222223,
                0.03,
                0.024999999999999998,
                0.02142857142857143,
                0.01875,
                0.0,
            ],
        },
        calibration_name="test",
    )
    calibration.save_to_disk_for_device("od90")

    calibration.set_as_active_calibration_for_device("od90")

    cal_transformer = _PhotodiodeCalibration(calibration)

    def float_to_od_readings_struct(ch: pt.PdChannel, v: float) -> structs.PhotodiodeODReadings:
        return structs.PhotodiodeODReadings(
            timestamp=current_utc_datetime(),
            ods={
                ch: structs.RawODReading(
                    ir_led_intensity=50, od=v, angle="90", channel=ch, timestamp=current_utc_datetime()
                )
            },
        )

    assert abs(cal_transformer(float_to_od_readings_struct("2", 0.096)).ods["2"].od - 0.06) < 0.01


def test_calibration_warning_reports_fitted_voltage_at_od_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    calibration = structs.OD600Calibration(
        calibration_name="ypd",
        calibrated_on_pioreactor_unit="pioxr04",
        created_at=current_utc_datetime(),
        curve_data_=structs.SplineFitData(knots=[0, 1.52], coefficients=[[-0.006294, 0.06349, 0, 0]]),
        recorded_data={"x": [0, 1.52], "y": [0.000923, 0.098]},
        ir_led_intensity=80,
        angle="90",
        pd_channel="2",
    )
    transformer = _PhotodiodeCalibration(calibration).transformer
    warnings: list[str] = []
    monkeypatch.setattr(transformer.logger, "warning", warnings.append)

    assert transformer.models["2"](0.097) == 1.52
    assert "above the calibrated OD bound of 1.52 (fitted voltage at this bound: 0.09021 V)" in warnings[0]


def test_calibration_trims_to_voltage_extrema() -> None:
    # recorded voltages do not correspond to max/min ODs; ensure we clamp using the paired OD values
    calibration = structs.OD600Calibration(
        angle="90",
        curve_data_=_poly_curve([1.0]),  # constant model -> NoSolutionsFound outside recorded voltages
        ir_led_intensity=50.0,
        pd_channel="2",
        created_at=current_utc_datetime(),
        calibrated_on_pioreactor_unit="pio1",
        recorded_data={"y": [1.0, 0.5], "x": [0.0, 2.0]},
        calibration_name="trim_extrema",
    )

    transformer = _PhotodiodeCalibration(calibration)

    def to_od_readings(voltage: float) -> structs.PhotodiodeODReadings:
        return structs.PhotodiodeODReadings(
            timestamp=current_utc_datetime(),
            ods={
                "2": structs.RawODReading(
                    ir_led_intensity=50.0,
                    od=voltage,
                    angle="90",
                    channel="2",
                    timestamp=current_utc_datetime(),
                )
            },
        )

    # Above the max recorded voltage (1.0V) should clamp to the OD paired with that voltage (0.0)
    assert transformer(to_od_readings(2.0)).ods["2"].od == pytest.approx(0.0)
    # Below the min recorded voltage (0.5V) should clamp to the OD paired with that voltage (2.0)
    assert transformer(to_od_readings(-1.0)).ods["2"].od == pytest.approx(2.0)


def test_calibration_with_misaligned_voltage_and_od_extrema() -> None:
    calibration = structs.OD600Calibration(
        calibration_name="M5_YE_sept",
        calibrated_on_pioreactor_unit="pio01",
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(
            [-0.003190387455580229, 0.04003007669797895, 0.05183324889904352, 0.3399254157439484]
        ),
        x="OD600",
        y="Voltage",
        recorded_data={
            "x": [0, 0.361, 0.657, 1.32, 2.58, 3.3, 4.36, 5.74, 6.98, 7.89, 9.47],
            "y": [0.5466, 0.3466, 0.5757, 0.6696, 0.5935, 0.9594, 0.9591, 1.2046, 1.74, 1.6743, 1.6807],
        },
        ir_led_intensity=50,
        angle="45",
        pd_channel="1",
    )

    transformer = _PhotodiodeCalibration(calibration)

    def to_od_readings(voltage: float) -> structs.PhotodiodeODReadings:
        return structs.PhotodiodeODReadings(
            timestamp=current_utc_datetime(),
            ods={
                "1": structs.RawODReading(
                    ir_led_intensity=50.0,
                    od=voltage,
                    angle="45",
                    channel="1",
                    timestamp=current_utc_datetime(),
                )
            },
        )

    assert transformer(to_od_readings(2.0)).ods["1"].od == pytest.approx(6.98)
    assert transformer(to_od_readings(0.1)).ods["1"].od == pytest.approx(0.361)


def test_mandys_calibration() -> None:
    mcal = structs.OD600Calibration(
        calibration_name="mandy",
        calibrated_on_pioreactor_unit="pio1",
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve(
            [-0.03112259838616315, 0.14606367297714123, 0.05224678328234911, 0.009665339167023364]
        ),
        recorded_data={
            "x": [0.0, 0.139, 0.155, 0.378, 0.671, 0.993, 1.82, 4.061],
            "y": [0.0, 0.0158, 0.0322, 0.0589, 0.1002, 0.1648, 0.4045, 0.5463],
        },
        ir_led_intensity=70.0,
        angle="90",
        pd_channel="2",
    )

    with pytest.raises(exc.SolutionAboveDomainError):
        assert 0.0 < mcal.y_to_x(0.002, enforce_bounds=True) < 1.0

    # correct the curve
    mcal.curve_data_ = _poly_curve(
        [
            -0.028385470467897377,
            0.12917002770232924,
            0.07787877483987993,
            0.0011023858538965646,
        ]
    )
    assert 0.0 < mcal.y_to_x(0.002, enforce_bounds=True) < 1.0


@pytest.mark.slow
def test_setting_interval_while_sleeping_preserves_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False, estimator=False
    ) as od:
        sampled = Event()
        monkeypatch.setattr(od, "record", sampled.set)
        od.set_state(od.SLEEPING)
        od.set_interval(0.02)
        assert not sampled.wait(0.1)

        # Replacing an already-paused timer must also preserve sleep.
        od.set_interval(0.03)
        assert not sampled.wait(0.1)
        assert od.state == od.SLEEPING
        od.set_state(od.READY)
        assert sampled.wait(1.0)


@pytest.mark.slow
def test_setting_interval_after_starting() -> None:
    initial_interval = 2
    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=initial_interval, fake_data=True, calibration=False
    ) as od:
        next(od)
        with catchtime() as c:
            next(od)
            assert abs(c() - initial_interval) < 0.1

        with catchtime() as c:
            next(od)
            assert abs(c() - initial_interval) < 0.1

        new_interval = 4
        od.set_interval(new_interval)
        next(od)  # call it once, since it's possible

        with catchtime() as c:
            next(od)
            assert abs(c() - new_interval) < 0.1

        with catchtime() as c:
            next(od)
            assert abs(c() - new_interval) < 0.1

        od.set_interval(None)
        assert od.interval is None


def test_raw_and_calibrated_data_is_published_if_calibration_is_used() -> None:
    experiment = "test_raw_and_calibrated_data_is_published_if_calibration_is_used"

    calibration = structs.OD600Calibration(
        angle="90",
        calibration_name="test_raw_and_calibrated_data_is_published_if_calibration_is_used",
        curve_data_=_poly_curve([1, 0, 0.1]),
        ir_led_intensity=70,
        pd_channel="2",
        created_at=current_utc_datetime(),
        calibrated_on_pioreactor_unit="pio1",
        recorded_data={"y": [0, 1, 2], "x": [0, 1, 2]},
    )

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=calibration,
        ir_led_intensity=70,
    ) as od_job:
        od_job.record()
        assert od_job.calibration_transformer.models
        assert od_job.ods is not None
        assert od_job.od2 is not None
        assert od_job.raw_od2 is not None
        assert od_job.od2.calibrated == 1
        assert od_job.raw_od2.calibrated == 0
        assert od_job.raw_od2.angle == "90"
        assert od_job.raw_od2.od != od_job.od2.od
        assert set(decode(encode(od_job.od2))) == {"timestamp", "od", "channel", "angle", "calibrated"}
        assert set(decode(encode(od_job.raw_od2))) == {"timestamp", "od", "channel", "angle", "calibrated"}

    # if no calibration is used:
    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=False,
    ) as od_job:
        od_job.record()
        assert od_job.calibration_transformer.models == {}
        assert od_job.ods is not None
        assert od_job.od2 is not None
        assert od_job.raw_od2 is None
        assert od_job.od2.calibrated == 0


def test_raw_published_even_if_calibration_is_bad() -> None:
    experiment = "test_raw_published_even_if_calibration_is_bad"

    calibration = structs.OD600Calibration(
        angle="90",
        calibration_name="test_raw_published_even_if_calibration_is_bad",
        curve_data_=_poly_curve([0]),  # bad!
        ir_led_intensity=50,
        pd_channel="2",
        created_at=current_utc_datetime(),
        calibrated_on_pioreactor_unit="pio1",
        recorded_data={"y": [0, 1], "x": [0, 1]},
    )

    with start_photodiode_od_reading(
        make_channels("REF", "90"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=calibration,
        ir_led_intensity=50,
    ) as od_job:
        od_job.record()
        assert od_job.calibration_transformer.models
        assert od_job.raw_od2 is not None  # here!


def test_ir_led_on_and_rest_off_state_turns_off_other_leds_by_default() -> None:
    # By default, turn_off_leds_during_reading is True: only IR channel should be on
    with temporary_config_change(config, "od_reading.config", "turn_off_leds_during_reading", "True"):
        with start_photodiode_od_reading(
            make_channels("90", "REF"), interval=None, fake_data=True, calibration=False
        ) as od:
            # set a custom IR intensity and verify desired state
            od.set_ir_led_intensity(42.0)
            state = od.device.ir_led_on_and_rest_off_state
            # All LED channels should be present; only IR channel has intensity
            assert set(state) == set(ALL_LED_CHANNELS)
            for ch in ALL_LED_CHANNELS:
                expected = od.ir_led_intensity if ch == od.device.ir_channel else 0.0
                assert state[ch] == expected


def test_ir_led_on_and_rest_off_state_leaves_other_leds_intact_when_disabled() -> None:
    # When turn_off_leds_during_reading is False: only IR channel key is returned
    # and other LEDs remain at their pre-read intensities during an OD reading.
    with temporary_config_change(config, "od_reading.config", "turn_off_leds_during_reading", "False"):
        # seed some non-zero intensities for all LEDs
        with local_intermittent_storage("leds") as cache:
            init_states = {ch: float(i + 1) * 5.0 for i, ch in enumerate(ALL_LED_CHANNELS)}
            for ch, val in init_states.items():
                cache[ch] = val

        with start_photodiode_od_reading(
            make_channels("REF", "90"), interval=None, fake_data=True, calibration=False, estimator=False
        ) as od:
            # set IR intensity and perform a single reading to exercise the LED context
            _ = od.record()

            # after reading, non-IR LEDs should retain their original intensities
            with local_intermittent_storage("leds") as cache_after:
                for ch, val in init_states.items():
                    if ch == od.device.ir_channel:
                        assert cache_after[ch] == 0.0
                    else:
                        assert cache_after[ch] == val, f"LED {ch} was modified during read"


def test_od_initialization_owns_led_locks_until_ir_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, object]] = []
    original_lock_leds_temporarily = od_reading_module.led_utils.lock_leds_temporarily
    original_led_intensity = od_reading_module.led_utils.led_intensity

    @contextmanager
    def tracked_lock_leds_temporarily(channels: list[pt.LedChannel]) -> Iterator[str]:
        try:
            with original_lock_leds_temporarily(channels) as lock_owner:
                events.append(("lock", lock_owner))
                yield lock_owner
        finally:
            events.append(("unlock", None))

    def tracked_led_intensity(
        desired_state: dict[pt.LedChannel, pt.LedIntensityValue], **kwargs: Any
    ) -> bool:
        events.append(
            (
                "led",
                (dict(desired_state), kwargs.get("lock_owner"), is_led_channel_locked("A")),
            )
        )
        return original_led_intensity(desired_state, **kwargs)

    monkeypatch.setattr(od_reading_module.led_utils, "lock_leds_temporarily", tracked_lock_leds_temporarily)
    monkeypatch.setattr(od_reading_module.led_utils, "led_intensity", tracked_led_intensity)

    od = start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False, estimator=False
    )
    try:
        lock_owner = events[0][1]
        unlock_index = next(i for i, event in enumerate(events) if event[0] == "unlock")
        led_events = [event[1] for event in events[1:unlock_index] if event[0] == "led"]

        assert events[0][0] == "lock"
        assert led_events
        assert all(owner == lock_owner and ir_locked for _, owner, ir_locked in led_events)
        assert led_events[-1][0] == {"A": 0.0}
    finally:
        od.clean_up()


def test_od_initialization_exception_forces_ir_off_before_unlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []
    original_lock_leds_temporarily = od_reading_module.led_utils.lock_leds_temporarily
    original_led_intensity = od_reading_module.led_utils.led_intensity

    @contextmanager
    def tracked_lock_leds_temporarily(channels: list[pt.LedChannel]) -> Iterator[str]:
        try:
            with original_lock_leds_temporarily(channels) as lock_owner:
                events.append(("lock", lock_owner))
                yield lock_owner
        finally:
            events.append(("unlock", None))

    def tracked_led_intensity(
        desired_state: dict[pt.LedChannel, pt.LedIntensityValue], **kwargs: Any
    ) -> bool:
        events.append(
            (
                "led",
                (dict(desired_state), kwargs.get("lock_owner"), is_led_channel_locked("A")),
            )
        )
        return original_led_intensity(desired_state, **kwargs)

    monkeypatch.setattr(od_reading_module.led_utils, "lock_leds_temporarily", tracked_lock_leds_temporarily)
    monkeypatch.setattr(od_reading_module.led_utils, "led_intensity", tracked_led_intensity)
    monkeypatch.setattr(
        od_reading_module.ADCReader,
        "tune_adc_with_ir_on",
        lambda _self: (_ for _ in ()).throw(RuntimeError("synthetic tuning failure")),
    )

    with pytest.raises(RuntimeError, match="synthetic tuning failure"):
        start_photodiode_od_reading(
            make_channels("90", "REF"),
            interval=None,
            fake_data=True,
            calibration=False,
            estimator=False,
        )

    lock_owner = events[0][1]
    unlock_index = next(i for i, event in enumerate(events) if event[0] == "unlock")
    led_events = [event[1] for event in events[1:unlock_index] if event[0] == "led"]
    assert led_events
    assert all(owner == lock_owner and ir_locked for _, owner, ir_locked in led_events)
    assert led_events[-1][0] == {"A": 0.0}


def test_od_reading_forces_ir_off_before_unlock_on_success_and_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    od = start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False, estimator=False
    )
    original_lock_leds_temporarily = od_reading_module.led_utils.lock_leds_temporarily
    original_led_intensity = od_reading_module.led_utils.led_intensity
    events: list[tuple[str, object]] = []

    @contextmanager
    def tracked_lock_leds_temporarily(channels: list[pt.LedChannel]) -> Iterator[str]:
        try:
            with original_lock_leds_temporarily(channels) as lock_owner:
                events.append(("lock", lock_owner))
                yield lock_owner
        finally:
            events.append(("unlock", None))

    def tracked_led_intensity(
        desired_state: dict[pt.LedChannel, pt.LedIntensityValue], **kwargs: Any
    ) -> bool:
        events.append(
            (
                "led",
                (dict(desired_state), kwargs.get("lock_owner"), is_led_channel_locked("A")),
            )
        )
        return original_led_intensity(desired_state, **kwargs)

    def assert_ir_off_precedes_unlock() -> None:
        lock_owner = events[0][1]
        unlock_index = next(i for i, event in enumerate(events) if event[0] == "unlock")
        led_events = [event[1] for event in events[1:unlock_index] if event[0] == "led"]
        assert led_events
        assert all(owner == lock_owner and ir_locked for _, owner, ir_locked in led_events)
        assert led_events[-1][0] == {"A": 0.0}

    monkeypatch.setattr(od_reading_module.led_utils, "lock_leds_temporarily", tracked_lock_leds_temporarily)
    monkeypatch.setattr(od_reading_module.led_utils, "led_intensity", tracked_led_intensity)

    try:
        assert od.record() is not None
        assert_ir_off_precedes_unlock()

        events.clear()
        monkeypatch.setattr(
            od.device,
            "_read_from_adc",
            lambda: (_ for _ in ()).throw(RuntimeError("synthetic reading failure")),
        )
        with pytest.raises(RuntimeError, match="synthetic reading failure"):
            od.record()
        assert_ir_off_precedes_unlock()
    finally:
        od.clean_up()


def test_calibration_failure_clears_previous_od_state(monkeypatch) -> None:
    experiment = "test_calibration_failure_clears_previous_od_state"
    raw_reading = _build_od_readings({"45": 0.5})
    monkeypatch.setattr("pioreactor.background_jobs.od_reading.random.random", lambda: 1.0)

    class FlakyCalibrationTransformer(ODCalibrationTransformer):
        def __init__(self) -> None:
            super().__init__("photodiodes")
            self.calls = 0

        def __call__(self, readings, outputs):  # type: ignore[no-untyped-def]
            self.calls += 1
            if self.calls == 1:
                return super().__call__(readings, outputs)
            raise exc.CalibrationError("synthetic calibration failure")

    with start_photodiode_od_reading(
        make_channels("45", "REF"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=False,
        estimator=False,
    ) as od_job:
        monkeypatch.setattr(od_job.device, "_read_from_adc", lambda: raw_reading)
        od_job.calibration_transformer = FlakyCalibrationTransformer()

        first = od_job.record()
        assert first is not None
        assert od_job.ods is not None
        assert od_job.od1 is not None

        with pytest.raises(exc.CalibrationError, match="synthetic calibration failure"):
            od_job.record()

        assert od_job.ods is None
        assert od_job.od1 is None


def test_fused_od_is_cleared_when_estimator_returns_none(monkeypatch) -> None:
    experiment = "test_fused_od_is_cleared_when_estimator_returns_none"
    raw_reading = _build_od_readings({"45": 0.5})
    monkeypatch.setattr("pioreactor.background_jobs.od_reading.random.random", lambda: 1.0)

    class FlakyEstimatorTransformer(NullEstimatorTransformer):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def __call__(self, raw_od_readings: structs.PhotodiodeODReadings) -> structs.ODFused | None:
            self.calls += 1
            if self.calls == 1:
                return structs.ODFused(od_fused=0.5, timestamp=raw_od_readings.timestamp)
            return None

    with start_photodiode_od_reading(
        make_channels("45", "REF"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=False,
        estimator=False,
    ) as od_job:
        monkeypatch.setattr(od_job.device, "_read_from_adc", lambda: raw_reading)
        od_job.device.estimator_transformer = FlakyEstimatorTransformer()
        published_od_fused_values: list[structs.ODFused | None] = []
        original_publish_setting = od_job._publish_setting

        def capture_od_fused_publish(setting: str) -> None:
            if setting == "od_fused":
                published_od_fused_values.append(od_job.od_fused)
            original_publish_setting(setting)

        monkeypatch.setattr(od_job, "_publish_setting", capture_od_fused_publish)

        od_job.record()
        assert od_job.od_fused is not None

        od_job.record()
        assert od_job.od_fused is None

        od_job.record()
        assert od_job.od_fused is None
        assert published_od_fused_values == [
            structs.ODFused(od_fused=0.5, timestamp=raw_reading.timestamp),
            None,
        ]


def test_od_samples_are_live_only_and_aggregate_is_retained(monkeypatch: pytest.MonkeyPatch) -> None:
    experiment = "test_od_samples_are_live_only_and_aggregate_is_retained"
    root = f"pioreactor/{get_unit_name()}/{experiment}/od_reading"
    diagnostic = "relative_intensity_of_ir_led"
    live_settings = {diagnostic} | {
        f"{prefix}{channel}" for prefix in ("od", "raw_od") for channel in range(1, 5)
    }
    monkeypatch.setattr("pioreactor.background_jobs.od_reading.random.random", lambda: 0.0)

    with start_photodiode_od_reading(
        make_channels("90", "REF"),
        interval=None,
        fake_data=True,
        experiment=experiment,
        calibration=_linear_od90_calibration("1"),
        estimator=False,
        ir_led_intensity=90.0,
    ) as od_job:
        assert all(od_job.published_settings[name]["retain"] is False for name in live_settings)
        messages: Queue[pt.MQTTMessage] = Queue()
        subscribed = Event()
        with create_client(
            on_subscribe=lambda *_: subscribed.set(),
            on_message=lambda _client, _userdata, msg: messages.put(msg),
        ) as listener:
            listener.subscribe([(f"{root}/{name}", 2) for name in live_settings])
            assert subscribed.wait(2)
            sample = od_job.record()
            assert sample is not None
            readings = [messages.get(timeout=2) for _ in range(3)]
            by_topic = {msg.topic: msg.payload for msg in readings}
            assert decode(by_topic[f"{root}/od1"], type=structs.ODReading) == sample.ods["1"]
            assert sample.ods["1"].calibrated == 1
            raw = decode(by_topic[f"{root}/raw_od1"], type=structs.ODReading)
            assert raw == od_job.raw_od1 and raw.calibrated == 0
            payload = decode(by_topic[f"{root}/{diagnostic}"])
            assert diagnostic in payload and "timestamp" in payload
            with JobManager() as jm:
                assert decode(jm.get_setting_from_running_job("od_reading", diagnostic)) == payload

            # Job state is published last on reconnect, after the job restores its retained settings.
            state_topic = f"{root}/$state"
            listener.subscribe(state_topic, qos=2)
            state = messages.get(timeout=2)
            assert state.topic == state_topic and state.retain
            od_job.sub_client.disconnect()
            od_job.sub_client.loop_stop()
            od_job.sub_client.reconnect()
            od_job.sub_client.loop_start()
            state = messages.get(timeout=5)
            assert state.topic == state_topic and not state.retain

        assert subscribe([f"{root}/{name}" for name in live_settings], timeout=0.5) is None
        aggregate = subscribe(f"{root}/ods", timeout=2)
        assert aggregate is not None and aggregate.retain
        assert decode(aggregate.payload, type=structs.ODReadings) == sample


def test_average_over_raw_pd_readings_uses_per_channel_counts() -> None:
    averaged = average_over_raw_pd_readings(
        {
            "1": structs.RawPDReading(reading=1.0, channel="1"),
            "2": structs.RawPDReading(reading=3.0, channel="2"),
        },
        {
            "1": structs.RawPDReading(reading=5.0, channel="1"),
        },
    )

    assert averaged["1"].reading == pytest.approx(3.0)
    assert averaged["2"].reading == pytest.approx(3.0)


def test_average_over_od_readings_uses_per_channel_counts() -> None:
    timestamp = current_utc_datetime()
    averaged = average_over_od_readings(
        structs.ODReadings(
            timestamp=timestamp,
            ods={
                "1": structs.ODReading(
                    timestamp=timestamp,
                    angle="45",
                    od=1.0,
                    channel="1",
                    calibrated=0,
                ),
                "2": structs.ODReading(
                    timestamp=timestamp,
                    angle="90",
                    od=3.0,
                    channel="2",
                    calibrated=0,
                ),
            },
        ),
        structs.ODReadings(
            timestamp=timestamp,
            ods={
                "1": structs.ODReading(
                    timestamp=timestamp,
                    angle="45",
                    od=5.0,
                    channel="1",
                    calibrated=0,
                ),
            },
        ),
    )

    assert averaged.ods["1"].od == pytest.approx(3.0)
    assert averaged.ods["2"].od == pytest.approx(3.0)


def _linear_od90_calibration(pd_channel: pt.PdChannel) -> structs.OD600Calibration:
    return structs.OD600Calibration(
        created_at=current_utc_datetime(),
        curve_data_=_poly_curve([2.0, 0.0]),
        calibration_name="linear",
        ir_led_intensity=90.0,
        angle="90",
        recorded_data={"x": [0, 2], "y": [0, 4]},
        pd_channel=pd_channel,
        calibrated_on_pioreactor_unit=get_unit_name(),
    )


def test_start_od_reading_rejects_calibration_for_a_channel_now_at_another_angle() -> None:
    # calibrated at 90° on channel 2, but channel 2 has since been configured as 45°.
    with pytest.raises(exc.CalibrationError, match="now configured as 45"):
        start_photodiode_od_reading(
            make_channels("REF", "45"),
            interval=None,
            fake_data=True,
            experiment="test_start_od_reading_rejects_calibration_for_a_channel_now_at_another_angle",
            unit=get_unit_name(),
            calibration=_linear_od90_calibration("2"),
            estimator=False,
            ir_led_intensity=90.0,
        )


def test_start_od_reading_with_two_channels_at_the_same_angle_loads_calibration_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded_devices: list[str] = []

    def fake_load_active_calibration(device: str) -> structs.OD600Calibration:
        loaded_devices.append(device)
        return _linear_od90_calibration("1")

    monkeypatch.setattr("pioreactor.calibrations.load_active_calibration", fake_load_active_calibration)

    with start_photodiode_od_reading(
        make_channels("90", "90"),
        interval=None,
        fake_data=True,
        experiment="test_start_od_reading_with_two_channels_at_the_same_angle_loads_calibration_once",
        unit=get_unit_name(),
        calibration=True,
        estimator=False,
        ir_led_intensity=90.0,
    ) as od:
        assert loaded_devices == ["od90"]
        assert list(od.calibration_transformer.models) == ["1"]


def test_photodiode_led_operations_reuse_job_mqtt_client(monkeypatch: pytest.MonkeyPatch) -> None:
    clients: list[Any] = []
    original_led_intensity = od_reading_module.led_utils.led_intensity

    def tracked_led_intensity(
        desired_state: dict[pt.LedChannel, pt.LedIntensityValue], **kwargs: Any
    ) -> bool:
        clients.append(kwargs.get("pubsub_client"))
        return original_led_intensity(desired_state, **kwargs)

    monkeypatch.setattr(od_reading_module.led_utils, "led_intensity", tracked_led_intensity)
    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False, estimator=False
    ) as job:
        assert clients  # Startup also reuses the client.
        assert all(client is job.pub_client for client in clients)
        clients.clear()
        job.record()
        assert clients
        assert all(client is job.pub_client for client in clients)
        clients.clear()
    assert clients  # Cleanup switches IR off before the job disconnects.
    assert all(client is job.pub_client for client in clients)


@pytest.mark.parametrize("fail_acquisition", [False, True])
def test_photodiode_reader_preserves_callback_order(
    monkeypatch: pytest.MonkeyPatch, fail_acquisition: bool
) -> None:
    events: list[str] = []
    with start_photodiode_od_reading(
        make_channels("90", "REF"), interval=None, fake_data=True, calibration=False, estimator=False
    ) as job:
        assert isinstance(job, PhotodiodeODReader)
        original_read = job.device.read

        def before() -> None:
            assert job.first_od_obs_time is not None
            events.append("before")

        def read() -> structs.PhotodiodeODReadings:
            events.append("read")
            if fail_acquisition:
                raise exc.CalibrationError("test failure")
            return original_read()

        def after(readings: structs.ODReadings | None) -> None:
            assert (readings is None) == fail_acquisition
            events.append("after")

        job.pre_read_callbacks = [before]
        job.post_read_callbacks = [after]
        monkeypatch.setattr(job.device, "read", read)
        monkeypatch.setattr(job, "_log_relative_intensity_of_ir_led", lambda: events.append("reference"))
        monkeypatch.setattr(job, "_unblock_internal_event", lambda: events.append("notify"))
        if fail_acquisition:
            with pytest.raises(exc.CalibrationError):
                job.record()
        else:
            job.record()
        assert events == ["before", "read", "after", "reference"] + ([] if fail_acquisition else ["notify"])
