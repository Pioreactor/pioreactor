# Cluster model: open questions

Status: draft for discussion. Giving every Pioreactor its own screen (see
`frontend/KIOSK.md`) changes what a single Pioreactor is expected to do on its own.
This file collects the questions that raises, groups them by the few decisions they
depend on, and records answers as we make them. `KIOSK.md` stays about the screen.

The screen ships with a v2 Pioreactor, so changing today's software rules (and choosing
v2 hardware to suit them) is in scope. The baseline below is where we start, not a
constraint.

## The picture so far

> **Each Pioreactor owns its local data. While joined, it delegates experiment coordination to its leader.**

These are the goals for v2. The baseline below records what works on current units.

1. **Out of the box, every v2 Pioreactor is standalone:** a one-unit cluster with its
   own broker, database, global UI and screen.
2. **A cluster forms from the leader.** The leader (its screen or the global UI) lists
   standalone units nearby and adds them. Added units become workers. Only an explicit
   leave or removal returns a leader-capable worker to standalone operation.
3. **Workers keep their own experiment history.** The leader coordinates the
   cluster. Each worker saves its assignment locally so it can continue in
   the same experiment away from the leader, even after a reboot.
4. **The leader's screen runs the cluster:** create experiments, assign units, run
   profiles, and see a status tile per unit. A laptop is optional. Each unit's screen
   controls only that unit.
5. **Moving a worker out of network range is supported.** Local control and
   recording continue. The worker reconnects to its leader when possible.
6. **One global UI per cluster.** A worker's address redirects to the leader's UI.
7. **Losing the leader:** restore the latest backup onto another unit, which becomes
   the leader.
8. **Kept simple:** no RTC (time from the network), no bench lock (changes from
   elsewhere just appear live), and an ended experiment returns the unit to idle.

## Today's baseline

Facts the questions below start from:

- **The leader owns the cluster view.** Its broker and database collect cluster data.
  It hosts the global UI, experiments, assignments and profile runner.
- **A new job needs its experiment.** `whoami.get_assigned_experiment_name` reads
  `EXPERIMENT` first. A bridged leader-capable worker can read its own saved
  assignment from SQLite. Other lookups still ask the leader over HTTP.
