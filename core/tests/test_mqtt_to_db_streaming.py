# -*- coding: utf-8 -*-
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any

import pioreactor.background_jobs.leader.mqtt_to_db_streaming as m2db
import pytest
from msgspec.json import decode
from msgspec.json import encode
from pioreactor import structs
from pioreactor.automations import temperature  # noqa: F401
from pioreactor.automations.base import AutomationJob
from pioreactor.config import config
from pioreactor.config import temporary_config_change
from pioreactor.pubsub import Client
from pioreactor.pubsub import collect_all_logs_of_level
from pioreactor.pubsub import create_client
from pioreactor.pubsub import publish
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_testing_experiment_name
from pioreactor.whoami import get_unit_name
from tests.utils import FakeMQTTClient
from tests.utils import wait_for
from tests.utils import wait_for_broker

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_SQL_DIR = REPO_ROOT / "packaging" / "shared-assets" / "sql"


@pytest.mark.parametrize("values", [{"1": 15.0, "4": 55.0, "5": 23.49}, {}])
def test_pwm_channels_parse_without_leader_hardware_or_model(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, float]
) -> None:
    monkeypatch.setattr(
        "pioreactor.hardware.get_pioreactor_model", lambda: pytest.fail("Leader model lookup")
    )
    monkeypatch.setattr(
        "pioreactor.hardware.get_pwm_to_pin_map", lambda: pytest.fail("Leader hardware lookup")
    )
    timestamp = current_utc_datetime()
    row = m2db.parse_pwm_channel_dcs(
        "pioreactor/worker01/experiment/pwms/channel_dc",
        encode(structs.PWMDutyCycles(timestamp=timestamp, channels=values)),
    )
    assert row["pioreactor_unit"] == "worker01"
    assert row["experiment"] == "experiment"
    assert row["timestamp"] == timestamp
    assert {key: row[key] for key in row if key.startswith("channel_")} == {
        f"channel_{channel}": values.get(str(channel), 0.0) for channel in range(1, 6)
    }


@pytest.fixture(autouse=True)
def isolate_ingestion_sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Each test declares its own topic filters. Only restarts within a test share a session.
    client_ids: set[str] = set()

    def create_test_client(client_id: str, **kwargs: Any) -> Client:
        client_id = f"pytest-{client_id}"
        client_ids.add(client_id)
        return create_client(client_id=client_id, **kwargs)

    monkeypatch.setattr(m2db, "create_client", create_test_client)
    yield
    for client_id in client_ids:
        with create_client(client_id=client_id, randomize_client_id=False, clean_session=True) as client:
            wait_for_broker(client)


