# Agent Guidelines for the Pioreactor Mono-Repo

This repository contains the **executable code for the Pioreactor project**. Its primary sub-directories are:

1. `core/pioreactor` — backend job runtime, hardware helpers, CLI, automations, calibrations, estimators, and web API package.
2. `frontend/src` — React-based web UI.
3. `packaging/` — install, provisioning, and runtime assets used outside the normal Python package runtime.


---

## Local README and AGENTS files

Read the nearest `AGENTS.md` or `README.md` when working in a subtree.

- `AGENTS.md`: repo-wide agent guidance, architecture notes, testing expectations, and search restrictions.
- `README.md`: public project overview, product positioning, purchase link, and docs link.
- `core/README.md`: currently empty placeholder for core package notes.
- `core/pioreactor/estimators/README.md`: estimator terminology, storage, lifecycle, and OD fusion notes.
- `core/pioreactor/calibrations/protocols/README.md`: protocol terminology and calibration-vs-estimator artifact behavior.
- `core/pioreactor/web/AGENTS.md`: Flask API, unit API, Huey, fanout, cache, and request-struct guidance.
- `core/update_scripts/README.md`: update-script sequence, idempotency rules, root context, and SQL tips.
- `frontend/AGENTS.md`: React frontend architecture, MQTT context, and frontend-specific rules.
- `frontend/README.md`: frontend dev-server and production build commands.
- `packaging/README.md`: packaging ownership, shared assets, runtime files, Linux leader installer scope, and HTTPS caveats.
- `packaging/linux-leader/README.md`: experimental generic Linux leader installer usage and limits.
- `packaging/shared-assets/pioreactor/exportable_datasets/README.md`: built-in export dataset descriptor seed files.
- `packaging/shared-assets/pioreactor/ui/README.md`: built-in UI descriptor seed assets.

Look for skills in `.agents/`.

---

## Key components

* **Background Jobs**
  Long-running tasks inherit from `BackgroundJob` in `core/pioreactor/background_jobs/base.py`. Examples include stirring control (`stirring.py`), optical density readings (`od_reading.py`), temperature automation, dosing automation.

* **Automations**
  Higher-level automation logic derives from `AutomationJob` in `core/pioreactor/automations/base.py`. Dosing, temperature, and LED automations are implemented under `core/pioreactor/automations/`.

* **Command-Line Interface**
  The `pio` CLI in `core/pioreactor/cli/pio.py` provides commands to run jobs, adjust settings, view logs, and update software. It checks for first-boot success and ensures the user is not running as root.

* **Configuration System**
  Configuration is loaded through `get_config()` in `core/pioreactor/config.py`, which merges global and unit-specific files and creates additional sections like `PWM_reverse`. A sample development config is provided in `config.dev.ini` with settings for PWM channels, stirring parameters, OD reading, MQTT broker, UI options, and more.

* **Hardware Utilities**
  `core/pioreactor/hardware.py` defines GPIO pin mappings and I2C addresses depending on hardware version. Modules in `core/pioreactor/utils/` implement PWM control, ADC/DAC access, temperature sensors, and network helpers.

* **Data Structures and Messaging**
  Typed message structures for MQTT communication—such as `ODReadings`, `DosingEvent`, and `CalibrationBase`—are defined in `core/pioreactor/structs.py`.

* **Version and Device Info**
  Software version and hardware detection logic reside in `core/pioreactor/version.py`, exposing `__version__` and helper functions like `get_hardware_version()`.

* **Plugin System**
  Additional functionality can be loaded via Python entry points or drop-in `.py` files under `~/.pioreactor/plugins`. Plugins are discovered and registered in `core/pioreactor/plugin_management/__init__.py`.

* **Web API and UI**
  `core/pioreactor/web/` contains the Flask APIs and generated static frontend output. See `core/pioreactor/web/AGENTS.md` for local guidance and the "Web architecture" section below for ownership boundaries.

* **Packaging**
  `packaging/` contains provisioning inputs that seed databases, config directories, system services, and `$DOT_PIOREACTOR`. Some `packaging/runtime-files/` assets are shared into both leader and worker Raspberry Pi images by CustoPiZer; check CustoPiZer sync paths before deciding packaging scope.


---

## Running the system

ALWAYS use the project virtualenv, `.venv`, for any Python, mypy, or pytest commands.
Ignore the system Python version for project work. Use `.venv/bin/python`; this project targets Python 3.13.

## Environment model

This repo's local development behavior depends heavily on environment variables. Many bugs that look like code regressions are actually the process reading from the wrong environment root or using the wrong interpreter. Some useful environment variables:

 - `TESTING=1`
 - `SKIP_PLUGINS=1`
 - `PIO_VENV`
 - `GLOBAL_CONFIG`
 - `RUN_PIOREACTOR`

See all the production environment variables in `packaging/runtime-files/pioreactor.env`.

