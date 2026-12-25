#!/bin/bash

set -xeu

export LC_ALL=C

# Both images can lead, so every unit gets the same broker and writer start conditions.
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
bash "$SCRIPT_DIR/install-local-mqtt-bridge.sh"
systemctl daemon-reload
bash "$SCRIPT_DIR/install-browser-mqtt.sh"
systemctl try-restart mosquitto.service

# Sample the volume and alt-media charts, like the OD charts. Without this, they load every row of the experiment.
for chart in 03_alt_media_fraction.yaml 08_current_volume_ml.yaml; do
    chart="/home/pioreactor/.pioreactor/ui/charts/$chart"
    if [ -f "$chart" ]; then
        sudo -u pioreactor sed -i 's/^down_sample: false$/down_sample: true/' "$chart"
        chown pioreactor:www-data "$chart"
    fi
done

# Preserve calibrated assignments and leave other legacy ports for review.
if [ -f /home/pioreactor/.pioreactor/config.ini ]; then
    sudo -u pioreactor -i pio pumps migrate
    chown pioreactor:www-data /home/pioreactor/.pioreactor/storage/pumps.{json,lock}
fi