@pytest.fixture
def streaming_database(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[tuple[sqlite3.Cursor, str]]:
    database = tmp_path / "pioreactor.sqlite"
    experiment = request.node.name
    with (
        temporary_config_change(config, "storage", "database", str(database)),
        closing(sqlite3.connect(database, autocommit=True)) as connection,
    ):
        connection.executescript((SHARED_SQL_DIR / "create_tables.sql").read_text())
        connection.executescript((SHARED_SQL_DIR / "create_triggers.sql").read_text())
        connection.execute(
            "INSERT INTO experiments (experiment, created_at, started_at) VALUES (?1, ?2, ?2)",
            (experiment, current_utc_datetime().isoformat()),
        )
        yield connection.cursor(), experiment


@pytest.mark.parametrize("qos", [1, 2])
def test_writer_resumes_queued_data_without_replaying_control_commands(
    streaming_database: tuple[sqlite3.Cursor, str], qos: int
) -> None:
    cursor, experiment = streaming_database
    unit = get_unit_name()
    topic = f"pioreactor/{unit}/{experiment}/probe/value"
    cursor.execute("CREATE TABLE probe (value INTEGER)")

    def parse(topic: str, payload: bytes) -> dict[str, int]:
        return {"value": int(payload)}

    parsers = [m2db.TopicToParserToTable(topic, parse, "probe")]
    with m2db.MqttToDBStreamer(unit, experiment, parsers) as job:
        wait_for_broker(job.ingestion_client)
        publish(topic, "1", qos=qos)
        assert wait_for(lambda: cursor.execute("SELECT value FROM probe").fetchall() == [(1,)])

    publish(topic, "2", qos=qos)
    publish(f"pioreactor/{unit}/{experiment}/mqtt_to_db_streaming/$state/set", "disconnected", qos=qos)

    with m2db.MqttToDBStreamer(unit, experiment, parsers) as job:
        assert wait_for(lambda: cursor.execute("SELECT value FROM probe").fetchall() == [(1,), (2,)])
        wait_for_broker(job.ingestion_client)
        assert job.state == job.READY


def test_offset_log_timestamps_are_stored_as_utc(streaming_database: tuple[sqlite3.Cursor, str]) -> None:
    cursor, experiment = streaming_database
    row = m2db.parse_logs(
        f"pioreactor/unit1/{experiment}/logs/ui/info",
        encode(
            {
                "level": "INFO",
                "source": "ui",
                "task": "qa",
                "message": "test",
                "timestamp": "2026-01-01T09:00:00.777-05:00",
            }
        ),
    )
    cursor.execute(
        "INSERT INTO logs (experiment, pioreactor_unit, timestamp, message, source, level, task) "
        "VALUES (:experiment, :pioreactor_unit, :timestamp, :message, :source, :level, :task)",
        row,
    )
    assert cursor.execute("SELECT timestamp FROM logs").fetchone() == ("2026-01-01T14:00:00.777Z",)


def test_activity_triggers_merge_readings_without_rowid(
    streaming_database: tuple[sqlite3.Cursor, str],
) -> None:
    cursor, experiment = streaming_database
    assert cursor.execute(
        "SELECT wr FROM pragma_table_list WHERE name = 'pioreactor_unit_activity_data'"
    ).fetchone() == (1,)

    key = (experiment, "unit-a", "2026-01-01T12:00:00.000Z")
    cursor.execute(
        "INSERT INTO temperature_readings (experiment, pioreactor_unit, timestamp, temperature_c) "
        "VALUES (?, ?, ?, 25.0)",
        key,
    )
    cursor.execute(
        "INSERT INTO growth_rates (experiment, pioreactor_unit, timestamp, rate) VALUES (?, ?, ?, 0.1)",
        key,
    )

    assert cursor.execute(
        "SELECT temperature_c, growth_rate FROM pioreactor_unit_activity_data"
    ).fetchall() == [(25.0, 0.1)]


@pytest.mark.parametrize("leader", [True, False])
def test_ingestion_client_resubscribes_to_database_topics(
    monkeypatch: pytest.MonkeyPatch, leader: bool
) -> None:
    monkeypatch.setattr(m2db, "am_I_leader", lambda: leader)
    topic = "pioreactor/+/+/od_reading/od2"
    client = FakeMQTTClient()
    job = object.__new__(m2db.MqttToDBStreamer)
    object.__setattr__(
        job,
        "topics_and_callbacks",
        [m2db.TopicToCallback(topic, lambda message: None)],
    )

    job._subscribe_to_data(client, None, None, 0, None)
    job._subscribe_to_data(client, None, None, 0, None)

    expected = ["pioreactor/+/$experiment/monitor/versions", topic] if leader else [topic]
    assert client.subscriptions == expected * 2


def assert_streamer_filters_message(experiment: str, payload: bytes) -> None:
    parsed: list[bytes] = []

    def parse_setting(topic: str, value: bytes) -> None:
        parsed.append(value)

    parser = m2db.TopicToParserToTable("pioreactor/unit/+/test_job/some_key", parse_setting, "table_setting")
    with (
        collect_all_logs_of_level("ERROR", "unit", experiment) as errors,
        m2db.MqttToDBStreamer("unit", experiment, [parser]) as job,
    ):
        wait_for_broker(job.ingestion_client)
        # Send a valid message on the same connection to prove the filter had a chance
        # to process the first message before we assert that it skipped the parser.
        job.publish(f"pioreactor/unit/{experiment}/test_job/some_key", payload, retain=False)
        job.publish("pioreactor/unit/control/test_job/some_key", b"control", retain=False)
        assert wait_for(lambda: b"control" in parsed)
    assert parsed == [b"control"]
    assert not errors


def test_testing_data_is_filtered() -> None:
    assert_streamer_filters_message(get_testing_experiment_name(), encode({"int": 4, "ts": 1}))


def test_dosing_and_led_change_events_land_in_db(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch, installed_pumps: None
) -> None:
    from pioreactor.actions.led_intensity import led_intensity
    from pioreactor.actions.pump import add_media

    unit = get_unit_name()
    cursor, exp = streaming_database

    monkeypatch.setattr(m2db, "source_to_sinks", [])
    with m2db.start_mqtt_to_db_streaming() as job:
        wait_for_broker(job.ingestion_client)
        assert led_intensity({"A": 25.0}, unit=unit, experiment=exp, source_of_event="test_suite")
        add_media(
            unit,
            exp,
            ml=1,
            calibration=structs.SimplePeristalticPumpCalibration(
                calibration_name="test",
                curve_data_=structs.PolyFitCoefficients(coefficients=[10.0, 0.0]),
                recorded_data={"x": [], "y": []},
                dc=60,
                hz=100,
                created_at=current_utc_datetime(),
                voltage=-1.0,
                calibrated_on_pioreactor_unit=unit,
            ),
            source_of_event="test_suite",
            logger=job.logger,
            mqtt_client=job.pub_client,
        )
        # add_media publishes progress events while dosing, so the event count is timing-dependent.
        assert wait_for(
            lambda: (
                cursor.execute(
                    "SELECT SUM(volume_change_ml) FROM dosing_events WHERE pioreactor_unit=? AND experiment=?",
                    (unit, exp),
                ).fetchone()[0]
                or 0.0
            )
            == pytest.approx(1.0)
        )

    cursor.execute("SELECT event FROM dosing_events WHERE pioreactor_unit=? AND experiment=?", (unit, exp))
    results = cursor.fetchall()
    assert results and all(event == "add_media" for (event,) in results)
    assert cursor.execute(
        "SELECT channel, intensity, source_of_event FROM led_change_events WHERE pioreactor_unit=? AND experiment=?",
        (unit, exp),
    ).fetchall() == [("A", 25.0, "test_suite")]


@pytest.mark.parametrize("family", ["dosing", "led", "temperature"])
def test_automation_settings_share_job_history_and_results_stay_in_family_events(
    family: str, streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class DemoAutomation(AutomationJob):
        job_name = f"{family}_automation"
        automation_name = "demo"
        published_settings = {
            "target": {"datatype": "float", "settable": True},
            "optional": {"datatype": "string", "settable": True},
        }
        target = 1

    cursor, experiment = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    with m2db.start_mqtt_to_db_streaming() as writer:
        wait_for_broker(writer.ingestion_client)
        with DemoAutomation(unit=get_unit_name(), experiment=experiment) as job:
            job.target = 1.0
            job.target = 1.5
            job.run_once()
        assert wait_for(
            lambda: cursor.execute(
                "SELECT COUNT(*) FROM job_runs WHERE experiment = ? AND ended_at IS NOT NULL", (experiment,)
            ).fetchone()
            == (1,)
        )
        assert cursor.execute(f"SELECT event_name FROM {family}_automation_events").fetchall() == [
            ("NoEvent",)
        ]
        assert (
            cursor.execute(
                """SELECT c.job_name, c.automation_name, c.setting, c.change_type, c.value
               FROM job_setting_changes c JOIN job_runs r USING (job_id, job_name, automation_name)
               WHERE c.experiment = ? ORDER BY c.sequence""",
                (experiment,),
            ).fetchall()
            == [
                (job.job_name, "demo", "target", "initial", "1.0"),
                (job.job_name, "demo", "target", "updated", "1.5"),
            ]
        )


def test_parse_dosing_events_normalizes_timestamp_for_text_comparison() -> None:
    payload = encode(
        structs.DosingEvent(
            volume_change=1.0,
            event="add_media",
            source_of_event="test_suite",
            timestamp=datetime(
                2026,
                1,
                1,
                12,
                0,
                0,
                123456,
                tzinfo=timezone(timedelta(hours=-5)),
            ),
        )
    )

    row = m2db.parse_dosing_events("pioreactor/unit/experiment/events/dosing", payload)

    assert row["timestamp"] == "2026-01-01T17:00:00.123Z"


def test_bioreactor_topics_land_in_db(streaming_database: tuple[sqlite3.Cursor, str]) -> None:
    unit = get_unit_name()
    cursor, exp = streaming_database

    parsers = [
        m2db.TopicToParserToTable(
            "pioreactor/+/+/bioreactor/current_volume_ml",
            m2db.parse_liquid_volume,
            "liquid_volumes",
        ),
        m2db.TopicToParserToTable(
            "pioreactor/+/+/bioreactor/alt_media_fraction",
            m2db.parse_alt_media_fraction,
            "alt_media_fractions",
        ),
    ]

    with m2db.MqttToDBStreamer(unit, exp, parsers) as job:
        wait_for_broker(job.ingestion_client)
        publish(
            f"pioreactor/{unit}/{exp}/bioreactor/current_volume_ml",
            encode(structs.BioreactorValue(timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), value=13.5)),
        )
        publish(
            f"pioreactor/{unit}/{exp}/bioreactor/alt_media_fraction",
            encode(structs.BioreactorValue(timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), value=0.25)),
        )
        assert wait_for(
            lambda: cursor.execute(
                "SELECT liquid_volume FROM liquid_volumes WHERE experiment=?", (exp,)
            ).fetchall()
            == [(13.5,)]
            and cursor.execute(
                "SELECT alt_media_fraction FROM alt_media_fractions WHERE experiment=?", (exp,)
            ).fetchall()
            == [(0.25,)]
        )

    cursor.execute("SELECT timestamp, liquid_volume FROM liquid_volumes WHERE experiment=?", (exp,))
    liquid_volume_results = cursor.fetchall()
    assert liquid_volume_results == [("2026-01-01T00:00:00.000Z", 13.5)]

    cursor.execute("SELECT timestamp, alt_media_fraction FROM alt_media_fractions WHERE experiment=?", (exp,))
    alt_media_results = cursor.fetchall()
    assert alt_media_results == [("2026-01-01T00:00:00.000Z", 0.25)]


