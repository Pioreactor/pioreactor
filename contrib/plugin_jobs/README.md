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

Each condition is logged once and re-arms when a reading returns to normal, at most once
every 30 minutes per condition, so a value hovering at its threshold does not fill
`pioreactor.log`. Alerts are also published to
`pioreactor/<leader>/$experiment/culture_watcher/alert`.

### Install

On the leader:

```bash
sudo install -o pioreactor -g www-data -m 664 culture_watcher.py /home/pioreactor/.pioreactor/plugins/
```

```bash
sudo -u pioreactor pio plugins list
```

```bash
sudo -u pioreactor pio run culture_watcher
```

To keep it running across reboots, start it the way the other long-running jobs are
started, with `pioreactor_startup_run@culture_watcher`.

### Thresholds

Override per run:

```bash
sudo -u pioreactor pio run culture_watcher --max-od 2.0 --max-temperature-drift 1.0
```

Or set defaults in `/home/pioreactor/.pioreactor/config.ini`:

```ini
[culture_watcher.config]
stalled_below=0.0
runaway_above=1.5
max_od=3.0
max_temperature_drift=2.0
```

Every threshold is also settable at runtime over MQTT, which clears the alerts it governs:

```bash
sudo -u pioreactor pio mqtt -t "pioreactor/+/+/culture_watcher/#"
```

### Remove

```bash
sudo -u pioreactor pio kill --job-name culture_watcher
```

```bash
sudo rm /home/pioreactor/.pioreactor/plugins/culture_watcher.py
```

### Tests

The threshold logic is covered by `core/tests/test_culture_watcher_plugin.py`, which loads
this file by path:

```bash
direnv exec . .venv/bin/pytest core/tests/test_culture_watcher_plugin.py
```