- **A bridged worker records through a leader outage.** Running jobs publish to local
  Mosquitto. The local `mqtt_to_db_streaming` writes the worker's readings to SQLite,
  and Mosquitto queues selected messages for the leader. On reconnect, the leader's
  own writer records the forwarded readings. [V2 deployment and limits](#v2-worker-mqtt-bridge)
- **A worker with the bridge disabled publishes directly upstream.** Its running jobs
  can continue through a disconnect, with only the MQTT client's in-memory queue for
  pending QoS 1 and 2 messages. Its local database writer is inactive.
- **Config is pushed from the leader** (`pios sync-configs`). Calibrations and
  estimators already live on the unit.
- **Time comes from the leader.** Adding a worker sets its clock and points its chrony
  at the leader (`/etc/chrony/conf.d/pioreactor-leader.conf`, written by
  `pio cluster join`). A Pi 4 / Zero 2 has no battery-backed
  clock, so a unit that reboots away from the network has the wrong time.
- **Images provision the services available on each unit.** Workers join from the
  leader (UI or `pio workers add`). The leader sets up SSH keys, registers the worker,
  stages its shared config with rsync, and invokes `pio cluster join` on the unit. Both sides run
  the same release for this flow.

## The root decision: is the leader a dependency or a coordinator?

Most questions below are really this one.

| Model | Summary | Cost |
| --- | --- | --- |
| 1. Leader-centric | The leader coordinates experiments and holds the only recording of worker telemetry. This is the path for workers with the bridge disabled. | Losing the uplink interrupts recording on the leader. |
| 2. Autonomous units, leader aggregates (the 3D printer farm) | Each unit can run and record on its own. The leader collects, coordinates and shows the whole cluster. | Local data, local experiment identity, and a sync/reconcile story. |
| 3. Peers | No special leader, or an elected one. | Much more complex. Probably not. |

### Membership and connectivity

Target behaviour for a leader-capable unit with local MQTT and SQLite recording.
These decisions supersede the 2026-10-11 restriction on moving an assigned unit
and reopen T1. The baseline above describes current support.

| Behaviour | Connected worker | Disconnected worker | Standalone |
| --- | --- | --- | --- |
| Who coordinates experiments? | Cluster leader | Same leader, temporarily unreachable | This unit |
| Which assignment does the unit use? | Leader's assignment, stored locally | Last confirmed assignment | Assignment retained on departure, if any |
| Record locally and control local jobs | Yes | Yes | Yes |
| Create experiments locally | No | No | Yes |
| On regaining network access | Stay joined | Reconnect to the same leader and reconcile | Stay standalone |

Moving rooms, losing Wi-Fi, losing the leader and restarting the worker all
preserve membership. A disconnected worker can start jobs in its saved
experiment, stop them and change settings. An idle worker stays idle until
assigned or explicitly made standalone. A reboot preserves the assignment
and history. Automatic restart of interrupted jobs is a separate question.

A user can explicitly leave on the unit even if the leader is gone. A user
can also remove a reachable worker from the leader. Once standalone, the unit
controls its own copy and never rejoins just because the old leader returns.
The former leader keeps its cluster history. Joining again is explicit.

### Levels of autonomy

"Can a worker leave the network and still work?" means different things. The first three levels build on one another.

| Level | A unit away from the leader can... | Today |
| --- | --- | --- |
| L0 | keep running jobs it already had | Yes |
| L1 | keep **recording** locally and deliver queued readings when the leader returns | Deployed on bridged workers. Automatic catch-up covers the messages still in the broker queue. |
| L2 | start/stop jobs and change settings from its screen | Partial. Local MQTT and `/unit_api` are available on a bridged worker. Local jobs can use the saved assignment. Screen support is separate. |
| L3 | start a **new experiment** and reconcile it with the leader on return | No |
| L4 | explicitly leave and run standalone with local history | Leader-capable units can leave. T1 preserves the last confirmed assignment and local history. |

L1 allows the worker to keep a local record even
when the outage outlasts the bridge queue. A lasting gap in the leader's copy requires
separate reconciliation.

L2 applies whenever a worker is disconnected, including deliberate moves.
L3 is excluded. L4 requires an explicit membership change.

### Scenarios

An unreachable leader and a worker out of range look the same to the worker.
Neither counts as a request to leave.

| # | Scenario | Needs |
| --- | --- | --- |
| S1 | The leader reboots for an update during a 3-day run (minutes away) | L1 |
| S2 | Flaky Wi-Fi drops a unit for a few minutes, several times a day | L1 |
| S3 | The leader's SD card dies mid-experiment (hours to days away) | L1, plus local data or a fast leader replacement (C3, D5) |
| S4 | A unit is carried out of range and adjusted mid-experiment | L2, then reconnect automatically or explicitly leave for L4 |
| S5 | A unit reboots while the leader is unreachable | L2 with persistent membership, assignment and a usable clock (A3) |
| S6 | Someone wants a single Pioreactor on a desk, no cluster | Standalone from first boot or after explicit leave (L4) |

Bridged workers cover the recording part of S1 and S2. S5 also requires a usable
clock and assignment after the worker reboots. S3 still calls for restoring a leader
backup (D5).

## Questions by area

### A. Autonomy and connectivity

1. Full local control (L2) applies to both planned moves and outages.
2. Where does data go during an outage? On bridged workers the local SQLite writer
   keeps recording, and the broker buffers outbound messages. Worker-local USB export
   and recovery of missed rows from SQLite remain open (C2, C3).
3. Clock: no RTC on v2 (decided), so time comes from the network (the leader's
   chrony). A unit rebooting away from the network (S5) starts from
   `fake-hwclock`'s last saved time. Options: refuse to start jobs until the clock
   syncs, or mark readings "unsynced" and correct on return.
4. On reconnect the broker drains its outbound queue. How should the UI show a worker
   catching up, or a gap that persists after the queue drains?
5. A moved worker keeps trying its configured leader until explicitly removed
   or made standalone. It never selects a new leader automatically.

### B. Experiments

1. The cluster leader owns the experiment while the worker is joined. Upon
   explicit departure the unit takes authority over its own copy.
2. Who can create one? Decided: the leader's screen or the global UI. A laptop is
   optional, so the leader's screen must be able to set up a whole multi-unit
   experiment (create it and add units).
3. A worker controls its own jobs within its assignment.
4. A disconnected worker must leave explicitly before creating experiments.
5. Experiments typically span several units. A worker keeps only its own
   participation in each cluster experiment.
6. Ending, renaming, notes and profiles: leader-only, or the owner's?
7. What does a screen show when the global UI reassigns its unit mid-use? (Open in
   `KIOSK.md`.)

### C. Data

1. A bridged worker owns its local readings. The leader owns the cluster recording
   and experiment metadata. [Database contents by role](#which-data-each-unit-records)
2. The current USB export reads the leader database. Worker-local export would let
   someone retrieve that unit's readings while disconnected.
3. Restore a failed leader from its backup (D5). Recovering newer readings from
   worker databases is a separate, open question.
4. Disk budget and retention on a 32 GB card, per unit.

### D. Roles, membership and unboxing

1. ~~Is the first Pioreactor automatically the leader?~~ Decided: standalone until
   joined. Options were:
   - **Today:** the image decides.
   - **One image, role on first boot:** the screen asks "Start a new cluster" or "Join a
     cluster on this network" (leaders found by mDNS). A unit with no screen falls back
     to today's flow.
   - **Standalone first:** every unit boots as its own leader+worker (a cluster of
     one). Joining another cluster demotes it to a worker. Fits L4.
2. ~~Who approves a join?~~ Decided: units are added from the leader (its screen or the
   global UI), like today's "Add Pioreactor". Standalone units advertise themselves; the
   leader lists the ones it finds. Nothing happens on the joining unit's screen.

   **Join invariant: validate the unit's current state before replacing its shared
   configuration.** The unit must refuse a join while activities are running, while
   it leads other workers, or while it belongs to a different leader. Whether an
   assigned standalone with no running activities should also refuse is open.
   Retrying an interrupted join to the same leader
   is allowed. These checks belong on the joining unit, where its existing membership
   and local database are still available. Copying the destination leader's config
   first would erase the membership information needed to make that decision.

   The incoming config is staged on the unit as `.pioreactor/.incoming-config.ini` and
   always passed to `pio cluster join --staged-config`, which validates it. A fresh worker
   has no `config.ini`, so `pio` can't start; it copies the staged file into place first.
   When a standalone unit joins, it saves its current shared config as
   `config.ini.standalone` before atomically replacing the active `config.ini`. Retrying a
   join to the same leader keeps the saved copy. On a configured unit, validation failures
   leave the active config intact. If reporting to the leader fails after activation,
   retry the join. If the join fails, the leader removes the inventory row it just
   created, so later config syncs don't reach a unit that refused.

2a. What happens to a standalone unit's own history when it joins? No preference yet.
   Lean (cheapest, least surprising): it stays on the unit, read-only and
   USB-exportable, and isn't merged. Merging into the leader can come later.
3. Several clusters on one network: how does a new unit pick, and how is that shown?
4. **Explicit leave works while assigned**, including from an offline unit.
   Keep the model, calibrations, settings, current assignment and
   [local experiment history](#export-after-leaving-a-cluster). An assignment
   alone does not prevent leaving. Existing running-job checks still apply.
   Today the unit's own leave requires stopping activities first, and a leader
   removal stops them. Moving out of range requires neither action.
   A unit ignores a leave request from a leader other than its own (the
   leader's request names itself; the unit's own screen and CLI don't).
   `cluster_membership.leave_cluster` stops jobs, removes the chrony drop-in, and
   changes the active config before reboot. The leader reaches it through
   `DELETE /api/workers/<unit>` → `POST /unit_api/cluster/leave`. The unit can also
   leave from its screen or with `pio cluster leave`. Loss of contact alone never
   changes membership.

   A unit that has `config.ini.standalone` restores it to the active path and sets
   `cluster.topology.leader_hostname`, `leader_address`, and `mqtt.broker_address` to
   itself. It also restores the `127.0.0.1` `leader_address` and `broker_address`
   overrides in `unit_config.ini` that leader images start with (joining removes them).
   The release seeds the saved file from `config.example.ini` only on existing units
   with `pioreactor-leader.target` enabled; new images don't seed it, because the first
   join from standalone writes it. Already-joined units without a saved copy get stock
   standalone settings. Units without the file (worker-only images) delete
   `config.ini` and return to waiting for a leader. On boot, the broker and database
   writer run on the leader and on joined workers with `local_bridge` enabled.
   Scheduled cluster backups and the leader mDNS alias follow the leader role.
   The unified image remains V1.

   - What the leader shows for a unit that left while it couldn't reach it. Today, a
     unit removed while unreachable keeps its config until someone runs
     `pio cluster leave` on it.
5. ~~Leader replacement?~~ Decided: restore the latest backup onto another unit, which
   becomes the leader, and workers find it again. Implies much more frequent backups
   (today: monthly on the generic Linux leader) and a way for workers to re-point to
   the new leader.
6. Mixed clusters: units without screens (and older hardware) must keep working with
   whatever we pick. Is that a hard constraint?
7. ~~Active/inactive: who controls it?~~ Decided: the unit owns it, like the model, and
   either side can change it (T13, "Sketch: the unit owns `is_active`").

### E. Config, calibrations, plugins and updates

1. ~~Config: may a screen edit its own unit's config?~~ Decided: yes. A worker's screen
   edits its `unit_config.ini`; the leader's screen also edits the shared `config.ini`.
   `unit_config.ini` lives on the unit; `pios sync-configs` only pushes the shared
   `config.ini` and pulls a snapshot of `unit_config.ini` into the leader's
   `config_files_histories`. So a screen edit isn't overwritten; the leader's history
   just lags until the next sync. Optional: refresh that snapshot after a screen save.
2. Calibrations: already unit-local. Should the leader keep copies (for recovery and
   the global UI)?
3. ~~Plugins and updates: per unit or cluster-wide?~~ Decided: as today, the user
   chooses cluster-wide or per unit.
4. ~~Can a unit update itself from its screen?~~ Decided: yes. Mixed versions in one
   cluster are supported; the screen (and the global UI) warn when a unit's version
   differs from the leader's.

### F. Two control surfaces on one unit

1. The global UI and the unit's screen both control the same unit. Last writer wins,
   or a "in use at the bench" lock or notice?
2. Which actions are screen-only, leader-only, or both? (`KIOSK.md` "Decisions so far"
   has the start of this policy.)
3. Does a unit's screen show anything about other units (alerts, a cluster summary)?

### G. v2 hardware choices that settle software questions

1. ~~A battery-backed RTC~~ Not on v2 (decided). See A3.
2. Storage size and type (SD vs eMMC/NVMe) per unit: sets how much local data and
   broker queue a unit can keep (A2, C4).
3. ~~Which Pi?~~ Decided: Pi 4 and Pi 5 only. Every unit must run the full leader
   stack plus WPE when standalone; the POC already ran on a 1 GB Pi 4 leader. As a
   worker, a unit can turn off leader-only services (global UI) and keep its broker,
   database writer (for its own data, see [database contents by role](#which-data-each-unit-records)) and
   screen.

### H. Trust and access

1. The lab is trusted today (no auth, no screen lock). Does more autonomy, or joining
   by pairing, change that?

## Consequences of the decisions so far

- **Every v2 unit can be a leader.** Standalone-first means each unit ships with the
  broker, database and web UI running. The hardware must carry that plus the screen.
- **A joined worker can keep its own broker.** With the bridge enabled, local jobs
  use the same MQTT endpoint through a leader outage. The configured upstream address
  still identifies the cluster broker. The worker refreshes its assignment over HTTP.
  Leader-run profiles still depend on connectivity.
- **Leaving and joining are separate decisions.** Leaving keeps the assignment.
  Whether an assigned standalone unit can join without unassigning remains open (D2).
- **The leader's screen gets cluster abilities:** create experiments, add units to the
  cluster, assign and unassign units, run profiles, and a compact status tile per unit.
  Controlling another unit's jobs stays on that unit's screen or the global UI. This
  replaces the `KIOSK.md` note that the leader's screen doesn't open other units'
  views.
- **One global UI per cluster.** A worker's web address redirects to the leader's UI,
  focused on that unit. A worker still serves `/k/` (its screen) and `/unit_api`.

## Software changes

Sizes are rough: **XS** under a day, **S** a few days, **M** one to two weeks, **L**
several weeks. "Today" means it can ship in a normal release on current hardware,
before v2, and is useful on its own ("make the change easy, then make the easy change").
CustoPiZer (outside this repo) owns image builds, so image-level items also need work
there.

### What the code already gives us

- **Role is already decided by config, not by the image.** `whoami.am_I_leader()`
  compares the hostname with `cluster.topology.leader_hostname`, and `web/app.py`
  registers `/api` and `/mcp` only on the leader. The images differ in which services
  they install, and in packages only by the `hardware` extra (T12).
- **Per-channel OD readings are live-only MQTT messages.** The local writer records
  each reading as it arrives. Profile expressions such as `::od_reading:od1.od` read
  the worker's current setting over HTTP. A `when` can wait for the job to publish
  its first reading. [Profile expression semantics](core/pioreactor/experiment_profiles/profiles_spec.txt)
- **Units already advertise themselves** over mDNS (`_pio-worker._tcp`), and the leader
  lists unadded ones (`GET /api/workers/discover`). It asks each one's `/unit_api/health`
  and skips units with a different `leader_hostname`, and leaders that have workers
  (`has_workers`). Units that don't answer, or run older software, are still listed.
- **The leader already publishes a retained assignment message per unit**
  (`pioreactor/<unit>/$experiment/assignment`, `publish_worker_experiment_assignment`
  in `web/api.py`).
- **A unit can already edit its own `unit_config.ini`** (`PUT /unit_api/config/specific`),
  **update itself** (`POST /unit_api/system/update`), report versions
  (`/unit_api/versions/app`) and be zipped and restored
  (`/unit_api/zipped_dot_pioreactor`, `/unit_api/import_zipped_dot_pioreactor`).

### Today: the easy changes

Ordered by value now, not by v2 dependency.

| # | Change | Size | Files | Helps today | Sets up for v2 |
| --- | --- | --- | --- | --- | --- |
| T0 | **The unit owns its model.** See "Sketch: the unit owns its model" below. | M | `whoami.py`, `web/unit_api.py`, `web/api.py`, `cluster_management/__init__.py`, `background_jobs/monitor.py`, `actions/leader/experiment_profile.py`, `structs.py` | Safety limits (max temperature, max fill) and hardware layout stop depending on the leader answering | A standalone unit knows its model; adding it needs no model picker |
| T1 | **Persist the worker's experiment and assignments (reopened).** See [local experiment history](#export-after-leaving-a-cluster). | M | `whoami.py`, cluster membership, leader and unit APIs | Local control after disconnection or reboot | Standalone continuity and export |
| T2 | **MQTT client queue (done).** Each job's Paho client can queue 10,000 outgoing QoS 1 and 2 messages in memory. This queue lasts for the life of the process. | XS | `pubsub.py` | Covers a temporary disconnect from the job's broker | V2 adds a persistent queue on the worker's broker |
| T3 | **Frequent backups and a restore-leader flow.** Back up after each experiment ends and nightly instead of relying on a 30-day warning, to the configured workers. Add "restore this backup and become leader" (and a CLI). | M | `actions/leader/backup_database.py`, `background_jobs/monitor.py`, timers in `packaging/`, CustoPiZer | Recovery from a dead leader card today | D5 decision |
| T4 | **A cluster id.** The leader generates a UUID once, stores it in the shared config (pushed to workers), and advertises it. | S | `config.py`, `cluster_management/`, an update script | Telling clusters apart in `pio workers discover`; diagnostics | Workers re-find a restored leader under a new address; several clusters on one network |
| T5 | **Richer mDNS adverts.** TXT records on `_pio-worker._tcp` (model, version, cluster id or "none", assigned or idle), and a `_pio-leader._tcp` advert from leaders. | S | `utils/networking.py`, avahi service files (CustoPiZer), `GET /api/workers/discover` | The "Add Pioreactor" dialog can show model and version, and hide units already in another cluster | The leader's "units nearby" list; workers finding their leader |
| T6 | **A worker's web root redirects to the leader's UI** (`/pioreactors/<self>`). Today a worker serves the same SPA, which can't reach `/api` on it. | S | `web/app.py` (or lighttpd), `packaging/runtime-files/lighttpd/` | Users who open a worker's address land somewhere useful | Decided behaviour |
| T7 | **Version-mismatch warning** in the global UI's inventory (and the kiosk's System page): this unit's version differs from the leader's. | XS-S | `frontend/src/` inventory page, `src/kiosk/` | Mixed clusters are common after partial updates | Decided behaviour |
| T8 | **Clock-sync check.** A unit that boots while the leader is down starts from `fake-hwclock`'s last saved time. Check chrony's sync status before starting jobs (warn, or mark the job) and show it on the screen. | S | `background_jobs/monitor.py`, `unit_api.py` (`/system/utc_clock`) | Wrong timestamps after a power blip during a leader outage | Required: no RTC on v2 |
| T9 | **HTTP join and leave, instead of SSH with a password.** `/unit_api/cluster/join` (leader address, cluster id, shared config, the leader's SSH key, chrony server) replaces most of `add_new_pioreactor_worker_from_leader.sh`; HTTP join would reuse staged validation and config installation (D2). `/unit_api/cluster/leave` already restores standalone config on leader-capable images (D4). | M | `packaging/runtime-files/bash/add_new_pioreactor_worker_from_leader.sh`, `cluster_management/__init__.py`, `web/unit_api.py`, `web/tasks.py` | No default password needed; fewer failure modes when adding | Add-from-leader and leave-from-either-side |
| T10 | **Role-gated services.** The leader runs its broker and cluster writer. A joined worker runs its own broker and writer when the bridge is enabled. Scheduled cluster backup, the leader mDNS alias and the main API follow the leader role. | S-M | `packaging/runtime-files/`, CustoPiZer | Local recording on current worker images | Service selection for the single image (V1) |
| T11 | **Origin check on `/unit_api`**, like the one on the leader's `/api` (open item in `KIOSK.md`). | S | `web/cors.py`, `web/app.py` | Closes cross-site writes to units | Every unit serves a screen and a UI |
| T12 | **Dependencies split by hardware, not role** (done). Leader dependencies (`mcp-utils-msgspec`) are in the core requirements; the only real extra is `hardware`. `worker`, `leader_worker` and `leader` stay as aliases, so CustoPiZer and older releases keep working. `pio update app` picks the extra by hardware, not role. | XS | `core/setup.py`, `requirements/`, `cli/pio.py`, `.github/workflows/build.yaml` | A worker that becomes a leader already has `/mcp`'s dependencies | Role switches need no `pip install`; V1 installs one package set |
| T13 | **The unit owns `is_active`.** Like the model (T0): the unit stores its own active flag, and the leader's `workers.is_active` becomes a mirror it keeps using to pick which units get jobs. The leader's change goes through to the unit; the unit's screen or CLI sets it locally and reports it. See "Sketch: the unit owns `is_active`". | S-M | `whoami.py`, `web/unit_api.py`, `web/api.py`, `cluster_management/__init__.py`, `unit_model.py` (or a sibling module) | A unit can be taken out of service at the bench; its job-start check stops depending on the leader | The worker's screen (V5) can take its unit out of service |

**Tickets** (tag `kiosk-groundwork`): T0 `pio-20wc`, T1 `pio-3q8x`, T2 `pio-3esz`,
T4 `pio-a2mt`, T6 `pio-iigk`, T7 `pio-c4lk`, T8 `pio-idiz`, T11 `pio-lfoz`.

**Deferred** as larger risk:
- T3 (frequent backups, restore-leader): backups copy the whole database to workers
  (I/O and SD wear on a Pi, possibly during experiments), and restore is a new,
  high-stakes flow.
- T5 (mDNS TXT records, leader advert): avahi service files live in CustoPiZer, so it
  needs image changes and update scripts on every unit.
- T9 (HTTP join/leave): replaces a working onboarding flow, and an unauthenticated join
  endpoint needs a security design. Related: `pio-w6qy`. Groundwork is done: joining
  and leaving are unit-local functions in `cluster_membership`. Join runs today as
  `pio cluster join` over SSH; leave already has its endpoint,
  `POST /unit_api/cluster/leave`. T9 adds `POST /unit_api/cluster/join` next to it.

The main UI already has T7's warning (`Inventory.jsx`), so T7 covers the kiosk only.

### V2 worker MQTT bridge

`26.14.0rc0` was deployed on the Pioreactor1 cluster on 2026-12-02 with
`[mqtt] local_bridge=true` in the shared `config.ini`. Set `local_bridge=false` in
a worker's `unit_config.ini` to opt that unit out. Reboot the affected worker after
changing the setting. Its `[storage] database` must already exist or the bridge
fails to start. The next release turns the bridge on for existing clusters. Its
`enable_local_bridge.sh` starts each worker's broker, and sets
`local_bridge=false` in the `unit_config.ini` of a worker whose broker doesn't
start or rejects the configured MQTT login. The leader, including a leader that also runs jobs, uses its
existing broker and cluster writer.

- **Worker to leader.** Jobs connect to `127.0.0.1:1883`. Mosquitto forwards matching
  settings, telemetry, events and logs to the configured upstream broker with a
  bridge subscription at QoS 2. The worker keeps a persistent local bridge session
  (`local_cleansession false`) and can queue
  10,000 messages beyond those in flight. Its broker uses the image's persistence
  directory, `/var/lib/mosquitto/`.
- **Leader to worker.** The bridge receives targeted and broadcast setting changes,
  monitor commands, and the worker's retained experiment assignment at QoS 1. It
  opens a fresh upstream session on reconnect (`cleansession true`). The leader
  queues no non-retained setpoint changes for an offline worker.
- **Topic coverage.** The bridge forwards selected topic patterns. A plugin can
  record data locally through the database writer while using a topic that the
  bridge does not forward. Overlapping monitor command filters and exceptions for
  OD blanks and profile names are tracked in `pio-mfp0`. [Bridge rules](core/pioreactor/local_bridge.py)

In the Pioreactor2 outage trial, the leader changed the OD job's IR LED setpoint
from 70% to 73%. With the bridge down, the worker recorded ten physical OD readings
and the leader recorded zero. After reconnect, each reading appeared once on
Pioreactor1 with the same timestamp, channel, angle and OD. A second reconnect added
zero rows and the setpoint stayed at 73%. The later RC deployment check found active
brokers and writers on Pioreactor1 and Pioreactor3–10. All eight worker bridges were
connected on the leader's `$SYS/broker/connection/+/state` topics.

### v2

| # | Change | Size | Depends on |
| --- | --- | --- | --- |
| V1 | **One image, standalone first.** Every unit boots as leader+worker of a one-unit cluster. Joining switches it to worker (leader-only services off, broker becomes a bridge); leaving switches it back. | L (mostly CustoPiZer) | T9, T10, V2 |
| V3 | **Unboxing on the screen:** naming the unit (see "Still open"), Wi-Fi, then "standalone and ready". Screen side built with a mocked backend (`frontend/KIOSK.md`, "Onboarding"). | M | V1 |
| V4 | **The leader's screen, cluster section:** units nearby (add), units in the cluster (remove, status tile), assign units to experiments, profiles. | M-L (frontend) | T5, T9 |
| V5 | **The worker's screen:** leave cluster, update this unit, edit `unit_config.ini`, version warning, leader-unreachable banner with full local control. | M (frontend) | T1, T7, T9, V2 |
| V6 | **History of a standalone that joins.** Preserve access to pre-join readings and make them USB-exportable (D2a). A bridged unit continues writing new readings to its database. | S | V1 |
| V7 | **Restore leader onto another unit;** workers re-find it by cluster id and re-point. | M | T3, T4, T5 |

**Kiosk status (2026-10-14):** the screen already follows these roles on today's
images. V4 is built; V5 has the leader-unreachable
banner, leave cluster, the version warning and update; `unit_config.ini` editing is not
built. See `frontend/KIOSK.md`, "Roles".

### Pioreactor4 bench test (2026-12-11)

On the in-house cluster, Pioreactor4 completed the round trip from joined worker to
standalone and back through the production APIs. The kiosk touchscreen was untested.

- **Leave and run standalone.** After unassignment and removal from Pioreactor1,
  Pioreactor4 rebooted and listed itself as the only worker. Its first attempt to
  create an experiment returned HTTP 500 because its local `experiments` table
  lacked `started_at`. We backed up the six reachable leader-worker databases
  (Pioreactor4–9) and applied the existing 26.12 migration. On the final run,
  Pioreactor4 created `cluster-hostname-roundtrip-20261211` (HTTP 201), assigned
  itself (HTTP 200), and published the retained assignment on its local broker.
- **Rejoin and restore the cluster assignment.** An earlier join failed when
  Pioreactor4 tried to report to Pioreactor1's old IP. After setting both shared
  addresses (`cluster.topology.leader_address` and `mqtt.broker_address`) to
  `pioreactor1.local`, all six online workers passed bidirectional HTTP checks
  and each sent a fresh MQTT message through its bridge to the leader.
  With Pioreactor4 unassigned, the normal `POST /api/workers/setup` succeeded
  on the first attempt using the shared config. After reboot, the leader API and
  the worker's local broker both showed its restored cluster assignment. Its
  standalone experiment record was still present in its local database.
- **Assignment alone during join.** In the earlier failed join, Pioreactor4 had
  a local assignment and no experimental activities running. Join cleared the
  assignment before reporting to the leader failed. The intended treatment of
  that assignment remains open (D2).

### Suggested order

**Discover and add Pioreactor4 from the leader's kiosk.**
`GET /api/workers/discover` skips units in the leader's inventory or in another
cluster. This still needs a check on hardware. Start with an unassigned standalone
Pioreactor4. It should appear in **Add Pioreactors**, join without typing a hostname
or IP, and move from the discovery list to a worker tile.
Verify that a unit already joined to a different leader is excluded. This closes
the V4 discovery gap without settling the assignment-only policy.

1. T3 covers recovery from a failed leader. V2 already covers temporary uplink
   outages within the bridge queue. T1 adds offline job starts using the saved assignment.
2. Continue the cluster identity, discovery and UI work (T4–T7).
3. Carry the deployed broker and writer behavior into the unified image as join
   and leave mature (T9, T10, V1).
4. V3–V7 with the v2 image.

## Sketch: the unit owns its model

**Why.** The model (for example `pioreactor_40ml` 1.5) is a fact about the hardware on
the bench, but today it lives only in the leader's `workers` table. Every model lookup
on a unit is a local one (`get_pioreactor_model()` with no argument, or the unit's own
name), and they sit on hot and safety paths: max temperature in `monitor.py` and the
temperature automations, max fill in `dosing_automation.py`, `actions/pump.py` and
`/unit_api` manual dosing, capacity in `bioreactor.py`, and the hardware layout in
`hardware.py`. Each goes env (`MODEL_NAME`/`MODEL_VERSION`), then a 30 s in-process
cache, then `GET /api/workers/<unit>` on the leader. A unit that can't reach the leader
can't resolve its own safety limits.

**Today's flow.**
- Set: `pio workers add -m -v`, `pio workers update-model`, the Inventory page and
  `MissingWorkerModelModal` all write the leader's `workers` row
  (`PUT /api/workers`, `PUT /api/workers/<unit>/model`). The leader then posts
  `/unit_api/hardware/check` to the unit, fire-and-forget.
- Read on the unit: `whoami._get_pioreactor_model_name_and_version`.
- Read by the leader and UI: the `workers` table (inventory, assignments, job env in
  `web/api.py` and `experiment_profile.py`, `GET /api/workers/<unit>/model`).
- Validated against the **leader's** model registry, though contrib model YAMLs live in
  each unit's `$DOT_PIOREACTOR/models/`.

**New flow.** The unit stores its model; the leader's columns become a mirror.

1. **Storage on the unit:** `local_persistent_storage("pioreactor_model")`, keys
   `model_name` and `model_version`. Same home as active calibrations: unit-owned state,
   survives reboots and leaving a cluster, included in `zipped_dot_pioreactor`.
   (Alternative: `[pioreactor] model_name/model_version` in `unit_config.ini`. Visible
   and editable in the config page, but it skips validation and the hardware check, and
   the same keys in the shared `config.ini` would be ambiguous.)
2. **Unit API** (`web/unit_api.py`):
   - `GET /unit_api/model`: name, version and the registry details; `404` when unset.
   - `PUT /unit_api/model {model_name, model_version}`: validates against **this
     unit's** registry, stores, runs the existing hardware check task, logs, and
     reports to the leader (step 4), best-effort.
3. **Lookups on the unit** (`whoami.py`): local store, then env, then the leader. Env
   drops below the local store so a stale mirror can't override the truth. The 30 s
   leader cache stays only for the fallback. If the store is empty and the leader
   answers, write the answer to the store (adopt it once): that's the migration, with
   no update script.
4. **The leader's mirror** (`web/api.py`):
   - `PUT /api/workers/<unit>/model` (UI and `pio workers update-model`) forwards to
     the unit's `PUT /unit_api/model` and updates the mirror only on success. It waits for
     the unit's answer (5 s timeout), so the UI can show the unit's error; the web server is
     multithreaded (flup), so other requests aren't blocked meanwhile. An unreachable unit is
     an error, not a silent mirror-only change.
   - A mirror-only route for units to report themselves, for example
     `PUT /api/workers/<unit>/reported_model` (no forward, so no loop).
5. **Adding a unit** (`cluster_management.add_worker`): the leader registers the unit
   (with the model, if `-m -v` was given) before configuring it. Then `pio cluster join`
   on the unit saves the given model, or keeps the one it has, and reports it to
   `PUT /api/workers/<unit>/reported_model`. A failed report fails the add, so the
   mirror is right when the add succeeds. For v2 units that already know their model,
   the "Add Pioreactor" dialog needs no model picker.
6. **Job env:** the leader can keep passing `MODEL_NAME`/`MODEL_VERSION` (old workers
   need it), but new units ignore it when their store is set. `/unit_api` manual
   dosing's safety check reads `whoami` instead of the env.
7. **A unit-local CLI:** `pio model get` / `pio model set NAME VERSION` (goes through the
   same code as `PUT /unit_api/model`), for units without a screen and for the screen
   itself.

**v1.x units (no screen).** The UI doesn't change; the leader's UI and CLI are how
these units learn their model, they just hand it to the unit now:

| Situation | What happens |
| --- | --- |
| Existing cluster updates | Each unit's store is empty. At its next `monitor` start (or first model lookup) it reads the leader's row and adopts it. Nothing for the user to do. |
| Add a new worker | The "Add new Pioreactor" dialog keeps its model picker (`POST /api/workers/setup` → `pio workers add -m -v`). `pio cluster join` sets it on the unit and reports it to the mirror. |
| Added without a model (CLI without `-m`) | A unit that already has a model reports it during the join. Otherwise, as today, `MissingWorkerModelModal` asks; its `PUT /api/workers/<unit>/model` now goes through to the unit. |
| Change the model later (e.g. a 20 ml unit rebuilt as 40 ml) | Inventory page, as today, through to the unit. If the unit is offline, the UI says so instead of only changing the leader's row. |
| Unit reflashed (store lost) | It adopts the leader's row again at boot: the mirror doubles as a backup. |
| Unit moved to another cluster | It keeps its store. The new leader's add dialog can prefill the picker from `GET /unit_api/model` (or the T5 mDNS record), and an explicit choice overrides it. |
| Someone at the unit over SSH | `pio model set NAME VERSION`, which reports to the leader. |

The only visible change on v1.x: changing a model needs the unit online.

**Mixed versions** (supported, see E4):
- New unit, old leader: the unit adopts the leader's answer once, then uses its store.
  A later change made in the old leader's UI doesn't reach it. Rare (the leader is
  usually updated first); warn in the release notes.
- Old unit, new leader: the forward to `PUT /unit_api/model` gets a `404`. Fall back to
  updating the mirror, as today.

**Tests:** `core/tests/test_whoami.py` (lookup order, adoption), unit API tests for
`GET`/`PUT /unit_api/model` (validation against the unit's registry), API tests for the
forward and the mirror-only route, and `cluster_management` add-worker paths.

**Later (v2):** the factory sets the model at provisioning (a bootfs file, alongside the
existing `models/` import, or the HAT's EEPROM), so a unit knows its model from first
boot.

## Sketch: the unit owns `is_active`

Status: decided (2026-10-15), the 80% version. Assumes the leader and its workers run the
same version (required today, see "Adding a worker").

**Why.** Active/inactive means "is this unit in service?". Only the leader could set it
(Inventory page, `pio workers update-active` → `PUT /api/workers/<unit>/is_active`), which
wrote the `workers` row and, on deactivate, posted `/unit_api/jobs/stop/all` to the unit.
Someone at the bench (a leaking vial, maintenance) couldn't take a unit out of service from
its screen. And, as the model did, a unit learned its own state by asking: `whoami.is_active`
read `ACTIVE` from the job env, else `GET /api/workers/<unit>`, so a job started on the unit
couldn't check it while the leader was down.

**Who reads it.**
- The unit, to refuse work: job starts (`background_jobs/base.py`, `utils/__init__.py`),
  `actions/led_intensity.py`, the camera task in `web/tasks.py`, and `pio status`.
- The leader, to pick targets: `$broadcast` and experiment-wide job starts skip inactive
  units (`run_job_on_unit_in_experiment` in `web/api.py`), as do `get_active_workers_*`
  (`pios`), MCP and the UI. Profiles (`experiment_profiles/parser.py`) run on the leader and
  ask about any unit.

A stale mirror fails safe: if it says active, the leader sends the job and the unit refuses
it; if it says inactive, the leader skips a unit that's in service.

**Shape, following T0.**
1. **Storage on the unit** (`unit_active.py`): a bool in
   `local_persistent_storage("unit_active")`. A unit boots for the first time active.
   Deactivating saves first, then stops the unit's activities (what the leader's
   `jobs/stop/all` did), so nothing starts in between.
2. **Lookups** (`whoami.is_active(unit)`): this unit reads its store; another unit's value
   comes from the leader's mirror. The `ACTIVE` env var is gone: the leader only ever passed
   `1` (it had already filtered on the mirror).
3. **Unit API:** `GET`/`PUT /unit_api/active`. A `PUT` reports the new value to the leader in
   a Huey task, not inline, so the caller doesn't wait on the leader: up to the timeout when
   the leader is down, and inside the leader's own timeout when it forwarded the change
   (step 4). The worker's screen calls this route.
4. **The leader's mirror:** `PUT /api/workers/<unit>/is_active` forwards to the unit and
   updates the mirror on success. `PUT /api/workers/<unit>/reported_active` is mirror-only
   (no forward, so no loop).
5. **An unreachable unit:** activating it is refused, like the model. Deactivating it changes
   only the mirror, with a warning, so broadcasts skip a dead unit until someone sets it active
   again. The unit only reports when its own value changes (its screen, CLI or
   `PUT /unit_api/active`) and when it joins, so a missed report leaves the mirror stale until
   the next change. A stale mirror fails safe (see "Who reads it"). Accepted for now.
6. **Joining, leaving and updating:** `pio cluster join` reports the unit's value with its
   model; leaving keeps it. The update runs `pio active adopt` once, which copies the
   leader's value onto each unit (until then, the leader's value was the truth), so units that
   are inactive stay inactive.
7. **CLI on the unit:** `pio active get`, `pio active set 0|1` (the same code as
   `PUT /unit_api/active`), and the hidden `pio active adopt`. `pio workers update-active` on
   the leader goes through the forward.

**Open.**
- Should deactivating from a unit's screen ask for confirmation, since it stops jobs
  mid-experiment?

T1 covers experiment state. The model and active flag remain unit-owned.

## Which data each unit records

| Role | What gets written to SQLite |
| --- | --- |
| Leader, including a leader+worker | The cluster writer records supported messages arriving on its broker from any unit, including its own jobs. The leader API owns experiments, assignments, inventory and configuration history. |
| Worker with `local_bridge=true` | Its writer records its own readings and logs. T1 adds the worker's experiment state at assignment time. |
| Worker with `local_bridge=false` | Jobs publish directly to the upstream broker. The leader writes their telemetry. |

A worker and the leader each writing a row for the same reading is intentional. The
leader can also have rows that originated there, such as profile runs, and a worker
can have readings the leader missed. Reconnect replays queued MQTT messages. If the
leader's broker received a reading while its database writer was down, restoring
that row from the worker's SQLite history requires a separate recovery step.

### Export after leaving a cluster

**Target (T1).** At assignment time the worker needs a durable copy of enough
state to operate and export if it never reaches the leader again. Use the same
schema on each unit, with only the relevant subset of rows.

| Local table | What the unit keeps |
| --- | --- |
| `experiments` | Name, creation time, start time for elapsed hours and description for each experiment the unit participated in |
| `experiment_worker_assignments` | This unit's current assignment, or no row when explicitly unassigned |
| `experiment_worker_assignments_history` | Its own assignment intervals and model and software versions at assignment |

An explicit unassignment clears the current row and closes the interval.
Disconnection and explicit leave both preserve the current row. An idle unit
must never resurrect its last experiment. On returning to standalone, the
normal experiment list and export workflow use this database without contacting
the former leader. This only covers readings recorded locally.

**How T1 works.** A leader assignment or unassignment queues a Huey request
to `POST /unit_api/cluster/sync_experiments`. The worker fetches
`GET /api/workers/<unit>/experiment_history` from its configured leader.
A delayed notification fetches the latest state. The worker also
checks every five minutes to recover missed changes. It needs local bridging,
a saved standalone config and the assignment history schema on both units.
The MQTT assignment message is unchanged. Neither `monitor` nor the telemetry
writer manages assignments.

The worker serializes refreshes with leave and saves the three tables in one
transaction. An empty history for a registered unit means idle. A missing
inventory entry, failed request or stale leader leaves the local copy intact.
Only this membership's assignment intervals are imported. Experiment metadata
is captured on first receipt. Later edits on the leader do not propagate.

The leader returns its assignment response without waiting for the worker.
Replication is asynchronous. If the worker loses contact before committing
the change it continues with the last confirmed assignment. Policy for
assigning unreachable workers and conflicting running jobs remains deferred.

**Explicit deletion.** History sync and deletion use the same participation
rule. A worker qualifies if it is assigned now or was assigned to this run
during its current cluster membership. Unassignment preserves participation.
Leaving and rejoining starts a new membership. If a worker continues an
experiment standalone and later rejoins without being reassigned to that run,
deleting the leader's copy leaves the worker's copy intact.

The leader identifies participants before deleting its copy. After the
deletion commits, it queues `DELETE /unit_api/cluster/experiments/<experiment>`
for each participating worker with its hostname and the original `created_at`.
It does not wait for workers. A worker checks its current leader under the
same lock used for refresh and leave before stopping any jobs. Workers with
local replicas also require a matching name and `created_at` before stopping
jobs. Workers without replication only stop jobs for the named experiment.
Job stops are best effort.

The leader and worker use the same local deletion routine. Both the name and
`created_at` must match. One database transaction removes the experiment,
readings, current assignments and assignment history. After commit, the unit
clears bioreactor values, OD blanks, OD normalization, the IR reference,
camera stills and retained MQTT state for that experiment. The leader also
clears the retained assignment for each unit still assigned to the deleted
run. These cleanup steps are best effort and independent of the transaction.
A missing or mismatched local experiment leaves the unit's files and caches
intact. Successful cleanup lets a reused name start with fresh local state.

Delivery is best effort. A worker that misses deletion keeps its local data
and its old creation time if the name is reused. Periodic refresh never infers deletion from an
absent experiment. [Offline deletion reconciliation](https://github.com/Pioreactor/pioreactor-tickets/blob/main/pio-r5nm.md)
is deferred.

**Name collisions ([pio-2fpi](https://github.com/Pioreactor/pioreactor-tickets/blob/main/pio-2fpi.md)).**
If a local experiment has the same name but a different `created_at`, the worker
preserves local metadata and still applies the assignment. It logs a
warning on assignment notifications and a debug message on periodic refresh.
Creation time is only a heuristic.
Readings still use the name, so an export can mix runs and use the wrong time
zero. Deleting a matching experiment also removes any readings already mixed
under that name. Use distinct names across clusters until the
[stable experiment ID refactor](https://github.com/Pioreactor/pioreactor-tickets/blob/main/pio-2up1.md)
separates identity from display names.

**Bench check (2026-12-19).** Pioreactor1 and Pioreactor4 ran temporary web
and Huey processes with isolated databases and MQTT brokers. With the test
link down, Pioreactor4 started a probe job, accepted a setting change, recorded
a synthetic temperature and retained its assignment through a physical reboot.
After a leave using the test config, the standalone API showed the assignment
and the exported ZIP contained the reading, elapsed time and worker version.
After rejoin, scheduled reconciliation recovered a missed reassignment.
The test isolated cluster traffic, left live membership intact and stubbed
system changes during leave and join. It did not exercise offline clock accuracy
or automatic job restart.

**Open work**

- **Gaps and duplicates.** How should the leader detect an incomplete recording,
  including after queue overflow, and reconcile it against the worker's rows? The
  ten-reading trial covers live-only per-channel OD. In an isolated reconnect test
  with retained readings, the leader wrote 71 rows for 66 distinct readings. Other
  retained settings that feed database tables carry the same risk.
- **Export and recovery.** USB export currently reads the leader database. Exporting
  a worker's own data during an outage and making a standalone unit's pre-join
  history available (V6) still need a worker-side export path. Cluster recovery
  still depends on a leader backup for experiment and operational metadata.
- **Storage budget.** How much history should a worker retain alongside its broker
  queue on a 32 GB SD card (C4, G2)?

## Still open

- How should a joined leader-worker keep its standalone database current across
  releases? The bench repair used an existing migration once. A general migration
  strategy is deferred.
- **Naming at unboxing.** Today the hostname is set when flashing the card. Units that
  arrive pre-flashed and standalone all need unique names before they meet. Generate
  one from the serial number (for example `pio-3f2a`) and allow renaming on the screen?
  Renaming a unit later breaks its history's `pioreactor_unit` key.
- What the leader shows for a unit that left while the leader couldn't reach it.
- A standalone unit's history on joining (lean in D2a / V6).

## Decisions

| Date | Question | Decision | Why |
| --- | --- | --- | --- |
| 2026-10-10 | B5: typical experiment size | Several Pioreactors | User's call. Implies the leader owns experiments, and makes L3 low value. |
| 2026-10-10 | Scope | Software rules can change for v2 | The screen ships with a v2 Pioreactor. |
| 2026-10-11 | G1: RTC | No battery-backed clock on v2 | User's call. Time stays network-sourced (A3). |
| 2026-10-11 | Moving units | Experiments are print jobs: a unit stays in its cluster during an experiment; moving it out is unsupported. Between experiments it's fine. Reassigning within the cluster is still allowed. | Aim for the 80% solution: the leader stays the authority during experiments. |
| 2026-10-11 | S4 | Out of scope | Follows from "experiments are print jobs". |
| 2026-10-11 | D1: unboxing | Standalone until joined: every unit boots as a one-unit cluster; joining another makes it a worker | User's call. |
| 2026-10-11 | "In an experiment" | While assigned | Matches today's assignment model and the experiment chip. |
| 2026-10-11 | A1: leader lost by accident mid-experiment | Full local control: banner, jobs keep running, data buffered, start/stop/adjust still work | User's call. |
| 2026-10-11 | B2: where experiments are set up | The leader's screen or the global UI; a laptop is optional | User's call. |
| 2026-10-11 | D2: joining | Added from the leader; nothing on the joining unit's screen | User's call. |
| 2026-10-11 | F3: leader screen scope | Assign + overview (no control of other units' jobs) | User's call. |
| 2026-10-11 | Worker web address | Redirects to the leader's global UI, focused on that unit | One global UI per cluster. |
| 2026-10-11 | D4: leaving | From either side: the leader, or the worker's own screen | E.g. taking a unit to another lab. |
| 2026-10-11 | D5: leader loss | Restore the latest backup onto another unit, which becomes the leader | The 80% answer. |
| 2026-10-11 | End of experiment on a unit's screen | Back to idle, no summary | History lives on the leader. |
| 2026-10-11 | F1: two control surfaces | No lock or notice; values update live over MQTT | Trusted lab, cheapest. |
| 2026-10-11 | G3: Pi | Pi 4 and Pi 5 only | v2 hardware. |
| 2026-10-11 | E1: config from the screen | A worker's screen edits its `unit_config.ini`; the leader's screen also edits the shared config | User's call. |
| 2026-10-11 | D4: what a leaving unit keeps | Calibrations and `unit_config.ini` | They belong to the unit. |
| 2026-10-11 | E3: plugins and updates | As today: cluster-wide or per unit, user's choice | No change. |
| 2026-10-11 | E4: updating from a unit's screen | Yes | User's call. |
| 2026-10-11 | E4: mixed versions | Supported, with a warning when a unit's version differs from the leader's | The cheap 80% answer. |
| 2026-10-11 | Model ownership | The unit stores its model; the leader's `workers` columns are a mirror | A hardware fact, on safety paths. Implement today (T0). |
| 2026-10-11 | Overall shape | Accepted ("The picture so far") | User confirmed. |
| 2026-10-12 | Model definitions (pio-kwh7) | The unit's registry decides which models are valid. The leader's `GET /api/workers/<unit>/model` reads the definition from `GET /unit_api/model` and uses the worker's answer as is, even if it differs from the leader's mirror. It falls back to its own registry when the worker is offline or older, and returns `409` when neither has it. No cache: only the detail page reads it, once per visit. | Contrib model YAMLs live per unit, and the same name and version can differ between units; requiring a copy on the leader would undo T0. The UI shows the limits the unit actually enforces. |
| 2026-10-13 | Adding a worker | The worker must run the leader's version. SSH is used only to set up keys; the leader registers the worker before configuring it, and the worker configures itself (`pio cluster join`). Its chrony source is a drop-in file it owns. | Simpler and more reliable than the older script: one way for the model to reach the leader, steps safe to retry, and the join is one function that T9 (HTTP join) can call. Every change today requires the same version on both sides. |
| 2026-10-13 | T1: local membership cache | Reverted as premature. `whoami` gets the experiment and `is_active` from the job env the leader passes, then from the leader, as before. | Not needed yet. `is_active` may move to the unit instead (T13). |
| 2026-10-13 | D4: leaving, built | Leaving is `cluster_membership.leave_cluster`, the inverse of joining, then a reboot. The leader's removal stops activities; leaving from the unit (`pio cluster leave`, later its screen) refuses while they run. Units never leave on their own. | One function for every way in, so standalone images change only what the shared config becomes, and the worker's screen needs no new backend. The reboot keeps services from holding the old leader. |
| 2026-10-15 | T13: `is_active` ownership | The unit stores it; the leader's `workers.is_active` is a mirror. The leader's change goes through to the unit; activating an unreachable unit is refused, deactivating one changes only the mirror. The unit reports only its own changes, and when it joins. | The 80% answer, like the model: a unit's job-start check stops depending on the leader, and its screen can take it out of service. Same version on both sides, so no fallbacks. |
| 2026-11-18 | D2/D4: standalone shared config | Save `config.ini.standalone` on join and restore it on leave. A unit with that file restores it on leave; others wait for a leader. The update seeds it from the stock template on leader-capable units that lack a saved copy. | Preserve the unit's standalone settings across repeated cluster moves. |
| 2026-12-02 | A2 / C1 / V2 | Deployed worker-local MQTT and SQLite recording on the Pioreactor1 cluster in `26.14.0rc0`. The shared `local_bridge` setting enables workers, with individual overrides. | Workers keep recording through uplink outages and the leader receives queued telemetry when the link returns. |
| 2026-12-19 | A1 / S4 / S5 | Workers keep local control and recording across planned moves and outages. Membership and the last confirmed assignment survive a reboot. | Supersedes the restriction on deliberate moves. |
| 2026-12-19 | D4 / L4 | Only explicit leave or removal makes a joined unit standalone. Local leave works offline and keeps the current assignment and history. | Losing connectivity must never change authority. |
| 2026-12-19 | T1 / C1 | Reopen T1. Persist the worker's own experiment, current assignment and assignment history locally at assignment time. | Local jobs and standalone exports must work even if the leader never returns. |
