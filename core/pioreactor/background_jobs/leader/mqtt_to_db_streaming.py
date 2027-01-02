# -*- coding: utf-8 -*-
import datetime
import sqlite3
from json import dumps
from typing import Callable
from typing import cast

import click
from msgspec import Struct
from msgspec.json import decode as msgspec_loads
from msgspec.structs import asdict
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.automations import events as automation_events  # noqa: F401
from pioreactor.background_jobs.base import LongRunningBackgroundJob
from pioreactor.config import config
from pioreactor.config import uses_local_mqtt_bridge
from pioreactor.pubsub import Client
from pioreactor.pubsub import create_client
from pioreactor.pubsub import QOS
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils.sqlite_worker import Sqlite3Worker
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.utils.timing import to_iso_format
from pioreactor.whoami import am_I_leader
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import UNIVERSAL_EXPERIMENT


sqlite3.register_adapter(datetime.datetime, to_iso_format)


type ParsedSqliteRow = dict[str, pt.Sqlite3CompatibleTypes]


class MetaData(Struct):
    pioreactor_unit: pt.Unit
    experiment: pt.Experiment
    rest_of_topic: list[str]


class TopicToParserToTable(Struct):
    """

    parser:
     - must return a dictionary | list[dictionary] with the column names as keys (order isn't important)
     - `produce_metadata` is a helper function, see definition.
     - parsers can return None as well, to skip adding the row to the database.
    """

    topic: str | list[str]
    parser: Callable[[str, pt.MQTTMessagePayload], ParsedSqliteRow | list[ParsedSqliteRow] | None]
    table: str

    def __repr__(self) -> str:
        return f"TopicToParserToTable(topic='{self.topic}', table='{self.table}', parser=...)"


class TopicToCallback(Struct):
    topic: str | list[str]
    callback: Callable[[pt.MQTTMessage], None]


