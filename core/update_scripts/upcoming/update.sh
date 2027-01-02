#!/bin/bash

set -xeu

export LC_ALL=C

# Both images can lead, so every unit gets the same broker and writer start conditions.
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/migrate_job_ids.py"

# Prepare the listener policy and root-only setup helper before dpkg restarts the broker.
if dpkg-query -W -f='${db:Status-Status}' mosquitto 2>/dev/null | grep -qx installed; then
    broker_pid=$(systemctl show -p MainPID --value mosquitto.service)
    broker_config() {
        sha256sum /etc/mosquitto/mosquitto.conf /etc/mosquitto/conf.d/*.conf \
            /etc/mosquitto/ui.{acl,pw} /etc/systemd/system/mosquitto.service.d/30-pioreactor-local-bridge.conf \
            /usr/local/libexec/pioreactor/prepare-mosquitto.py 2>/dev/null || :
    }
    before=$(broker_config)
    bash "$SCRIPT_DIR/install-local-mqtt-bridge.sh"
    systemctl daemon-reload
    bash "$SCRIPT_DIR/install-browser-mqtt.sh"
fi
bash "$SCRIPT_DIR/install-trixie-packages.sh" offline
if [[ -n ${broker_pid:-} && $broker_pid != 0 ]]; then
    # Only restart for changed configuration when the package upgrade didn't already do so.
    if [[ $before != "$(broker_config)" && $broker_pid == "$(systemctl show -p MainPID --value mosquitto.service)" ]]; then
        systemctl try-restart mosquitto.service
    fi
    # The new ExecCondition skips a joined worker until post_update.sh enables its bridge.
    if ! systemctl is-active --quiet mosquitto.service; then
        sudo -u pioreactor -i /opt/pioreactor/venv/bin/python - <<'PY'
from pioreactor.config import uses_local_mqtt_bridge
from pioreactor.whoami import am_I_leader

if am_I_leader() or uses_local_mqtt_bridge():
    raise SystemExit("Mosquitto is not active after the package upgrade.")
PY
    fi
fi

# Sample the volume and alt-media charts, like the OD charts. Without this, they load every row of the experiment.
for chart in 03_alt_media_fraction.yaml 08_current_volume_ml.yaml; do
    chart="/home/pioreactor/.pioreactor/ui/charts/$chart"
    if [ -f "$chart" ]; then
        sudo -u pioreactor sed -i 's/^down_sample: false$/down_sample: true/' "$chart"
        chown pioreactor:www-data "$chart"
    fi
done

# Import legacy PWM assignments and warn about pumps without active calibrations.
if [ -f /home/pioreactor/.pioreactor/config.ini ]; then
    sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/migrate_pumps.py"
fi

if [ -d /home/pioreactor/.pioreactor ]; then
    bash "$SCRIPT_DIR/install-job-history.sh" /home/pioreactor/.pioreactor
fi
