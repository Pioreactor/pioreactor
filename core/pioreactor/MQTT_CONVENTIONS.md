# MQTT topic conventions

Start with `pioreactor/<unit>/<experiment>/`. The suffix tells subscribers
what a message means and determines how a bridged worker routes it.

| What the publisher means | Suffix | Example | Worker bridge |
| --- | --- | --- | --- |
| Report a job setting, state, or measurement | `<job>/<setting>` | `stirring/target_rpm`, `od_reading/od1` | Out to leader |
| Request a change to a settable job setting | `<job>/<setting>/set` | `stirring/target_rpm/set` | In from leader, targeted or broadcast |
| Report a discrete event | `events/<name>` | `events/dosing`, `events/led_change` | Out to leader |
| Ask a job to perform a one-shot action | `<job>/commands/<verb>` | `monitor/commands/identify`, `monitor/commands/blink_error` | Identify comes in from the leader. Error blinks stay local. |

Retain a value when a subscriber joining later needs the latest state, as
with `leds/intensity` or `od_blank/means`. Publish events and one-shot
commands without retention. For example, a late subscriber can read the
current LED intensities without replaying the last LED change or identify blink.
`events` is a reserved job name.

Jobs publish non-retained `events/job_run` messages at startup and shutdown.
Both carry the same `job_id`, start time, job name, source and optional automation.
An absent end time means the end is unknown. `events/job_setting_changed`
carries the initial value and subsequent effective changes, ordered by a
per-run sequence. A removal has an explicit `removed` change type. Replaying
retained settings on reconnect does not generate events. History defaults to
`settable` for published settings except `state`. Use `record_history: False`
for sensitive values or frequent control outputs, or `True` to include a
read-only setting. These events follow the same delivery guarantees as other
experiment telemetry.

Automations use the same job history topics. Filter `events/job_setting_changed`
by `job_name` (for example, `temperature_automation`) and `automation_name`.
Each message includes `settable`, which indicates whether the setting accepts
MQTT changes. A declared setting with no value yet has no history entry.
An explicit JSON `null` is a value and has a different change type from a removal.

Automation results use `events/<family>_automation`, where `<family>` is `dosing`,
`led`, or `temperature`. A subscriber joining later can read the current result
from the retained `<family>_automation/latest_event` setting. The database records
results from the event stream so reconnecting adds no history entry.

## Choosing a bridge route

The worker's outbound `+/+/+` filter after `pioreactor/<unit>/` matches both
`<experiment>/<job>/<setting>` and `<experiment>/events/<name>`. New event
names fit that rule automatically. A new one-shot command needs an explicit
inbound rule only when the leader must reach a bridged worker. Use `$broadcast`
in the unit position when the receiving jobs support a broadcast.

Some topics have a specific owner or scope. The leader publishes the retained
`pioreactor/<unit>/$experiment/assignment` for one worker. The experiment
profile runner publishes `experiment_profile/<job_id>/experiment_profile_name`
on the leader's broker, where the database writer consumes it directly.

When adding a topic shape, add a representative case to
[`test_bridge_routes_each_topic_once`](../tests/test_local_bridge.py). Expect
one matching direction (`in` or `out`), or zero for a local-only message.
For a rename, check publishers, subscription filters, and callbacks that split
the topic into levels.

See the [bridge filters](local_bridge.py), [MQTT payload types](structs.py),
and [database subscriptions](background_jobs/leader/mqtt_to_db_streaming.py).
