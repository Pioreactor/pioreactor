#!/bin/bash

set -xeu

export LC_ALL=C

# Both images can lead, so every unit gets the same broker and writer start conditions.
bash "$(dirname "$0")/install-local-mqtt-bridge.sh"
systemctl daemon-reload