def test_empty_payload_is_filtered_early() -> None:
    assert_streamer_filters_message("test_empty_payload_is_filtered_early", b"")


def test_produce_metadata() -> None:
    v = m2db.produce_metadata("pioreactor/leader/exp1/this/is/a/test")
    assert v.pioreactor_unit == "leader"
    assert v.experiment == "exp1"
    assert v.rest_of_topic == ["this", "is", "a", "test"]


def test_table_does_not_exist_in_db_but_parser_exists_logs_write_error(
    streaming_database: tuple[sqlite3.Cursor, str],
) -> None:
    unit = "unit"
    _, exp = streaming_database

    def parse_setting(topic: str, payload: bytes) -> dict:
        return {"some_key": payload}

    parser = m2db.TopicToParserToTable("pioreactor/+/+/test_job/some_key", parse_setting, "table_setting")

    with local_intermittent_storage("mqtt_to_db_streaming") as cache:
        cache.empty()

    with (
        collect_all_logs_of_level("ERROR", unit, exp) as bucket,
        m2db.MqttToDBStreamer(unit, exp, [parser]) as job,
    ):
        # A job can republish its settings on reconnect. Send exactly one write.
        wait_for_broker(job.ingestion_client)
        publish(f"pioreactor/{unit}/{exp}/test_job/some_key", "where_am_i", qos=1, retain=False)
        assert wait_for(lambda: bool(bucket))
        job.write_stats()

    (error,) = bucket
    assert "Unable to persist MQTT data to SQLite" in error["message"]

    with local_intermittent_storage("mqtt_to_db_streaming") as cache:
        assert cache.get("database_write_errors_in_last_60s") == 1
        assert "no such table: table_setting" in str(cache.get("latest_database_write_error"))


