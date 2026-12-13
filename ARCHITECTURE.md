# Pioreactor architecture overview

Pioreactor is a distributed control system for small bioreactors. A **leader** coordinates experiments and stores cluster history. Each **worker** runs the processes that read sensors and control its hardware. A leader can also be a worker, so a single device can run the whole system.

Three relationships explain most of the architecture:

- **HTTP connects control surfaces to units.** The web UI and MCP tools call the leader API, which coordinates requests to each unit's API.
- **MQTT connects running jobs to each other and to the UI.** Jobs publish measurements, settings, states, and events; subscribers react to them. MQTT also carries live setting changes.
- **The leader records selected MQTT messages in SQLite.** Live messaging and historical storage are separate paths.

This describes the implementation in the current checkout as of 2026-11-08. The touchscreen entry point under `frontend/src/kiosk/` is currently a placeholder; the broader kiosk and autonomous-unit designs are separate from the runtime described here.

## Runtime topology

```mermaid
flowchart TB
    UI["Browser UI<br/>React + MUI"]
    MCP["MCP client"]

    subgraph Leader["Leader: cluster coordination and history"]
        API["Flask /api<br/>experiments, inventory, orchestration"]
        MCPAPI["Flask /mcp"]
        LH["Leader Huey queue and consumer<br/>fan-out and maintenance tasks"]
        Broker["MQTT broker<br/>normally Mosquitto on the leader"]
        Streamer["mqtt_to_db_streaming"]
        DB[("SQLite<br/>cluster metadata and history")]
    end

    subgraph Unit["Each worker, including a leader acting as a worker"]
        UA["Flask /unit_api<br/>operations on this unit"]
        UH["Local Huey queue and consumer"]
        Job["pio run processes<br/>jobs and actions"]
        HW["Hardware helpers<br/>PWM, ADC, DAC, GPIO, sensors"]
        Local[("Local state and artifacts<br/>SQLite caches and YAML files")]
    end

    UI -->|HTTP| API
    MCP -->|HTTP| MCPAPI
    MCPAPI -->|leader API calls| API
    API -->|enqueue fan-out| LH
    LH -->|HTTP| UA
    UA -->|enqueue work| UH
    UH -->|launch pio run| Job
    Job --> HW
    Job <--> Local
    API <--> DB
    API -->|live setting commands| Broker
    Broker -->|live updates over MQTT WebSocket| UI
    Job -->|measurements, state, events| Broker
    Broker -->|commands and subscribed data| Job
    Broker --> Streamer
    Streamer -->|selected messages to rows| DB
```

The two role boxes may occupy the same machine. They show responsibilities, rather than requiring separate hosts. A leader acting as a worker uses its own unit API and the same local Huey consumer for device operations. Every unit exposes `/unit_api`; only the leader registers `/api` and `/mcp`.

In production, **lighttpd** serves the built frontend, passes API requests to **Flask through FastCGI**, and normally proxies the browser's `/mqtt` WebSocket connection to Mosquitto. Python jobs connect using their configured MQTT broker address. External brokers and custom browser connections are configurable.

Entry points: [Flask application](core/pioreactor/web/app.py), [FastCGI entry point](core/pioreactor/web/fcgi.py), [lighttpd routing](packaging/runtime-files/lighttpd/50-pioreactorui.conf), and [browser MQTT provider](frontend/src/providers/MQTTContext.js).

## Control and execution

### Web API boundaries

The web backend is part of the same Python package as the device runtime, but its responsibilities are divided deliberately.

| Component | Responsibility | Relationship to the rest of the system |
| --- | --- | --- |
| [`web/api.py`](core/pioreactor/web/api.py) | Leader-facing routes, experiments, inventory, historical queries, and cluster operations | Reads or changes cluster metadata and coordinates unit requests. Some routes publish MQTT commands directly. |
| [`web/unit_api.py`](core/pioreactor/web/unit_api.py) | Operations owned by one unit | Validates local requests and delegates longer work to local Huey tasks; owns local files, job operations, and device settings. |
| [`web/tasks.py`](core/pioreactor/web/tasks.py) | Asynchronous execution | Launches CLI processes, performs maintenance and hardware actions, and sends HTTP requests to units. Runs through a separate Huey consumer. |
| [`web/fanout.py`](core/pioreactor/web/fanout.py) | Select a group of units | Broadcasts to all units, workers, or workers belonging to an experiment through task helpers. |
| [`web/cache.py`](core/pioreactor/web/cache.py) | Cache selected reads from workers | Avoids repeatedly fetching the same unit information; mutation paths invalidate relevant entries. |
| [`web/mcp.py`](core/pioreactor/web/mcp.py) | MCP tools for cluster control and inspection | Primarily wraps leader HTTP APIs and also exposes selected database queries and export artifacts. |

