# -*- coding: utf-8 -*-
from __future__ import annotations

from datetime import datetime
from datetime import timezone
from typing import Any

import pytest
from pioreactor import structs
from pioreactor.calibrations.protocols import od_fusion_offset
from pioreactor.calibrations.protocols import od_fusion_standards
from pioreactor.calibrations.session_flow import SessionContext
from pioreactor.calibrations.session_flow import SessionInputs
from pioreactor.calibrations.structured_session import CalibrationSession
from pioreactor.calibrations.structured_session import utc_iso_timestamp
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.utils.akimas import akima_eval
from pioreactor.utils.akimas import akima_fit


def _example_akima() -> structs.AkimaFitData:
    return akima_fit([0.0, 1.0, 2.0, 3.0], [1.0, 3.0, 2.0, 5.0])


def _example_estimator() -> structs.ODFusionEstimator:
    akima = _example_akima()
    return structs.ODFusionEstimator(
        estimator_name="base-estimator",
        calibrated_on_pioreactor_unit="unit1",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ir_led_intensity=10.0,
        angles=["45"],
        mu_splines={"45": akima},
        sigma_splines_log={"45": akima},
        min_logc=0.1,
        max_logc=1.2,
        sigma_floor=0.01,
        recorded_data={"base": "data"},
    )


def test_affine_transform_preserves_signal_at_transformed_concentrations() -> None:
    akima = _example_akima()
    transformed = od_fusion_offset._affine_transform_cubic_fit_data(akima, scale_logc=2.0, offset_logc=1.0)

    for logc in [0.0, 0.25, 0.75, 1.25, 1.75, 2.25, 2.75, 3.0]:
        assert akima_eval(transformed, 2.0 * logc + 1.0) == pytest.approx(akima_eval(akima, logc))


def test_affine_transform_cubic_fit_data_rejects_non_positive_scale() -> None:
    akima = _example_akima()

    with pytest.raises(ValueError, match="Scale must be positive"):
        od_fusion_offset._affine_transform_cubic_fit_data(akima, scale_logc=0.0, offset_logc=1.0)


def test_apply_logc_affine_to_estimator_applies_transform() -> None:

    with temporary_config_change(config, "od_reading.config", "ir_led_intensity", "70"):

        estimator = _example_estimator()

        updated = od_fusion_offset._apply_logc_affine_to_estimator(
            estimator,
            estimator_name="updated",
            calibrated_on_unit="unit2",
            scale_logc=2.0,
            offset_logc=1.0,
            standards=[{"od": 0.3}],
            source_unit="unit1",
            source_estimator_name="base-estimator",
        )

        assert updated.estimator_name == "updated"
        assert updated.calibrated_on_pioreactor_unit == "unit2"
        assert updated.min_logc == pytest.approx(1.2)
        assert updated.max_logc == pytest.approx(3.4)
        assert updated.angles == ["45"]
        assert updated.mu_splines["45"].knots == [1.0, 3.0, 5.0, 7.0]
        assert updated.sigma_splines_log["45"].knots == [1.0, 3.0, 5.0, 7.0]

        recorded_data = updated.recorded_data
        assert recorded_data["base_recorded_data"] == {"base": "data"}
        assert recorded_data["standards"] == [{"od": 0.3}]

        transform: dict[str, Any] = recorded_data["transform"]
        assert transform["type"] == "logc_affine"
        assert transform["scale_logc"] == 2.0
        assert transform["offset_logc"] == 1.0
        assert transform["source_unit"] == "unit1"
        assert transform["source_estimator_name"] == "base-estimator"
        assert transform["source_ir_led_intensity"] == 10.0


def test_get_default_estimator_name_uses_source_name_and_persists_on_context() -> None:
    session = CalibrationSession(
        session_id="session-1",
        protocol_name="od_fusion_offset",
        target_device="od_fused",
        status="in_progress",
        step_id="name",
        data={"source_estimator_name": "base-estimator"},
        created_at=utc_iso_timestamp(),
        updated_at=utc_iso_timestamp(),
    )
    ctx = SessionContext(
        session=session,
        mode="cli",
        inputs=SessionInputs(None),
        collected_calibrations=[],
    )

    default_name = od_fusion_offset._get_default_estimator_name(ctx)

    assert default_name.startswith("base-estimator-offset-")
    assert ctx.data["default_name"] == default_name


def test_record_observation_uses_shared_stir_loading_images() -> None:
    session = CalibrationSession(
        session_id="session-1",
        protocol_name="od_fusion_offset",
        target_device="od_fused",
        status="in_progress",
        step_id="record_observation",
        data={"standard_index": 2},
        created_at=utc_iso_timestamp(),
        updated_at=utc_iso_timestamp(),
    )
    ctx = SessionContext(
        session=session,
        mode="ui",
        inputs=SessionInputs(None),
        collected_calibrations=[],
    )

    step = od_fusion_offset.RecordObservation().render(ctx)

    assert step.metadata == {
        "loading_images": od_fusion_standards._od_fusion_stir_loading_images(),
        "primary_action_label": "Take OD readings",
    }
