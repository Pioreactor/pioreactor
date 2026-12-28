#!/bin/bash
set -euo pipefail

units=/etc/systemd/system
writer=pioreactor_startup_run@mqtt_to_db_streaming.service
install -D -m 0755 "$(dirname "$0")/prepare-mosquitto.py" /usr/local/libexec/pioreactor/prepare-mosquitto.py
install -d -m 2750 -o root -g mosquitto /etc/mosquitto/pioreactor.d

# Read the worker override after the image's final "persistence false".
include='include_dir /etc/mosquitto/pioreactor.d'
grep -qxF "$include" /etc/mosquitto/mosquitto.conf || printf '\n%s\n' "$include" >> /etc/mosquitto/mosquitto.conf

mkdir -p "$units/mosquitto.service.d" "$units/$writer.d" "$units/pioreactor-worker.target.wants"
cat > "$units/mosquitto.service.d/30-pioreactor-local-bridge.conf" <<'UNIT'
[Unit]
After=firstboot.service everyboot.service
Before=pioreactor_startup_run@monitor.service
[Service]
# Mosquitto 2.1 sets User=mosquitto. Only this helper writes root-owned configuration.
ExecCondition=!/usr/bin/python3 -I /usr/local/libexec/pioreactor/prepare-mosquitto.py
UNIT

# Replace the image's leader-only condition so an opted-in worker also records. Exit 3 skips a unit
# joined to another leader. Any other failure starts the writer, so the error shows and is retried.
cat > "$units/$writer.d/30-pioreactor-local-bridge.conf" <<'UNIT'
[Unit]
After=mosquitto.service
[Service]
ExecCondition=
ExecCondition=:/bin/sh -c '/opt/pioreactor/venv/bin/python -c "import sys; from pioreactor.config import uses_local_mqtt_bridge; from pioreactor.whoami import am_I_leader; sys.exit(0 if am_I_leader() or uses_local_mqtt_bridge() else 3)"; [ $? -ne 3 ]'
UNIT
ln -sfn /usr/lib/systemd/system/mosquitto.service "$units/pioreactor-worker.target.wants/mosquitto.service"
ln -sfn ../pioreactor_startup_run@.service "$units/pioreactor-worker.target.wants/$writer"
