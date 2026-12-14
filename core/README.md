# Core runtime

## Model-selected OD acquisition

The native `od_reading` activity selects its device through the existing
HAT → model hardware YAML layering. Built-in 20/40 ml models ship `od.yaml`
with `driver: photodiodes`. The update installs missing defaults on leaders and
workers without overwriting existing selections. Missing `od.yaml` still selects
Eye-spy for compatibility with older installations.
An add-on keeps the unit's existing model identity:

```yaml
# $DOT_PIOREACTOR/hardware/models/<model_name>/<model_version>/od.yaml
driver: turbidvision
options:
  bus: 1
  address: 0x69
```

A unit selects exactly one driver, so two OD devices never run together.
Future models can ship this file as their hardware default.

## One device contract

Every OD device implements `pioreactor.od_devices.ODDevice`, the built-in
photodiodes (`PhotodiodeODDevice`) included. A plugin registers a factory with
`register_od_device`; the factory receives the driver-owned `options` mapping and
a logger, validates the options, and does no acquisition. Core validates only the
outer `driver`/`options` structure; its I²C compatibility check covers built-in
hardware, not external devices.

A device declares `outputs`, one `ODSignal` per logical channel `"1"`–`"4"`:

```python
from pioreactor.structs import ODSignal

ODSignal(name="reflectance", angle="0", scale="unfiltered reflectance / optical output, API 2")
```

- `name` identifies the quantity. Photodiode outputs are named by angle (`"90"`).
- `angle` is optional. Use 0°, 45°, 90°, 135° or 180° when the geometry is known.
- `scale` says what the numbers mean. It must change whenever the same `name`'s
  numbers change meaning: gain, LED intensity, firmware API, units. Photodiode
  scales record the IR LED intensity.
- `calibrated` marks outputs the device converts itself (for example the probe's
  own density). Pioreactor never calibrates those.

Outputs are declared at construction, before any acquisition. `name` and `angle`
stay fixed while the device is open; `scale` may change between reads. Channel 1
is the device's primary biomass signal.

`start()` begins acquisition or resumes it after `pause()`. Sleeping calls
`pause()`, which suspends acquisition while retaining resources. Disconnecting
calls `close()`, which ends acquisition and releases resources whether the device
is running, paused or never started. `read()` returns `None` when nothing is new,
or one acquisition:

```python
from pioreactor.structs import ODDeviceReadings

ODDeviceReadings(timestamp=acquisition_time, values={"1": value})
```

Every batch must contain exactly the declared channels. Its timestamp is timezone-aware and values are finite. Optical-output correction
belongs to the device; normalization by the experiment's initial reading belongs
to Pioreactor's growth model. The device does not publish MQTT.

## The OD job owns everything after acquisition

`ODReader` schedules the device, applies calibrations, and publishes. All primary
readings (`ods`, `od1`–`od4`) use one `ODReading` shape: `timestamp`, `od`,
`channel`, `signal`, `angle` and `calibrated` (`0` or `1`). A calibrated channel also
publishes its uncalibrated value on `raw_od<channel>` in the same shape, and the
leader stores it with its signal and angle in `raw_od_readings`. `source` is the driver name.

`record()` reads once; `snapshot()` waits for fresh data. Python callers normally
use `start_od_reading(interval=5)`, which selects the hardware. `interval=None`
leaves sampling manual. `start_photodiode_od_reading(channels, ...)` and
`start_external_od_reading(...)` take explicit options; both accept
`calibration=True` (active calibrations), `False` (device values), or explicit
calibrations.

The device declares its `acquisition` mode. A `"scheduled"` device measures
during `read()`. The reader publishes `first_od_obs_time` for jobs that need to
avoid these windows. A `"continuous"` device measures independently. Polling it
does not define an acquisition window. TurbidVision uses continuous acquisition.

`PhotodiodeODDevice` owns illumination, ADC sampling, reference correction and
blanking. The existing blank, XR fitting and photodiode self-test workflows
remain specific to this hardware.

## Joint estimation

A plugin can pass `load_estimator=` to `register_od_device`. This zero-argument
loader returns the active `ODJointEstimator` for its driver or `None`. It can be
called before the OD job starts and must not access hardware. The model exposes
`scales`, a mapping of required signal names to their expected scales, and takes
a mapping of those names to values from one acquisition. Each required name must
identify exactly one output. The reader checks scales at startup and on each
batch. The estimator sees device values before per-signal calibration.

A finite result is published on `od_fused` with the batch timestamp. Returning
`None` skips the estimate. Individual readings remain available either way.
XR uses its existing estimator artifact and fitting routine.

Growth and the turbidostat's `auto` mode select `od_fused` when an estimator is
available. They prefer the running reader's `has_estimator` setting and otherwise
check the configured driver. Selection happens at startup. Restart consumers
after changing models or hardware.

## Calibrations

Calibrations are stored per signal, at `od_calibration_device(driver, name)`:
`od90` for photodiodes, `od_<driver>_<name>` otherwise (for example
`od_turbidvision_reflectance`). The job loads the active calibration of each
output's signal and binds it before the device starts.

Invariants, checked when binding and again on every reading:

- A calibration only applies to the driver and signal it was fit on.
- A calibration only applies on the scale it was fit on. A firmware rescale or
  an IR LED intensity change stops calibrated publishing with an error instead of
  publishing wrong OD.
- A device-calibrated output is never calibrated again.
- Signals outside the standards' range clamp to it.

The OD600 standards protocol measures whichever hardware the unit selects. On an
external driver its target is `od_<driver>`:

```sh
pio calibrations run --device od_turbidvision
```

Starting a session needs no hardware; the first measurement discovers the
device's uncalibrated outputs and their scales, and later measurements must match
them. It saves one `ExternalODCalibration` per output, recording `driver`,
`signal` and `signal_scale`. Without a joint estimator, the turbidostat's `auto` mode selects
`od` when one of the driver's signals is calibrated, and follows channel 1.

## Storage and charts

Upgrade the leader before workers. The upcoming migration adds `signal` to
both OD tables and `angle` to `raw_od_readings` without rewriting historical rows.
SQLite stores unspecified geometry as `-1` in both tables so the original
`od_readings.angle NOT NULL` constraint stays in place. Historical raw angles
can also be NULL. MQTT and the API use null, and CSV exports use an empty field.
An angle of zero denotes backscatter.
Older MQTT payloads remain readable. Live and historical charts use signal
names, falling back to angle and then channel for older observations.

When switching hardware, start a new experiment or clear the normalization
cache. The growth model does not detect hardware changes.
