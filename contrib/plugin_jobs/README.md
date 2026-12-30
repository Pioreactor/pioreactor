# Drop-in plugins

Optional plugin jobs that are not part of the Pioreactor package. Each is a single file
with no dependencies beyond the installed `pioreactor` package, so it is added by copying
one file onto the leader and removed by deleting that copy. Nothing in `core/` imports
them, and no install or update script touches them.

## culture_watcher

Watches the cluster's live MQTT data during a run and logs an alert when a culture or a
unit looks wrong. It only listens: it never changes a setting, dose or temperature.

It reports:

- **stalled growth**: growth rate below `stalled_below` (default `0.0` per hour)
- **implausible growth**: growth rate above `runaway_above` (default `1.5` per hour), which
  usually means the blank or the OD calibration is off, not a fast culture
- **runaway OD**: normalized OD above `max_od` (default `3.0`)
- **temperature drift**: more than `max_temperature_drift` °C (default `2.0`) from the
  unit's own target, naming whether it is above or below, since the Pioreactor heats but
  cannot cool

Each condition is logged once until it clears or its threshold changes, so a unit that
stays too cool does not fill `pioreactor.log`. Alerts also go to
`pioreactor/<leader>/$experiment/culture_watcher/alert`, which the UI's log feed and any
MQTT client can subscribe to.

### Install

On the leader:

```bash
cp culture_watcher.py ~/.pioreactor/plugins/
```

```bash
pio plugins list
```

```bash
pio run culture_watcher
```

To keep it running across reboots, start it the way the other long-running jobs are
started, with `pioreactor_startup_run@culture_watcher`.

### Thresholds

Override per run:

```bash
pio run culture_watcher --max-od 2.0 --max-temperature-drift 1.0
```

Or set defaults in `~/.pioreactor/config.ini`:

```ini
[culture_watcher.config]
stalled_below=0.0
runaway_above=1.5
max_od=3.0
max_temperature_drift=2.0
```

Every threshold is also settable at runtime over MQTT, which clears the alerts it governs:

```bash
pio mqtt -t "pioreactor/+/+/culture_watcher/#"
```

### Remove

```bash
pio kill --job-name culture_watcher
```

```bash
rm ~/.pioreactor/plugins/culture_watcher.py
```

### Tests

The threshold logic is covered by `core/tests/test_culture_watcher_plugin.py`, which loads
this file by path:

```bash
direnv exec . .venv/bin/pytest core/tests/test_culture_watcher_plugin.py
```
