# -*- coding: utf-8 -*-
from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import datetime
from datetime import timezone
from pathlib import Path
from statistics import mean
from statistics import median

import pytest
from pioreactor import structs
from pioreactor.calibrations.protocols.od_standards import _calculate_curve_data
from pioreactor.utils.akimas import akima_fit

CurveFitter = Callable[[list[float], list[float]], structs.CalibrationCurveData]


@pytest.fixture(scope="module")
def measured_standards() -> tuple[list[float], list[list[float]]]:
    """Load 90° readings from 16 anonymized Pioreactor 20ml v1.1 units."""
    # The first row contains reference OD600 values. Each remaining row is a unit's
    # voltages in the same order, rounded to microvolts and stripped of identifiers.
    path = Path(__file__).with_name("data") / "od600_20ml_v1_1_90_degree_voltages.tsv"
    with path.open(newline="") as fixture:
        standards, *voltages = [list(map(float, row)) for row in csv.reader(fixture, delimiter="\t")]
    assert len(standards) == 8
    assert len(voltages) == 16
    assert all(len(curve) == len(standards) for curve in voltages)
    return standards, voltages


def _fit_od_calibration(
    standards: list[float], voltages: list[float], fit: CurveFitter
) -> structs.OD600Calibration:
    return structs.OD600Calibration(
        calibration_name="measured-standards",
        calibrated_on_pioreactor_unit="unit1",
        created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        curve_data_=fit(standards, voltages),
        recorded_data={"x": standards, "y": voltages},
        ir_led_intensity=0.0,  # Unused by the curve fit or inverse.
        angle="90",
        pd_channel="2",
    )


@pytest.mark.parametrize(
    ("fit", "max_mae"),
    [
        pytest.param(_calculate_curve_data, 0.020, id="default-standards-spline"),
        pytest.param(akima_fit, 0.015, id="akima"),
    ],
)
def test_od_calibration_predicts_held_out_interior_standards(
    measured_standards: tuple[list[float], list[list[float]]],
    fit: CurveFitter,
    max_mae: float,
) -> None:
    standards, voltage_curves = measured_standards
    errors = []
    for voltages in voltage_curves:
        # Keep the blank and highest standard so inversion stays within the training domain.
        for i in range(1, len(standards) - 1):
            cal = _fit_od_calibration(
                standards[:i] + standards[i + 1 :],
                voltages[:i] + voltages[i + 1 :],
                fit,
            )
            estimated_od = cal.y_to_x(voltages[i], enforce_bounds=True)
            errors.append(abs(estimated_od - standards[i]))

    # Allow fit improvements without pinning exact coefficients or ranking the fitters.
    assert mean(errors) < max_mae


def test_shared_akima_predicts_interior_standards_on_a_held_out_unit(
    measured_standards: tuple[list[float], list[list[float]]],
) -> None:
    standards, voltage_curves = measured_standards
    anchor = standards.index(0.585)
    normalized_curves = [
        [(voltage - curve[0]) / (curve[anchor] - curve[0]) for voltage in curve] for curve in voltage_curves
    ]

    errors = []
    for unit, held_out in enumerate(normalized_curves):
        # The other units have measured these reference levels. Only the blank and
        # anchor of the held-out unit contribute to its voltage normalization.
        training_curves = normalized_curves[:unit] + normalized_curves[unit + 1 :]
        template = [median(voltages) for voltages in zip(*training_curves, strict=True)]
        cal = _fit_od_calibration(standards, template, akima_fit)
        for i in range(1, len(standards) - 1):
            if i != anchor:
                estimated_od = cal.y_to_x(held_out[i], enforce_bounds=True)
                errors.append(abs(estimated_od - standards[i]))

    assert mean(errors) < 0.007
    assert max(errors) < 0.030