Do not assume bare `python`, `pytest`, or `mypy` point at the correct interpreter. Prefer `.venv/bin/python`, `.venv/bin/pytest`, and `.venv/bin/mypy`.

`DOT_PIOREACTOR` is the effective data root for much of the application. When debugging filesystem, calibration, profile, plugin, backup/restore, or config issues, confirm which `DOT_PIOREACTOR` root the process is using before changing code.

The local development environment is defined in `.envrc` (gitignored; `.envrc.example` is the template) and loaded by direnv. direnv only loads it through a hook in an interactive shell, so agent and other non-interactive shells start without it: `DOT_PIOREACTOR`, `GLOBAL_CONFIG`, `HARDWARE`, `MODEL_NAME`, `PLUGINS_DEV`, and the rest are unset. Run commands through direnv to load it:

```bash
direnv exec . .venv/bin/pytest core/tests/test_cli.py
```

Symptoms of a missing environment include `HardwareNotFoundError: HAT not found`, "No Pioreactor model assigned", "Missing plugins", and `FileNotFoundError` for `/run/pioreactor/...`. If a test fails this way, rerun it under `direnv exec .` before treating the failure as a regression or as pre-existing.


## Tools & commands

Available commands are listed in the `Makefile`.

---

## Testing

 - Use **pytest** for Python tests. Run specific files or tests and add `--durations=10` to spot slow setup, test calls, and teardown.

  ```bash
  direnv exec . .venv/bin/pytest core/tests/test_cli.py
  ```
 - Don't run tests in parallel.
 - For asynchronous work, replace fixed sleeps with `assert wait_for(...)` from `core/tests/utils.py` to wait for the expected state. For MQTT, call `wait_for_broker(job.sub_client)` before sending a command to a newly subscribed job.
 - Use a test clock or invoke scheduled callbacks directly unless the test measures real elapsed time.
 - Reasons to delete a test include:
    - its conclusion is orthogonal to the logic being written.
    - its preventing a better refactor or feature.
    - its an incredibly trivial feature that is unlikely to be used.
 - Keep mypy green when production Python files change. For test-only changes, run the relevant tests; skip this production-package mypy command because it does not check core/tests:

  ```bash
  .venv/bin/mypy core/pioreactor --ignore-missing-imports
  ```
 - For Python formatting and linting, treat `.pre-commit-config.yaml` as the source of truth:
   - use Black for formatting
   - do not use Ruff

---

## Logging

* All logs are written to **`pioreactor.log`**.
* Wrap entity names in log messages in backticks, and put the entity word directly before calibrations, estimators, and experiments: ``f"Saved calibration `{name}`"``, ``f"... on `{unit}` for experiment `{experiment}`"``. The UI renders these as Chips (see `frontend/src/components/LogMessage.jsx`); the raw log stays plain text.
* To view recent logs:

  ```bash
  pio logs -n 10
  ```

---

## MQTT

When adding or renaming a topic, follow the [MQTT topic conventions](core/pioreactor/MQTT_CONVENTIONS.md)
for naming, retention, and worker bridge routing. Use `pio mqtt` to inspect traffic
or `pio mqtt -t "your/topic/filter"` to follow a subscription.

---

## Search & navigation

When doing global searches of the project, exclude these directories and files, as they are mostly irrelevant, temporary, or computer-generated:

* `core/tests/data/`
* `core/update_scripts/`
* `core/experiments/`
* `core/pioreactor/web/static/`
* `pioreactor.log`
* `mosquitto.log`
* `CHANGELOG.md`
* `scratch/`

However, you may search these if needed to accomplish a task.

---

## CI

We run GitHub Actions for CI, located in `.github/workflows/ci.yaml`.

---

## Important local $DOT_PIOREACTOR filesystem locations

- `.pioreactor/config.ini` contains development configuration parameters.
- `.pioreactor/plugins/` is where Python plugin files (`*.py`) can be added.
- `.pioreactor/experiment_profiles/` stores experiment profiles in YAML format.
- `.pioreactor/storage/` holds the main database, backups, and caches.
- `.pioreactor/storage/calibrations/` stores calibration data.
- `.pioreactor/storage/estimators/` stores estimator data.

Many of the paths above are resolved in practice from `DOT_PIOREACTOR`, not from the git checkout layout. Expect config files, calibrations, experiment profiles, models, exportable datasets, and many plugin/UI extension paths to be rooted there.

---

## Web architecture:

For web and cluster-control changes, decide which ownership boundary is correct before editing:

- `core/pioreactor/web/api.py` owns leader-facing routes, cluster orchestration, and most frontend-facing endpoints.
- `core/pioreactor/web/unit_api.py` owns per-unit routes and unit-local mutations, including many filesystem and calibration operations.
- `core/pioreactor/web/tasks.py` owns Huey tasks, async execution, and wrappers around `pio` / `pios` commands.
- `core/pioreactor/web/fanout.py` owns leader-side broadcast helpers across workers.
- `core/pioreactor/web/cache.py` owns short-TTL leader-side caching for fan-out reads.