class MqttToDBStreamer(LongRunningBackgroundJob):
    job_name = "mqtt_to_db_streaming"
    _inserts_in_last_60s = 0
    _database_write_errors_in_last_60s = 0
    _latest_database_write_error: str | None = None

    def __init__(
        self,
        unit: pt.Unit,
        experiment: pt.Experiment,
        topics_to_tables: list[TopicToParserToTable],
    ) -> None:
        super().__init__(unit, experiment)
        self.logger.debug(f'Streaming MQTT data to {config["storage"]["database"]}.')
        self._inserts_in_last_60s = 0
        self._database_write_errors_in_last_60s = 0
        self._latest_database_write_error = None
        bridged = uses_local_mqtt_bridge()
        self._unit_topic_prefix = f"pioreactor/{unit}/" if bridged else ""

        self.sqliteworker = Sqlite3Worker(
            config["storage"]["database"],
            max_queue_size=250,
            max_batch_delay_s=0.1,
            raise_on_error=False,
            on_error=self.on_database_write_error,
            require_existing=bridged,
        )

        self.logger.debug(f"Listening to {topics_to_tables}")
        self.topics_and_callbacks = [
            TopicToCallback(
                topic_to_table.topic,
                self.create_on_message_callback(topic_to_table.parser, topic_to_table.table),
            )
            for topic_to_table in topics_to_tables
        ]

        # Only data subscriptions should survive a process restart. Never replay job controls.
        self.ingestion_client = create_client(
            client_id=f"mqtt-to-db-{unit}",
            randomize_client_id=False,
            clean_session=False,
            on_connect=self._subscribe_to_data,
            skip_loop=True,
        )
        # subscribe_and_callback logs callback errors. Keep consuming subsequent messages.
        self.ingestion_client.suppress_exceptions = True
        self.ingestion_client.loop_start()

        self.timer = RepeatedTimer(
            60,
            self.write_stats,
            job_name=self.job_name,
        ).start()

    def write_stats(self) -> None:
        with local_intermittent_storage(self.job_name) as c:
            c["inserts_in_last_60s"] = self._inserts_in_last_60s
            c["database_write_errors_in_last_60s"] = self._database_write_errors_in_last_60s
            if self._latest_database_write_error is not None:
                c["latest_database_write_error"] = self._latest_database_write_error
            elif "latest_database_write_error" in c:
                del c["latest_database_write_error"]

        self._inserts_in_last_60s = 0
        self._database_write_errors_in_last_60s = 0
        self._latest_database_write_error = None

    def on_database_write_error(
        self, error: Exception, query: str, values: tuple[object, ...] | dict[str, object]
    ) -> None:
        self._database_write_errors_in_last_60s += 1
        self._latest_database_write_error = str(error)

        if self._database_write_errors_in_last_60s == 1:
            self.logger.error(f"Unable to persist MQTT data to SQLite: {error}. Data may not be saved.")
            self.logger.debug(f"SQL that failed: `{query}` with values `{values}`")

    def on_disconnected(self) -> None:
        self.timer.cancel()
        self.ingestion_client.shutdown()
        self.sqliteworker.close()  # close the db safely

    def create_on_message_callback(
        self,
        parser: Callable[[str, pt.MQTTMessagePayload], ParsedSqliteRow | list[ParsedSqliteRow] | None],
        table: str,
    ) -> Callable[[pt.MQTTMessage], None]:
        def callback(message: pt.MQTTMessage) -> None:
            if not message.topic.startswith(self._unit_topic_prefix):
                return
            if "/_testing_" in message.topic:
                # filter out testing data from DB
                return

            if not message.payload:
                # filter out empty payloads
                return

            try:
                new_rows = parser(message.topic, message.payload)
            except Exception as e:
                self.logger.warning(f"Encountered error in saving to DB: {e}.")
                self.logger.debug(
                    f"Error in {parser.__name__}. Payload: `{message.payload.decode()}`. Topic: `{message.topic}`",
                    exc_info=True,
                )
                return

            if new_rows is None:
                # parsers can return None to exit out.
                return

            if not isinstance(new_rows, list):
                new_rows = [new_rows]

            for new_row in new_rows:
                cols_placeholder = ", ".join(new_row.keys())
                values_placeholder = ", ".join(":" + c for c in new_row.keys())
                SQL = f"""INSERT INTO {table} ({cols_placeholder}) VALUES ({values_placeholder})"""
                if table == "job_runs":
                    # Both events describe the run. A late start cannot reopen a stopped run.
                    SQL += """ ON CONFLICT(job_run_id) DO UPDATE SET ended_at = excluded.ended_at
                               WHERE job_runs.ended_at IS NULL AND excluded.ended_at IS NOT NULL
                                 AND job_runs.experiment = excluded.experiment
                                 AND job_runs.pioreactor_unit = excluded.pioreactor_unit
                                 AND job_runs.job_name = excluded.job_name"""
                try:
                    self.sqliteworker.execute(SQL, cast(object, new_row))  # type: ignore[arg-type]
                except Exception as e:
                    self.logger.warning(f"Unable to queue MQTT data for table `{table}`: {e!r}")
                    self.logger.debug(f"SQL that caused error: `{SQL}`")
                    return
                self._inserts_in_last_60s += 1

        return callback

    def update_worker_version(self, message: pt.MQTTMessage) -> None:
        if not message.payload:
            return
        app = msgspec_loads(message.payload, type=dict[str, str | None]).get("app")
        if app:
            self.sqliteworker.execute(
                "UPDATE workers SET software_version = ? WHERE pioreactor_unit = ? AND software_version IS NOT ?",
                (app, produce_metadata(message.topic).pioreactor_unit, app),
            )

    def _subscribe_to_data(
        self, client: Client, userdata: object, flags: object, reason_code: object, properties: object
    ) -> None:
        # Paho runs on_connect before dispatching queued messages, including on session resume.
        if reason_code != 0:
            self.logger.error(f"MQTT ingestion connection failed: {reason_code}")
            return
        if am_I_leader():
            self.subscribe_and_callback(
                self.update_worker_version,
                f"pioreactor/+/{UNIVERSAL_EXPERIMENT}/monitor/versions",
                allow_retained=True,
                client=client,
            )
        for topic_and_callback in self.topics_and_callbacks:
            self.subscribe_and_callback(
                topic_and_callback.callback,
                topic_and_callback.topic,  # this can be a str, or list of str
                qos=QOS.EXACTLY_ONCE,
                allow_retained=False,
                client=client,
            )


def produce_metadata(topic: str) -> MetaData:
    # helper function for parsers below
    split_topic = topic.split("/")
    return MetaData(split_topic[1], split_topic[2], split_topic[3:])


def parse_od(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    od_reading = msgspec_loads(payload, type=structs.ODReading)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": od_reading.timestamp,
        "od_reading": od_reading.od,
        "angle": int(od_reading.angle),
        "channel": int(od_reading.channel),
    }


def parse_od_fused(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    od_reading = msgspec_loads(payload, type=structs.ODFused)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": od_reading.timestamp,
        "od_reading": od_reading.od_fused,
    }