Each unit's Flask process and Huey consumer share a **local SQLite-backed task queue** configured in [`web/config.py`](core/pioreactor/web/config.py). This task database is separate from experiment history. Task responses include a task ID and result URL; callers can poll until a task succeeds or fails.

### Starting a job

Starting stirring from the main UI follows this path:

```mermaid
sequenceDiagram
    participant UI as Browser
    participant API as Leader API
    participant LH as Leader Huey
    participant UA as Unit API
    participant UH as Unit Huey
    participant Job as Stirring process
    participant MQTT as MQTT broker

    UI->>API: POST job start for unit and experiment
    API->>API: Check assignment and active inventory record
    API->>LH: Enqueue unit request
    API-->>UI: Task ID and result URL
    LH->>UA: POST /unit_api/jobs/run/job_name/stirring
    UA->>UH: Enqueue pio_run
    UH->>Job: Launch pio run stirring
    Job->>Job: Initialize job and hardware
    Job->>MQTT: Publish state and settings
    MQTT-->>UI: Live updates
    Note over LH,UH: Task results report dispatch and startup
    Note over Job: The job continues as an independent process
```

The local `pio_run` task launches a subprocess and watches for an early failure. The long-running control loop lives in that subprocess. A successful task result establishes startup or command completion according to the operation; it does not establish that a long-running experiment has finished.

Source path: [`utils/jobs.js`](frontend/src/utils/jobs.js) → [`run_job_on_unit_in_experiment`](core/pioreactor/web/api.py) → [`run_job`](core/pioreactor/web/unit_api.py) → [`pio_run`](core/pioreactor/web/tasks.py) → [`cli/run.py`](core/pioreactor/cli/run.py).

### CLI, jobs, actions, and automations

| Piece | Purpose | Main implementation |
| --- | --- | --- |
| `pio` | Local commands and the usual entry point for launching a device activity | [`cli/pio.py`](core/pioreactor/cli/pio.py), [`cli/run.py`](core/pioreactor/cli/run.py) |
| `pios` | Leader-side commands targeting several units, such as config synchronization and updates | [`cli/pios.py`](core/pioreactor/cli/pios.py) |
| Background job | A persistent activity such as stirring, OD reading, growth-rate calculation, or monitoring | [`background_jobs/`](core/pioreactor/background_jobs/) |
| Action | A bounded operation such as a pump run, LED change, camera snapshot, or self-test | [`actions/`](core/pioreactor/actions/) |
| Automation | A background job that applies a control policy, such as maintaining temperature or deciding when to dose | [`automations/`](core/pioreactor/automations/), family bases under [`background_jobs/`](core/pioreactor/background_jobs/) |

[`BackgroundJob`](core/pioreactor/background_jobs/base.py) supplies the common lifecycle, MQTT connections, published settings, state transitions, logging, and cleanup hooks. Jobs normally move from `init` to `ready`, can pause as `sleeping`, and stop as `disconnected`; MQTT last-will behavior can report `lost`. The local [`JobManager`](core/pioreactor/utils/job_manager.py) records process IDs and job metadata for inspection and stopping.

[`AutomationJob`](core/pioreactor/automations/base.py) extends that foundation with measurement listeners and execution helpers. Dosing, temperature, and LED families add their domain behavior. Concrete policies can run on a timer or react to a new measurement. An automation can call an action directly within its process: a dosing policy calls pump functions, which reach the hardware helpers. Such a call does not need another trip through HTTP or the CLI.

## Live state and experimental data

### MQTT is the connection between running components

Common job topics follow:

```text
pioreactor/<unit>/<experiment>/<job>/<setting>
pioreactor/<unit>/<experiment>/<job>/<setting>/set
```

For example, `stirring/target_rpm` reports a setting, while `stirring/target_rpm/set` requests a change. Jobs subscribe to settable fields, apply changes through their setters, and publish their resulting values. `$state` exposes job state. Retained messages let new subscribers discover the latest published values.