def test_database_write_error_stats_reset() -> None:
    class Logger:
        def __init__(self) -> None:
            self.errors: list[str] = []
            self.debugs: list[str] = []

        def error(self, message: str) -> None:
            self.errors.append(message)

        def debug(self, message: str) -> None:
            self.debugs.append(message)

    with local_intermittent_storage("mqtt_to_db_streaming") as cache:
        cache.empty()

    job = m2db.MqttToDBStreamer.__new__(m2db.MqttToDBStreamer)
    job.logger = Logger()
    job._inserts_in_last_60s = 3
    job._database_write_errors_in_last_60s = 0
    job._latest_database_write_error = None

    job.on_database_write_error(
        sqlite3.OperationalError("database or disk is full"),
        "INSERT INTO test_table (id) VALUES (:id)",
        {"id": 1},
    )
    job.write_stats()

    with local_intermittent_storage("mqtt_to_db_streaming") as cache:
        assert cache.get("inserts_in_last_60s") == 3
        assert cache.get("database_write_errors_in_last_60s") == 1
        assert cache.get("latest_database_write_error") == "database or disk is full"

    assert len(job.logger.errors) == 1
    assert job._inserts_in_last_60s == 0
    assert job._database_write_errors_in_last_60s == 0
    assert job._latest_database_write_error is None

    job.write_stats()

    with local_intermittent_storage("mqtt_to_db_streaming") as cache:
        assert cache.get("database_write_errors_in_last_60s") == 0
        assert cache.get("latest_database_write_error") is None