def parse_raw_od(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    od_reading = msgspec_loads(payload, type=structs.RawODReading)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": od_reading.timestamp,
        "od_reading": od_reading.od,
        "channel": int(od_reading.channel),
    }


def parse_od_filtered(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    od_reading = msgspec_loads(payload, type=structs.ODFiltered)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": od_reading.timestamp,
        "normalized_od_reading": od_reading.od_filtered,
    }


def parse_ir_led_intensity(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)

    payload_dict = msgspec_loads(payload)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": payload_dict["timestamp"],
        "relative_intensity": payload_dict["relative_intensity_of_ir_led"],
    }


def parse_dosing_events(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    dosing_event = msgspec_loads(payload, type=structs.DosingEvent)
    metadata = produce_metadata(topic)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": to_iso_format(dosing_event.timestamp.astimezone(datetime.timezone.utc)),
        "volume_change_ml": dosing_event.volume_change,
        "event": dosing_event.event,
        "source_of_event": dosing_event.source_of_event,
        **(
            {"pump_name": dosing_event.pump_name, "pump_model": dosing_event.pump_model}
            if dosing_event.pump_name
            else {}
        ),
    }


def parse_experiment_profile_runs(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    return {
        "started_at": current_utc_datetime(),
        "experiment_profile_name": payload.decode("utf-8"),
        "experiment": metadata.experiment,
    }


def parse_led_change_events(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    led_event = msgspec_loads(payload, type=structs.LEDChangeEvent)
    metadata = produce_metadata(topic)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": led_event.timestamp,
        "channel": led_event.channel,
        "intensity": led_event.intensity,
        "source_of_event": led_event.source_of_event,
    }


def parse_growth_rate(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    gr = msgspec_loads(payload, type=structs.GrowthRate)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": gr.timestamp,
        "rate": gr.growth_rate,
    }


def parse_temperature(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    temp = msgspec_loads(payload, type=structs.Temperature)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": temp.timestamp,
        "temperature_c": temp.temperature,
    }


def parse_automation_event(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    event = msgspec_loads(payload, type=structs.subclass_union(structs.AutomationEvent))

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": event.timestamp,
        "message": event.message,
        "data": dumps(event.data) if (event.data is not None) else "",
        "event_name": event.human_readable_name,
    }


def parse_alt_media_fraction(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    bioreactor_value = msgspec_loads(payload, type=structs.BioreactorValue)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": bioreactor_value.timestamp,
        "alt_media_fraction": bioreactor_value.value,
    }


def parse_liquid_volume(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    bioreactor_value = msgspec_loads(payload, type=structs.BioreactorValue)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": bioreactor_value.timestamp,
        "liquid_volume": bioreactor_value.value,
    }


def parse_self_test_result(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    result = msgspec_loads(payload, type=structs.SelfTestResult)
    return {
        **asdict(result),
        "pioreactor_unit": produce_metadata(topic).pioreactor_unit,
        "measurements": dumps(result.measurements),
    }


def parse_logs(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    log = msgspec_loads(payload, type=structs.Log)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": log.timestamp,
        "message": log.message,
        "task": log.task,
        "level": log.level.upper(),
        "source": log.source,  # should be app, ui, etc.
    }


def parse_job_run(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    run = msgspec_loads(payload, type=structs.JobRun)
    return {"experiment": metadata.experiment, "pioreactor_unit": metadata.pioreactor_unit, **asdict(run)}


def parse_job_setting_change(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    change = msgspec_loads(payload, type=structs.JobSettingChange)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        **asdict(change),
        "value": None if change.change_type == "removed" else dumps(change.value, allow_nan=False),
    }


def parse_stirring_rates(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    rpms = msgspec_loads(payload, type=structs.MeasuredRPM)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": rpms.timestamp,
        "measured_rpm": rpms.measured_rpm,
    }


def parse_pwm_channel_dcs(topic: str, payload: pt.MQTTMessagePayload) -> ParsedSqliteRow:
    metadata = produce_metadata(topic)
    duty_cycles = msgspec_loads(payload, type=structs.PWMDutyCycles)

    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": duty_cycles.timestamp,
        "channel_1": duty_cycles.channels.get("1", 0.0),
        "channel_2": duty_cycles.channels.get("2", 0.0),
        "channel_3": duty_cycles.channels.get("3", 0.0),
        "channel_4": duty_cycles.channels.get("4", 0.0),
        "channel_5": duty_cycles.channels.get("5", 0.0),
    }


source_to_sinks: list[TopicToParserToTable] = []


def add_default_source_to_sinks() -> list[TopicToParserToTable]:
    register_source_to_sink(
        [
            TopicToParserToTable("pioreactor/+/+/events/job_run", parse_job_run, "job_runs"),
            TopicToParserToTable(
                "pioreactor/+/+/events/job_setting_changed", parse_job_setting_change, "job_setting_changes"
            ),
            TopicToParserToTable(
                "pioreactor/+/+/growth_rate_calculating/od_filtered",
                parse_od_filtered,
                "od_readings_filtered",
            ),
            TopicToParserToTable(
                [
                    "pioreactor/+/+/od_reading/od1",
                    "pioreactor/+/+/od_reading/od2",
                    "pioreactor/+/+/od_reading/od3",
                    "pioreactor/+/+/od_reading/od4",
                ],
                parse_od,
                "od_readings",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/od_reading/od_fused",
                parse_od_fused,
                "od_readings_fused",
            ),
            TopicToParserToTable(
                [
                    "pioreactor/+/+/od_reading/raw_od1",
                    "pioreactor/+/+/od_reading/raw_od2",
                    "pioreactor/+/+/od_reading/raw_od3",
                    "pioreactor/+/+/od_reading/raw_od4",
                ],
                parse_raw_od,
                "raw_od_readings",
            ),
            TopicToParserToTable("pioreactor/+/+/events/dosing", parse_dosing_events, "dosing_events"),
            TopicToParserToTable(
                "pioreactor/+/+/events/led_change",
                parse_led_change_events,
                "led_change_events",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/growth_rate_calculating/growth_rate",
                parse_growth_rate,
                "growth_rates",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/temperature_automation/temperature",
                parse_temperature,
                "temperature_readings",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/bioreactor/alt_media_fraction",
                parse_alt_media_fraction,
                "alt_media_fractions",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/bioreactor/current_volume_ml",
                parse_liquid_volume,
                "liquid_volumes",
            ),
            TopicToParserToTable("pioreactor/+/+/logs/#", parse_logs, "logs"),
            # TopicToParserToTable(
            #     "pioreactor/+/+/growth_rate_calculating/kalman_filter_outputs",
            #     parse_kalman_filter_outputs,
            #     "kalman_filter_outputs",
            # ),
            TopicToParserToTable(
                "pioreactor/+/+/stirring/measured_rpm", parse_stirring_rates, "stirring_rates"
            ),
            TopicToParserToTable(
                "pioreactor/+/+/od_reading/relative_intensity_of_ir_led",
                parse_ir_led_intensity,
                "ir_led_intensities",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/events/dosing_automation",
                parse_automation_event,
                "dosing_automation_events",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/events/led_automation",
                parse_automation_event,
                "led_automation_events",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/events/temperature_automation",
                parse_automation_event,
                "temperature_automation_events",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/pwms/channel_dc",
                parse_pwm_channel_dcs,
                "pwm_dcs",
            ),
            TopicToParserToTable(
                "pioreactor/+/+/experiment_profile/+/experiment_profile_name",
                parse_experiment_profile_runs,
                "experiment_profile_runs",
            ),
        ]
    )
    if am_I_leader():
        register_source_to_sink(
            TopicToParserToTable(
                f"pioreactor/+/{UNIVERSAL_EXPERIMENT}/events/self_test",
                parse_self_test_result,
                "self_test_results",
            )
        )
    return source_to_sinks


def register_source_to_sink(
    t2p2t: TopicToParserToTable | list[TopicToParserToTable],
) -> list[TopicToParserToTable]:
    """
    Entry point for adding parsers to be used in the job.

    Plugins can use this to register new source -> sinks pairs.
    """
    if isinstance(t2p2t, list):
        source_to_sinks.extend(t2p2t)
    else:
        source_to_sinks.append(t2p2t)
    return source_to_sinks


def start_mqtt_to_db_streaming() -> MqttToDBStreamer:
    source_to_sinks = add_default_source_to_sinks()
    return MqttToDBStreamer(get_unit_name(), UNIVERSAL_EXPERIMENT, source_to_sinks)


@click.command(name="mqtt_to_db_streaming")
def click_mqtt_to_db_streaming() -> None:
    """
    Record MQTT streams in the local database.
    """
    import os

    os.nice(1)

    with start_mqtt_to_db_streaming() as job:
        job.block_until_disconnected()