The UI subscribes through [`MQTTContext.js`](frontend/src/providers/MQTTContext.js). Its setting changes go through HTTP routes, which translate requests into MQTT `/set` messages. The shared Python transport helpers live in [`pubsub.py`](core/pioreactor/pubsub.py), which contains both MQTT and HTTP utilities. Typed payloads are defined in [`structs.py`](core/pioreactor/structs.py).

A representative feedback loop is:

1. **OD reading** samples photodiodes, applies the configured reference, blank, calibration, and optional fusion transformations, and publishes measurements.
2. **Growth-rate calculation** subscribes to OD data and publishes filtered/normalized OD and growth-rate estimates.
3. **A dosing automation** subscribes to its required measurements and decides whether to exchange liquid. Different policies can use calibrated OD, fused OD, normalized OD, or growth rate.
4. **Pump actions** drive the hardware and report dosing events. [`bioreactor.py`](core/pioreactor/bioreactor.py) owns canonical local variables such as liquid volume and media fraction, persists their updates, and publishes them.
5. **The UI and historical recorder** consume these messages independently.

The database is outside this measurement-to-action path. Jobs communicate through MQTT and local function calls rather than querying historical readings for each control decision.

### Historical recording is a separate subscriber

The leader's [`mqtt_to_db_streaming`](core/pioreactor/background_jobs/leader/mqtt_to_db_streaming.py) job maps selected topics to parsers and destination tables. [`Sqlite3Worker`](core/pioreactor/utils/sqlite_worker.py) serializes and batches the resulting writes into the configured experiment database. The Flask API queries that database for charts, logs, experiment metadata, and exports.

This creates two views of the same experiment: **live state arrives through MQTT**, while **history arrives through HTTP queries of SQLite**. Seeing a live reading does not by itself prove it has been recorded. The streamer records configured topic mappings, rather than archiving every MQTT message.

## Ownership and storage

An **experiment** groups data and activities across units. The leader stores experiment definitions and worker assignments. A **unit** identifies a physical device; a **job** is a running activity associated with a unit and an experiment. System work outside a named experiment uses the intentional `$experiment` placeholder, defined in [`whoami.py`](core/pioreactor/whoami.py).

| State | Owner and storage | Used by |
| --- | --- | --- |
| Experiments, assignments, inventory, readings, events, and recorded logs | Leader SQLite database, normally `$DOT_PIOREACTOR/storage/pioreactor.sqlite` | Leader API, charts, export and backup actions |
| Local model assignment and active status | Unit persistent SQLite metadata; leader inventory mirrors these values | Hardware selection, safety limits, and local job-start checks |
| Local bioreactor variables and protocol sessions | Unit persistent SQLite metadata | Jobs, actions, and protocol flows |
| Running-job metadata, published-setting records, and temporary caches | Unit temporary SQLite metadata, normally under `$RUN_PIOREACTOR/cache` | JobManager, hardware coordination, and APIs |
| Huey tasks and results | Separate local SQLite task database under `$RUN_PIOREACTOR/cache` | Flask and Huey consumer |
| Calibration and estimator artifacts | YAML under `$DOT_PIOREACTOR/storage/calibrations/` and `storage/estimators/` | Sensor transformations and calibrated hardware actions |
| Configuration, profiles, model definitions, hardware definitions, and descriptors | Files under `$DOT_PIOREACTOR` | Runtime configuration, orchestration, and UI discovery |
| Latest published settings and states | Retained MQTT messages at the configured broker | Jobs and UI subscribers |

The storage paths above are defaults. [`paths.py`](core/pioreactor/paths.py), [`config.py`](core/pioreactor/config.py), and [`sqlite_cache.py`](core/pioreactor/utils/sqlite_cache.py) determine the effective locations. Production normally uses `/home/pioreactor/.pioreactor` for persistent application data and `/run/pioreactor` for temporary runtime data. Development can point both elsewhere.

Configuration merges shared `config.ini` with local `unit_config.ini`. [`unit_model.py`](core/pioreactor/unit_model.py) and [`unit_active.py`](core/pioreactor/unit_active.py) own local model and active-state persistence. [`hardware.py`](core/pioreactor/hardware.py) layers HAT and model YAML definitions and exposes the hardware mapping used by PWM, ADC, DAC, temperature, and GPIO utilities.

## Profiles, protocols, and plugins

These three extension mechanisms operate at different levels:

- **Experiment profiles coordinate activities over time.** YAML describes job starts, stops, setting changes, conditions, and repetitions across units. [`experiment_profiles/`](core/pioreactor/experiment_profiles/) defines and validates the format and expressions; the leader's [`actions/leader/experiment_profile.py`](core/pioreactor/actions/leader/experiment_profile.py) schedules actions and issues API requests. Profiles orchestrate jobs whose control loops continue on their units.
- **Protocols produce calibration or estimator artifacts.** [`calibrations/session_flow.py`](core/pioreactor/calibrations/session_flow.py) drives step transitions; [`structured_session.py`](core/pioreactor/calibrations/structured_session.py) persists sessions. The unit session API and Huey tasks execute hardware steps. Both CLI and UI use the shared session machinery. Calibration mappings and estimator models have separate artifact stores and APIs, even though they share protocol infrastructure. See [protocols](core/pioreactor/calibrations/protocols/README.md) and [estimators](core/pioreactor/estimators/README.md).
- **Plugins extend the available runtime behavior.** [`plugin_management/`](core/pioreactor/plugin_management/) discovers installed entry points and Python files. Plugins can register jobs, automation policies, API routes, MCP tools, and UI descriptors. `PLUGINS_DEV` can select a development plugin directory.

## Frontend composition

[`App.jsx`](frontend/src/App.jsx) provides routing, theming, configuration loading, experiment context, and the shared MQTT provider. Pages such as `ExperimentOverview`, `Pioreactor`, `Protocols`, and `ExportData` combine HTTP reads and mutations with MQTT subscriptions. Reusable controls and charts live in [`components/`](frontend/src/components/); [`utils/tasks.js`](frontend/src/utils/tasks.js) handles asynchronous task polling.

Much of the UI is **descriptor-driven**: APIs expose metadata describing jobs, settings, automation forms, and charts. Built-in YAML descriptors are provisioned from [`packaging/shared-assets/pioreactor/ui/`](packaging/shared-assets/pioreactor/ui/), and plugins can supply additions. These descriptors describe presentation and available controls; Python runtime code owns the behavior and validation.

## Packaging and development

| Area | What it contributes |
| --- | --- |
| [`core/pioreactor/`](core/pioreactor/) | Python runtime, CLI, hardware control, domain logic, Flask APIs, and MCP server |
| [`frontend/`](frontend/) | React application and Vite build; generated UI assets are packaged under `core/pioreactor/web/static/` |
| [`packaging/shared-assets/`](packaging/shared-assets/) | Initial SQL schema, example configuration, profiles, camera tuning, UI metadata, and export dataset definitions |
| [`packaging/runtime-files/`](packaging/runtime-files/) | lighttpd configuration, systemd services, environment defaults, and operational scripts |
| [`core/update_scripts/`](core/update_scripts/) | Upgrade steps for existing installations |
| [`core/tests/`](core/tests/), [`core/tests/web/`](core/tests/web/), [`frontend/src/__tests__/`](frontend/src/__tests__/) | Runtime, API, and frontend tests |

The separate **CustoPiZer** project consumes packaging assets to build Raspberry Pi images and owns image-specific boot, networking, and first-boot behavior. This repository also contains an experimental [generic Linux leader installer](packaging/linux-leader/README.md). Production services are managed by systemd; the shared [environment file](packaging/runtime-files/pioreactor.env) supplies runtime paths and executable locations.

The root [`Makefile`](Makefile) lists development commands. Local development typically runs three services: `make web-dev` for Flask, `make huey-dev` for queued work, and `make frontend-dev` for Vite. Vite proxies API and MQTT traffic to the local backend services. Load the project environment with `direnv exec .` and use `.venv` for Python commands; the interpreter and environment roots determine which configuration, plugins, and hardware definitions the process sees.

## Availability boundaries

Hardware loops run on the unit, so losing the browser or web server does not inherently stop an already-running job. Losing the leader or broker affects MQTT commands, telemetry, inter-job measurement delivery, and leader-side profile coordination. A running job may continue its local work, but its behavior depends on whether it needs fresh messages from another component.

The current runtime centralizes experimental history on the leader. Unit caches and MQTT client queues do not constitute a durable local measurement archive or guarantee backfill after an outage. This distinction matters when planning offline operation: keeping an actuator running, retaining measurements, and restoring a complete experiment record are separate capabilities.
