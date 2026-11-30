# -*- coding: utf-8 -*-
import csv
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from datetime import timezone
from pathlib import Path
from statistics import mean

import pytest
from pioreactor import structs
from pioreactor.utils.akimas import akima_fit
from pioreactor.utils.polys import poly_fit
from pioreactor.utils.splines import spline_fit


@pytest.fixture(scope="module")
def angle_trials() -> dict[tuple[str, str], list[tuple[int, float, float]]]:
    measurements = defaultdict(list)
    dataset = Path(__file__).parent / "data" / "od_angle_dataset_original.csv"
    with dataset.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            measurements[row["instrument_number"], row["angle"]].append(
                (int(row["trial_number"]), float(row["concentration_mg_ml"]), float(row["od_reading"]))
            )
    return measurements


def _fit_training_trials(
    instrument: str,
    measurements: list[tuple[int, float, float]],
    fit: Callable[[list[float], list[float]], structs.CalibrationCurveData],
) -> structs.CalibrationBase:
    x = [concentration for trial, concentration, _ in measurements if trial in (1, 2)]
    y = [signal for trial, _, signal in measurements if trial in (1, 2)]
    return structs.CalibrationBase(
        calibration_name="standards",
        calibrated_on_pioreactor_unit=instrument,
        created_at=datetime.now(timezone.utc),
        curve_data_=fit(x, y),
        x="concentration_mg_ml",
        y="Voltage",
        recorded_data={"x": x, "y": y},
    )


@pytest.mark.parametrize("instrument", ["1", "2", "3", "4", "5"])
@pytest.mark.parametrize("angle", ["45", "90", "135"])
@pytest.mark.parametrize("fit", [poly_fit, spline_fit, akima_fit])
def test_curve_predicts_signal_in_held_out_trial(
    instrument: str,
    angle: str,
    fit: Callable[[list[float], list[float]], structs.CalibrationCurveData],
    angle_trials: dict[tuple[str, str], list[tuple[int, float, float]]],
) -> None:
    measurements = angle_trials[instrument, angle]
    # Above saturation the same signal can correspond to two concentrations.
    calibration = _fit_training_trials(instrument, measurements, fit)
    held_out = [(concentration, signal) for trial, concentration, signal in measurements if trial == 3]
    mean_signal = mean(signal for _, signal in held_out)
    total_variation = sum((signal - mean_signal) ** 2 for _, signal in held_out)
    squared_error = sum((calibration.x_to_y(c) - signal) ** 2 for c, signal in held_out)
    # Require at least 80% of the third trial's signal variation to be explained.
    assert squared_error < 0.2 * total_variation


@pytest.mark.parametrize("instrument", ["1", "2", "3", "4", "5"])
def test_90_degree_calibration_recovers_held_out_concentrations(
    instrument: str,
    angle_trials: dict[tuple[str, str], list[tuple[int, float, float]]],
) -> None:
    # The 90° channel rises throughout the sub-1 mg/mL standards on all five instruments.
    measurements = [row for row in angle_trials[instrument, "90"] if row[1] < 1.0]
    calibration = _fit_training_trials(instrument, measurements, spline_fit)
    held_out = [(c, signal) for trial, c, signal in measurements if trial == 3]
    assert held_out
    for concentration, signal in held_out:
        # Allow repeat variability of about 5% of the 0–0.7924 mg/mL calibration range.
        assert calibration.y_to_x(signal) == pytest.approx(concentration, abs=0.04)
