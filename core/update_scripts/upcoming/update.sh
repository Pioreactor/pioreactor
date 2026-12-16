#!/bin/bash

set -xeu

export LC_ALL=C

# Both images can lead, so every unit gets the same broker and writer start conditions.
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
bash "$SCRIPT_DIR/install-local-mqtt-bridge.sh"
systemctl daemon-reload
bash "$SCRIPT_DIR/install-browser-mqtt.sh"
systemctl try-restart mosquitto.service
