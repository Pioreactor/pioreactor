# Packaging

This directory contains files used to build or install Pioreactor outside the normal Python package runtime. Most files here are provisioning inputs: they seed databases, config directories, system services, or image-builder workspaces.

## Directories

- `shared-assets/`: one-time provisioning seed data shared by Linux installs and CustoPiZer image builds, including SQL, config, camera tuning, export datasets, UI descriptors, and example experiment profiles.
- `runtime-files/`: shared Linux runtime files consumed by both the generic Linux installer and CustoPiZer Raspberry Pi images, including lighttpd config, common systemd web units, logrotate config, tmpfiles config, helper scripts, and `/etc/pioreactor.env`.
- **EXPERIMENTAL** `linux-leader/`: installer scaffold and leader-only service templates for a Debian 13 Linux workstation.

## Release Artifacts

- `release-signing.md`: maintainer and fork instructions for signed `release_<version>.zip` archives, including why release archives are signed and how to recreate the signing setup.

## Boot-partition YAML imports

On Raspberry Pi images, `bootfs_files.service` imports supported YAML files on
each boot after firstboot/everyboot and before the web services and monitor.
Stage files under `/boot/firmware/pioreactor/` (the `pioreactor/` directory when
the boot partition is mounted on another computer):

- `experiment_profiles/*.yaml` or `*.yml`: leader only, using profile schema and semantic validation.
- `models/*.yaml` or `*.yml`: either role, using the `Model` schema.
- `hardware/**/*.yaml` or `*.yml`: either role, preserving nested HAT/model paths. Files must be YAML mappings; layered hardware compatibility is checked by the runtime.

Imports replace matching files under `$DOT_PIOREACTOR` atomically, without
backups, with ownership `pioreactor:www-data`. Successful inputs are removed
from the boot partition. Failed inputs remain with an adjacent `<filename>.log`
and are retried on the next boot. Unsupported files are left untouched. Workers
without `config.ini` defer all imports until their onboarding reboot. Profiles
staged on workers remain untouched. Profiles are made available, never started.

Plugin wheels continue to use the separate `bootfs_plugins.service`. Generic
Linux leaders do not use this Raspberry Pi boot-partition lifecycle. The
upcoming update installs the service for existing images and schedules it for
the next boot.

## Ownership Boundary

The Pioreactor repo owns these files because they describe the Pioreactor application runtime contract. CustoPiZer consumes selected files from here when building Raspberry Pi images, but CustoPiZer still owns Raspberry Pi image-specific boot, hardware, networking, service ordering, and firstboot behavior.

Wi-Fi recovery's script and systemd units live in `runtime-files/bash/pioreactor-wifi-recovery.sh` and `runtime-files/systemd/pioreactor-wifi-recovery.*`. CustoPiZer's asset sync copies them into every Raspberry Pi image build; its common `pioreactor.target` starts the timer. When changing recovery, also bundle matching copies in the next release's update scripts for existing installations. The recovery retries disconnected autoconnect client profiles at most every five minutes, respects intentional disconnects, and retains separate hardware-error checks for SDIO resets.

## WIP Local HTTPS Support

The runtime lighttpd assets include early, disabled support for serving the browser UI over local HTTPS. `runtime-files/lighttpd/10-pioreactor-https.conf` is copied into image and installer inputs, but it is not enabled by default. It expects a generated local certificate bundle at `/etc/pioreactor/tls/local-ui.lighttpd.pem` while the shared `50-pioreactorui.conf` proxies `/mqtt` to the existing Mosquitto WebSocket listener on `127.0.0.1:9001` for both HTTP and HTTPS.

This is infrastructure for a future opt-in setup flow, not production HTTPS-by-default. Do not change `config.example.ini` to `wss` / `443`, enable the lighttpd HTTPS config, add HTTP-to-HTTPS redirects, or add HSTS until the local CA generation, browser trust onboarding, certificate regeneration, and rollback behavior are productized.

## Browser MQTT