A common mistake is patching `api.py` when the real behavior belongs in `unit_api.py` or in the Huey task layer.

Some leader `/api` read endpoints fan out to worker `/unit_api` routes and may use a short-TTL leader-side cache.

---

## Calibration subsystem

Calibrations are a first-class subsystem, not just YAML files on disk.

Important files and areas:

- `core/pioreactor/calibrations/structured_session.py`
- `core/pioreactor/calibrations/session_flow.py`
- `core/pioreactor/web/unit_calibration_sessions_api.py`
- related calibration tests under `core/tests/` and `core/tests/web/`

Calibration changes often span several layers at once:

- storage format and YAML serialization
- protocol registration
- session-flow and step-transition logic
- CLI behavior
- unit API endpoints
- frontend dialogs and charts

When editing calibration behavior, expect to verify both backend tests and the UI/API contract.

---

## Plugin development

In local development, plugin behavior may come from `PLUGINS_DEV` rather than only from installed plugins under `~/.pioreactor/plugins`.

When working on plugins:

- confirm whether the environment is running with `TESTING=1`
- verify which plugin directory is actually being scanned
- remember plugins may register background jobs, automations, API routes, and UI extensions

---

## Database schema

### Virtual experiment placeholder

`UNIVERSAL_EXPERIMENT` (`$experiment`, defined in `core/pioreactor/whoami.py`) is the intentional placeholder for activity outside a named experiment, including self-tests, calibration, monitoring, and system logs. It is not an unexpanded shell variable and need not have a row in `experiments`.

Telemetry and activity-rollup rows may therefore legitimately reference `$experiment` without a parent experiment. `PRAGMA foreign_key_check` can report these rows even in a healthy deployment. Inspect the referenced value before diagnosing corruption; this exception does not make arbitrary missing experiment names valid.

Do not enable blanket foreign-key enforcement on MQTT ingestion, delete these rows as orphans, or create a fake user experiment to satisfy the constraint. Preserve virtual-experiment rows in queries (for example, use a left join for optional experiment metadata); they have no experiment start time. Migration checks must tolerate the known placeholder while still detecting newly broken relationships. See `core/tests/test_sqlite_worker.py::test_sqlite_worker_allows_pseudo_experiment_writes`.

`./packaging/shared-assets/sql/create_tables.sql` and
`./packaging/shared-assets/sql/create_triggers.sql`

---

## Business logic

Make sure to consider the following when editing and reviewing code.

- This software almost always runs on a Raspberry Pi in production. Typically a RPi 4B or RPi Zero 2, maximum 1GB RAM and an 32GB SD card.
- One of the Raspberry Pi's is assigned as the "leader", and this hosts most of the services: web server, MQTT broker, database, etc. It also sends commands to any "workers". The leader can also be a worker. Together, the leader and all the workers are called a "cluster". A cluster can be a small as a single leader+worker. Pioreactors are assigned to be a leader, worker, or both based on the custom image they install.
- Different jobs, like stirring, OD reading, dosing, etc. are controlled by separate Python objects. Some jobs will passively listen for events from other jobs, and change their behavior in response, for example, dosing automations listen to OD readings, and may respond by dosing or not dosing.
- The main "control plane" for the Pioreactor software is the command line interface, pio. For example, when the user starts a activity from the UI, the web server will run `pio run X ...`, which launches a Python process that will instantiate the object the controls the activity.
- Because each activity is a separate Python process, we can modify an activity before running it by changing files on the filesystem.
- The Raspberry Pis / Pioreactors communicate through the local network (in more advanced cases, this network is hosted on the leader). Users control the Pioreactor cluster while being on the same network, and accessing the web UI or the command line of the Pioreactors.
- Leaders talk to Pioreactors via HTTP requests between their respective web servers (using lighttpd + Flask, on port 80 by default). Workers send experiment data back to the leader via MQTT (see below). We expect users to control the leader only (using the web interface or CLI), and let the leader control the workers (there are exceptions).
- The Pioreactor UI also connects to MQTT, and uses it to push and pull live data from the activities in each Pioreactor (states of activities, settings, graphs, etc).

---

## Purpose and usage

The Pioreactor software enables users to control and monitor small-scale bioreactors. It supports features such as:

* Running stirring, optical density measurement, and dosing automatically.
* Managing a cluster of Pioreactors via MQTT and HTTP APIs.
* Applying calibrations for pumps, stirring, and OD readings.
* Scheduling complex experiment profiles that coordinate multiple jobs across workers.

---

## Tickets

Tickets from `tk` look like `pio-xxxx`.

Use tags sparingly. Prefer 2-4 broad tags per ticket: one area tag, one domain tag when relevant, and one concern tag only if it changes how the work should be found later. Do not tag ticket type, priority, status, or temporary review batches; `tk` already tracks those better.
