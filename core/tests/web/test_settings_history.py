# -*- coding: utf-8 -*-
from datetime import datetime
from datetime import timezone
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from msgspec import ValidationError
from msgspec.yaml import decode
from pioreactor.structs import ChartOverlay
from pioreactor.web.app import modify_app_db


def add_change(
    run: str, sequence: int, value: str | None, hour: int = 13, unit: str = "unit1", experiment: str = "exp1"
) -> None:
    change_type = "removed" if value is None else ("initial" if sequence == 1 else "updated")
    modify_app_db(
        """INSERT INTO job_setting_changes (experiment, pioreactor_unit, timestamp, job_name, job_id,
           sequence, setting, datatype, settable, change_type, value)
           VALUES (?, ?, ?, 'demo', ?, ?, 'target', 'float', 1, ?, ?)""",
        (experiment, unit, f"2023-10-01T{hour}:00:00.000Z", run, sequence, change_type, value),
    )


def test_history_limit_and_prior_values_are_scoped_to_run(client: FlaskClient) -> None:
    add_change("one", 1, "null")
    add_change("one", 2, "false")
    add_change("one", 3, None)
    add_change("two", 1, "0", hour=14)
    add_change("other", 1, "55", unit="unit2")
    add_change("excluded", 1, "33", unit="unit3", experiment="exp2")

    url = "/api/experiments/exp1/job_setting_changes"
    page = client.get(url + "?job_name=demo&setting=target&pioreactor_unit=unit1&limit=3").get_json()
    assert page["total"] == 4
    assert {r["pioreactor_unit"] for r in page["options"]} == {"unit1", "unit2"}
    new, removed, updated = page["changes"]
    assert new["settable"] is True
    assert new["value"] == 0 and not new["has_previous"]
    assert removed["change_type"] == "removed" and removed["previous_value"] is False
    assert updated["has_previous"] and updated["previous_value"] is None and updated["value"] is False
    oldest = client.get(url + "?pioreactor_unit=unit1").get_json()["changes"][-1]
    assert oldest["sequence"] == 1 and not oldest["has_previous"]
    assert client.get(url + "?job_name=unrelated").get_json()["total"] == 0
    assert client.get(url + "?limit=50000").status_code == 400


def test_chart_history_returns_values_in_effect_and_closes_runs(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "pioreactor.web.api.current_utc_datetime", lambda: datetime(2023, 10, 1, 16, tzinfo=timezone.utc)
    )
    add_change("one", 1, "0", hour=12)
    add_change("one", 2, "5", hour=13)
    add_change("one", 3, "7", hour=14)
    add_change("one", 4, None, hour=14)
    add_change("two", 1, "2", hour=15)
    add_change("other", 1, "false", unit="unit2")
    add_change("lost", 1, "4", unit="unit2", hour=14)
    add_change("other_exp", 1, "9", experiment="exp2")
    modify_app_db(
        """INSERT INTO job_runs (job_id, experiment, pioreactor_unit, job_name, job_source, started_at, ended_at)
           VALUES ('one', 'exp1', 'unit1', 'demo', 'user', '2023-10-01T12:00:00.000Z', '2023-10-01T14:30:00.000Z'),
                  ('two', 'exp1', 'unit1', 'demo', 'user', '2023-10-01T15:00:00.000Z', NULL),
                  ('no-target', 'exp1', 'unit2', 'demo', 'user', '2023-10-01T15:30:00.000Z', NULL)"""
    )
    url = "/api/experiments/exp1/job_setting_changes/demo/target"
    two_pm = "2023-10-01T14:00:00.000Z"
    data = client.get(url + "?lookback=2&pioreactor_unit=unit1").get_json()
    assert [(row["value"], row["ends_at"]) for row in data] == [(5, two_pm), (7, two_pm), (2, None)]
    # A replacement run ends a value whose stop was never recorded, even if it has no target.
    (lost,) = client.get(url + "?lookback=2&pioreactor_unit=unit2").get_json()
    assert (lost["value"], lost["ends_at"]) == (4, "2023-10-01T15:30:00.000Z")
    assert [row["value"] for row in client.get(url + "?lookback=0").get_json()] == [2]
    assert client.get(url + "?lookback=-1").status_code == 400


def test_history_export_previews_keep_unmatched_changes_and_runs(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[3] / "packaging/shared-assets/pioreactor"
    monkeypatch.setattr("pioreactor.web.api.get_dot_pioreactor_path", lambda: root)
    add_change("matched", 1, "0")
    add_change("missing", 1, "null")
    add_change("missing", 2, None, hour=14)
    add_change("missing", 3, "5", hour=15)
    modify_app_db(
        """INSERT INTO job_runs (job_id, experiment, pioreactor_unit, job_name, job_source, started_at, ended_at)
           VALUES ('matched', 'exp1', 'unit1', 'demo', 'experiment_profile', '2023-10-01T12:00:00Z', '2023-10-01T14:00:00Z'),
                  ('no-settings', 'exp1', 'unit2', 'demo', 'user', '2023-10-01T13:00:00Z', NULL)"""
    )
    url = "/api/datasets/exportable"
    datasets = {row["dataset_name"] for row in client.get(url).get_json()}
    assert {"job_runs", "job_setting_changes"} <= datasets
    assert not any(name.endswith("_automation_settings") for name in datasets)
    runs = client.get(f"{url}/job_runs/preview").get_json()
    assert {r["job_id"] for r in runs} == {"matched", "no-settings"}
    changes = client.get(f"{url}/job_setting_changes/preview").get_json()
    assert len(changes) == 4
    by_key = {(c["job_id"], c["sequence"]): c for c in changes}
    assert by_key["matched", 1]["job_source"] == "experiment_profile"
    assert by_key["matched", 1]["run_ended_at"] == "2023-10-01T14:00:00Z"
    assert by_key["matched", 1]["effective_until"] == by_key["matched", 1]["run_ended_at"]
    assert by_key["missing", 1]["run_started_at"] is None
    assert by_key["missing", 1]["value"] == "null"
    assert by_key["missing", 1]["effective_until"] == by_key["missing", 2]["timestamp"]
    assert by_key["missing", 2]["value"] is None
    assert by_key["missing", 2]["effective_until"] is None
    assert by_key["missing", 3]["effective_until"] is None


def test_built_in_chart_overlays(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[3] / "packaging/shared-assets/pioreactor"
    monkeypatch.setattr("pioreactor.web.api.get_dot_pioreactor_path", lambda: root)
    charts = {row["chart_key"]: row for row in client.get("/api/charts/descriptors").get_json()}
    assert charts["stirring_rates"]["series_label"] == "Measured"
    assert charts["stirring_rates"]["overlays"] == [
        {"setting": "stirring/target_rpm", "label": "Target", "stroke": "dashed"}
    ]
    assert charts["temperature"]["overlays"][0]["label"] == "Target"
    assert charts["temperature"]["overlays"][0]["setting"] == "temperature_automation/target_temperature"
    assert charts["optical_density"]["overlays"] == []
    assert charts["normalized_optical_density"]["overlays"] == [
        {"value": 1.0, "label": "Initial OD", "stroke": "dotted"}
    ]


@pytest.mark.parametrize(
    "fields", ["", "value: 0\nsetting: stirring/target_rpm", "value: .inf", "value: .nan"]
)
def test_invalid_chart_overlay(fields: str) -> None:
    with pytest.raises(ValidationError):
        decode(f"label: Baseline\n{fields}".encode(), type=ChartOverlay)
