PRAGMA foreign_keys = ON;

-- Fail the upgrade if pre_update.sh skipped columns on a unit with a database.
SELECT software_version FROM workers LIMIT 0;
SELECT pump_name, pump_model FROM dosing_events LIMIT 0;
SELECT model_name, model_version, software_version FROM experiment_worker_assignments_history LIMIT 0;

-- Replay 26.9.0 for standalone databases that were dormant while joined.
CREATE TABLE IF NOT EXISTS experiment_chart_preferences (
    experiment TEXT NOT NULL PRIMARY KEY,
    overview_chart_keys TEXT,
    pioreactor_chart_keys TEXT,
    FOREIGN KEY (experiment) REFERENCES experiments (
        experiment
    ) ON DELETE CASCADE
);

-- Replay 26.13.0 for joined leader-workers whose 26.12.0 updater skipped its SQL.

-- Limit media-rate calculations to the recent dosing window.
CREATE INDEX IF NOT EXISTS dosing_events_exp_timestamp_ix
ON dosing_events (experiment, timestamp);

CREATE TABLE IF NOT EXISTS experiment_unit_colors (
    experiment TEXT NOT NULL,
    pioreactor_unit TEXT NOT NULL,
    color TEXT NOT NULL,
    PRIMARY KEY (experiment, pioreactor_unit),
    FOREIGN KEY (experiment) REFERENCES experiments (
        experiment
    ) ON DELETE CASCADE
);

BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS insert_experiment_worker_assignments_history;
CREATE TRIGGER IF NOT EXISTS insert_experiment_worker_assignments_history
AFTER INSERT ON experiment_worker_assignments
BEGIN
    INSERT INTO experiment_worker_assignments_history (
        pioreactor_unit, experiment, assigned_at, model_name, model_version, software_version
    )
    SELECT NEW.pioreactor_unit, NEW.experiment, NEW.assigned_at, model_name, model_version, software_version
    FROM workers WHERE pioreactor_unit = NEW.pioreactor_unit;
END;
COMMIT;

CREATE TABLE IF NOT EXISTS self_test_results (
    run_id TEXT NOT NULL,
    pioreactor_unit TEXT NOT NULL,
    test_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    model_name TEXT,
    model_version TEXT,
    hardware_version TEXT,
    firmware_version TEXT,
    software_version TEXT NOT NULL,
    rpi_version TEXT,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    error TEXT,
    measurements TEXT NOT NULL CHECK (json_type(measurements) = 'object'),
    PRIMARY KEY (run_id, test_name) ON CONFLICT IGNORE
);

CREATE INDEX IF NOT EXISTS self_test_results_unit_started_at_ix
ON self_test_results (pioreactor_unit, started_at DESC);

CREATE INDEX IF NOT EXISTS self_test_results_test_name_ix
ON self_test_results (test_name);

-- Export time bounds compare UTC timestamps as text, including the millisecond suffix.
BEGIN IMMEDIATE;
DROP VIEW IF EXISTS pioreactor_unit_activity_data_rollup;
CREATE VIEW IF NOT EXISTS pioreactor_unit_activity_data_rollup AS
SELECT
    experiment,
    pioreactor_unit,
    strftime('%Y-%m-%dT%H:%M:00.000Z', timestamp) AS timestamp,
    avg(od_reading) AS avg_od_reading,
    avg(od_fused) AS avg_od_fused,
    avg(normalized_od_reading) AS avg_normalized_od_reading,
    avg(temperature_c) AS avg_temperature_c,
    avg(growth_rate) AS avg_growth_rate,
    avg(measured_rpm) AS avg_measured_rpm,
    sum(add_media_ml) AS sum_add_media_ml,
    sum(remove_waste_ml) AS sum_remove_waste_ml,
    sum(add_alt_media_ml) AS sum_add_alt_media_ml
FROM pioreactor_unit_activity_data
GROUP BY experiment, pioreactor_unit, 3;
COMMIT;