The main browser UI connects to `/mqtt` on the page's own host and port, using
WS for HTTP and WSS for HTTPS. The shared `50-pioreactorui.conf` excludes this
path from SPA rewriting and proxies it to the local Mosquitto WebSocket listener
at `127.0.0.1:9001`. Both image builds and the Linux installer consume this file;
the upcoming release also patches existing installations. Lighttpd uses
mod_magnet to require an exact match between the browser Origin and the request
scheme and authority. Clients connecting through a reverse proxy must preserve
both. Requests without an Origin are rejected.

The WebSocket listener accepts only the public account `pioreactor_ui` with
password `read-only`. It can read `pioreactor/#` and cannot publish. TCP port
1883 keeps its separate password file and existing permissions. Rotate default
TCP credentials independently. Origin checks protect browsers and do not
authenticate non-browser clients.

Configuration responses, history and configuration ZIPs mask MQTT and access
point credentials with `<redacted>`. Saving that value preserves the current
credential on the target. Enter a replacement when restoring to a new unit.
Keep a separate secure backup of credentials.

For an external broker or a customized WebSocket listener, set
`[mqtt] ui_use_proxy=false`. The browser then uses the existing `broker_address`
(semicolon-separated hosts), `broker_ws_port`, and `ws_protocol` settings.
Pioreactor jobs continue using their existing broker configuration in either mode.
Local Vite development proxies `/mqtt` to `127.0.0.1:9001`.

Deploy the proxy configuration with the frontend. A wheel-only or frontend-only
installation does not run the release migration and must provision the route
separately. Existing external-broker installations should set `ui_use_proxy=false`
and provision the same read-only account and an origin check on the external
listener before adopting the new frontend. Direct network access to the
packaged listener on port 9001 is no longer available.

## Worker MQTT bridge

The bridge is on by default (`local_bridge=true` under `[mqtt]` in the shared
configuration). To turn it off for one worker, set it to `false` in that worker's
`unit_config.ini` and reboot the idle worker. The Raspberry Pi image and release update install the systemd units.
The leader keeps its usual broker and cluster-wide database writer.

On a bridged worker, jobs connect to `127.0.0.1:1883`, the local `/mqtt`
proxy uses port 9001, and `mqtt_to_db_streaming` records that unit's messages
in `[storage] database`. The bridge uses the configured upstream MQTT
address, port, credentials and TLS settings. The existing worker database must
be provisioned before enabling the bridge.

Both roles run the packaged `mosquitto.service` with `/etc/mosquitto/mosquitto.conf`,
including its listeners and local password file. The worker adds a generated
fragment in `/etc/mosquitto/pioreactor.d/` for its upstream connection and
enables persistence. The queue uses the broker’s configured persistence directory
(`/var/lib/mosquitto/` on the Pioreactor image).

The bridge forwards `events/dosing` and `events/led_change` with the same
filter as job settings, including plugin settings and the retained `od_blank/means`
used by the UI. It also forwards logs. A plugin that publishes data outside
these topic patterns needs a matching upstream filter. The worker can queue up
to 10,000 messages beyond those in flight.
The leader sends targeted and broadcast setting changes and monitor identify
requests while connected. Error blink requests stay on the worker broker.
Reconnecting starts a fresh command session on the leader and resumes the
worker's local queue.

The profile runner publishes profile names on the leader's broker, where the
database writer records them in `experiment_profile_runs`.

### Worker access

The packaged worker broker listens on `127.0.0.1:1883`. Use the leader for
LAN MQTT clients. On promotion the broker restores the packaged network
listener only if Pioreactor changed it during enrollment.

After joining, the leader verifies a fresh SSH public-key login to the
expected worker, checks membership, and disables password and keyboard-interactive
authentication. A second key login must confirm the change within 90 seconds
or the worker restores its previous SSH settings. Leave the worker
powered on during this check. The SSH policy on the leader is unchanged.

The release migration runs once on the leader 15 minutes after its update,
allowing time for workers to upgrade. Offline, outdated or unverified workers
retain their existing SSH policy. Check `journalctl -u pioreactor-worker-ssh`
for warnings. Re-enroll skipped workers after verifying their host keys.
Administrators can connect from the
leader with `ssh pioreactor@UNIT.local`.

Leaving the cluster removes only `/etc/ssh/sshd_config.d/00-pioreactor-worker.conf`.
The previous SSH policy takes effect on reboot so another leader can enroll
the unit. Restrict access to the cluster leave API on untrusted networks.
