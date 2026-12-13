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

Automation runs publish their results to `events/<family>_automation` and
setting changes to `events/<family>_automation_settings_changed`, where
`<family>` is `dosing`, `led`, or `temperature`. A subscriber joining later
can read the current result from the retained `<family>_automation/latest_event`
setting. The database records event history from `events/<family>_automation`
so refreshing the snapshot on reconnect adds no history entry.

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