-- Let the volume and alt-media charts sample each unit's history instead of reading every row.
-- Rebuild each index in its own transaction, to block other writers as briefly as possible.
BEGIN IMMEDIATE;
DROP INDEX IF EXISTS liquid_volumes_ix;
CREATE INDEX IF NOT EXISTS liquid_volumes_ix
ON liquid_volumes (experiment, pioreactor_unit, timestamp);
COMMIT;

BEGIN IMMEDIATE;
DROP INDEX IF EXISTS alt_media_fractions_ix;
CREATE INDEX IF NOT EXISTS alt_media_fractions_ix
ON alt_media_fractions (experiment, pioreactor_unit, timestamp);
COMMIT;

-- Keep independent pumps in dosing_events without creating empty role rollups.
BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS update_pioreactor_unit_activity_data_from_dosing_events;
CREATE TRIGGER IF NOT EXISTS update_pioreactor_unit_activity_data_from_dosing_events AFTER INSERT ON dosing_events
WHEN new.event IN ('add_media','remove_waste','add_alt_media')
BEGIN
    INSERT INTO pioreactor_unit_activity_data(pioreactor_unit, experiment, timestamp, add_media_ml, remove_waste_ml, add_alt_media_ml) VALUES (
        new.pioreactor_unit, new.experiment, new.timestamp,
        CASE WHEN new.event = 'add_media' THEN new.volume_change_ml END,
        CASE WHEN new.event = 'remove_waste' THEN new.volume_change_ml END,
        CASE WHEN new.event = 'add_alt_media' THEN new.volume_change_ml END
    )
    ON CONFLICT(experiment, pioreactor_unit, timestamp) DO UPDATE SET
        add_media_ml=COALESCE(excluded.add_media_ml, pioreactor_unit_activity_data.add_media_ml),
        remove_waste_ml=COALESCE(excluded.remove_waste_ml, pioreactor_unit_activity_data.remove_waste_ml),
        add_alt_media_ml=COALESCE(excluded.add_alt_media_ml, pioreactor_unit_activity_data.add_alt_media_ml)
    ;
END;
COMMIT;

CREATE TABLE IF NOT EXISTS job_runs (
    job_run_id TEXT NOT NULL PRIMARY KEY,
    experiment TEXT NOT NULL REFERENCES experiments(experiment) ON DELETE CASCADE,
    pioreactor_unit TEXT NOT NULL,
    job_name TEXT NOT NULL,
    automation_name TEXT,
    job_source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE INDEX IF NOT EXISTS job_runs_experiment_ix
ON job_runs (experiment, job_name, pioreactor_unit, started_at);

-- Changes are self-contained because the start event can be missed during an outage.
CREATE TABLE IF NOT EXISTS job_setting_changes (
    experiment TEXT NOT NULL REFERENCES experiments(experiment) ON DELETE CASCADE,
    pioreactor_unit TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    job_name TEXT NOT NULL,
    job_run_id TEXT NOT NULL,
    automation_name TEXT,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    setting TEXT NOT NULL,
    datatype TEXT NOT NULL,
    settable INTEGER NOT NULL CHECK (settable IN (0, 1)),
    unit TEXT,
    change_type TEXT NOT NULL CHECK (change_type IN ('initial', 'updated', 'removed')),
    value TEXT,
    CHECK ((change_type = 'removed' AND value IS NULL)
        OR (change_type <> 'removed' AND value IS NOT NULL AND json_valid(value))),
    PRIMARY KEY (job_run_id, sequence) ON CONFLICT IGNORE
);

CREATE INDEX IF NOT EXISTS job_setting_changes_time_ix
ON job_setting_changes (experiment, timestamp DESC, job_run_id, sequence DESC);

CREATE INDEX IF NOT EXISTS job_setting_changes_series_ix
ON job_setting_changes (experiment, job_name, setting, pioreactor_unit, timestamp);