def test_worker_software_version(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor, _ = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    topic = "pioreactor/history-test/$experiment/monitor/versions"

    cursor.execute("INSERT INTO workers (pioreactor_unit, added_at) VALUES ('history-test', '2026-01-01')")

    def version() -> str | None:
        return cursor.execute(
            "SELECT software_version FROM workers WHERE pioreactor_unit = 'history-test'"
        ).fetchone()[0]

    try:
        publish(topic, encode({"app": "26.1"}), retain=True)
        with m2db.start_mqtt_to_db_streaming():
            assert wait_for(lambda: version() == "26.1")
            publish(topic, encode({"app": "26.2"}), retain=True)
            assert wait_for(lambda: version() == "26.2")
    finally:
        publish(topic, None, retain=True)


def test_self_test_events_land_in_db(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor, _ = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    topic = "pioreactor/history-test/$experiment/events/self_test"
    now = current_utc_datetime()
    result = structs.SelfTestResult(
        run_id="example",
        model_name="example",
        model_version="1.0",
        hardware_version="1.1",
        firmware_version=None,
        software_version="26.1",
        rpi_version="Pi",
        test_name="stirring",
        started_at=now,
        finished_at=now,
        passed=True,
        error=None,
        measurements={"measured_rpms": [120, 210]},
    )

    with m2db.start_mqtt_to_db_streaming() as job:
        wait_for_broker(job.ingestion_client)
        publish(topic, encode(result), retain=False)
        assert wait_for(lambda: cursor.execute("SELECT COUNT(*) FROM self_test_results").fetchone() == (1,))
        publish(topic, encode(result), retain=False)
        result.run_id = "second"
        publish(topic, encode(result), retain=False)
        assert wait_for(lambda: cursor.execute("SELECT COUNT(*) FROM self_test_results").fetchone() == (2,))
    assert (
        cursor.execute(
            """SELECT run_id, pioreactor_unit, json_extract(measurements, '$.measured_rpms[1]')
        FROM self_test_results ORDER BY run_id"""
        ).fetchall()
        == [("example", "history-test", 210), ("second", "history-test", 210)]
    )


def test_named_pump_events_keep_identity_and_only_roll_up_roles(
    streaming_database: tuple[sqlite3.Cursor, str],
) -> None:
    cursor, experiment = streaming_database
    for event in ("add_pump", "add_media"):
        payload = encode(
            structs.DosingEvent(
                volume_change=1.0,
                event=event,
                source_of_event="test",
                timestamp=current_utc_datetime(),
                pump_name="glucose",
                pump_model="peristaltic-v1.0",
            )
        )
        row = m2db.parse_dosing_events(f"pioreactor/unit/{experiment}/events/dosing", payload)
        cursor.execute(
            "INSERT INTO dosing_events (experiment,pioreactor_unit,timestamp,volume_change_ml,event,source_of_event,pump_name,pump_model) VALUES (:experiment,:pioreactor_unit,:timestamp,:volume_change_ml,:event,:source_of_event,:pump_name,:pump_model)",
            row,
        )
        if event == "add_pump":
            assert cursor.execute("SELECT count(*) FROM pioreactor_unit_activity_data").fetchone() == (0,)
    assert cursor.execute("SELECT add_media_ml FROM pioreactor_unit_activity_data").fetchall() == [(1.0,)]
    assert cursor.execute("SELECT DISTINCT pump_name,pump_model FROM dosing_events").fetchall() == [
        ("glucose", "peristaltic-v1.0")
    ]


def test_job_history_tracks_only_distinct_effective_values(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Demo(AutomationJob):
        job_name = "demo_automation"
        automation_name = "test"
        published_settings = {
            "speed": {"datatype": "float", "settable": True, "unit": "RPM"},
            "sensitive": {"datatype": "string", "settable": True, "record_history": False},
            "reading": {"datatype": "float", "settable": False},
            "flag": {"datatype": "boolean", "settable": False, "record_history": True},
        }

        def __init__(self, experiment: str) -> None:
            super().__init__(get_unit_name(), experiment)
            self.speed = 1.0
            self.speed = 2.0
            self.sensitive = "private"
            self.reading = 3.0
            self.flag = False

        def set_speed(self, value: float) -> None:
            self.speed = min(5.0, value)

    cursor, experiment = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    monkeypatch.setenv("JOB_SOURCE", "experiment_profile")
    with m2db.start_mqtt_to_db_streaming() as writer:
        wait_for_broker(writer.ingestion_client)
        with Demo(experiment) as job:
            wait_for_broker(job.sub_client)
            job._publish_defined_settings_to_broker(job.published_settings)
            job.speed = 2.0
            job.sensitive = "changed"
            job.set_state(job.SLEEPING)
            job.set_state(job.READY)
            publish(f"pioreactor/{job.unit}/{experiment}/{job.job_name}/speed/set", "7")
            assert wait_for(lambda: job.speed == 5.0)
            job.extra = None
            job.add_to_published_settings("extra", {"datatype": "string", "settable": True})
            job.extra = "hello"
            job.remove_from_published_settings("extra")
            job.add_to_published_settings("extra", {"datatype": "string", "settable": True})

        def get_runs() -> list[tuple]:
            return cursor.execute(
                "SELECT job_id, job_source, automation_name FROM job_runs "
                "WHERE experiment = ? AND ended_at IS NOT NULL",
                (experiment,),
            ).fetchall()

        assert wait_for(lambda: len(get_runs()) == 1)
        run_id, source, automation = get_runs()[0]
        assert run_id == job.job_id
        assert (source, automation) == ("experiment_profile", "test")
        changes = cursor.execute(
            "SELECT sequence, setting, change_type, value, unit, settable FROM job_setting_changes "
            "WHERE job_id = ? ORDER BY sequence",
            (run_id,),
        ).fetchall()
        assert changes == [
            (1, "speed", "initial", "2.0", "RPM", 1),
            (2, "flag", "initial", "false", None, 0),
            (3, "speed", "updated", "5.0", "RPM", 1),
            (4, "extra", "initial", "null", None, 1),
            (5, "extra", "updated", '"hello"', None, 1),
            (6, "extra", "removed", None, None, 1),
            (7, "extra", "initial", '"hello"', None, 1),
        ]
        with Demo(experiment):
            pass
        assert wait_for(lambda: len(get_runs()) == 2)
        assert len({row[0] for row in get_runs()}) == 2


def test_integer_keyed_json_settings_ignore_key_order_in_history(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Demo(AutomationJob):
        job_name = "led_automation"
        automation_name = "demo"
        published_settings = {"channels": {"datatype": "json", "settable": True}}

        def __init__(self, experiment: str) -> None:
            super().__init__(get_unit_name(), experiment)
            self.channels = {1: "A"}

    cursor, experiment = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    with m2db.start_mqtt_to_db_streaming() as writer:
        wait_for_broker(writer.ingestion_client)
        with Demo(experiment) as job:
            assert job.channels == {1: "A"}
            job.channels = {2: "B", 1: "A"}
            job.channels = {1: "A", 2: "B"}

        assert wait_for(
            lambda: cursor.execute(
                "SELECT COUNT(*) FROM job_runs WHERE experiment = ? AND ended_at IS NOT NULL", (experiment,)
            ).fetchone()
            == (1,)
        )
        changes = cursor.execute(
            "SELECT change_type, value FROM job_setting_changes WHERE setting = 'channels' ORDER BY sequence"
        ).fetchall()
        expected = [{"1": "A"}, {"1": "A", "2": "B"}]
        assert [kind for kind, _ in changes] == ["initial", "updated"]
        assert [decode(value) for _, value in changes] == expected


def test_duplicate_history_and_late_start_do_not_reopen_run(
    streaming_database: tuple[sqlite3.Cursor, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor, experiment = streaming_database
    monkeypatch.setattr(m2db, "source_to_sinks", [])
    now = current_utc_datetime()
    run = structs.JobRun("id", "demo", None, "user", now, now)
    change = structs.JobSettingChange("id", "demo", None, 1, now, "rate", "float", True, None, "initial", 0)
    with m2db.start_mqtt_to_db_streaming() as writer:
        wait_for_broker(writer.ingestion_client)
        topic = f"pioreactor/unit/{experiment}/events"
        with create_client() as client:
            wait_for_broker(client)
            client.publish(f"{topic}/job_run", encode(run), qos=2)
            run.ended_at = None
            client.publish(f"{topic}/job_run", encode(run), qos=2)
            for _ in range(2):
                client.publish(f"{topic}/job_setting_changed", encode(change), qos=2)
            change.sequence = 2
            change.change_type = "updated"
            change.value = 1.0
            client.publish(f"{topic}/job_setting_changed", encode(change), qos=2)
        assert wait_for(
            lambda: cursor.execute("SELECT MAX(sequence) FROM job_setting_changes").fetchone() == (2,)
        )
        assert cursor.execute("SELECT COUNT(*) FROM job_setting_changes").fetchone() == (2,)
        assert cursor.execute("SELECT ended_at IS NOT NULL FROM job_runs WHERE job_id = 'id'").fetchall() == [
            (1,)
        ]
