#!/bin/bash

set -xeu

export LC_ALL=C

# Turn the local MQTT bridge on for existing clusters, as on new installs. Keep a value someone already chose.
DOT_PIOREACTOR="/home/pioreactor/.pioreactor"
CRUDINI="/opt/pioreactor/venv/bin/crudini"

for CONFIG_FILE in "$DOT_PIOREACTOR/config.ini" "$DOT_PIOREACTOR/config.ini.standalone"; do
    [ -f "$CONFIG_FILE" ] || continue
    if ! sudo -u pioreactor "$CRUDINI" --get "$CONFIG_FILE" mqtt local_bridge >/dev/null 2>&1; then
        sudo -u pioreactor "$CRUDINI" --ini-options=nospace --set "$CONFIG_FILE" mqtt local_bridge true
        chown pioreactor:www-data "$CONFIG_FILE"
    fi
done

# Jobs on this worker now connect to its own broker, so start it here instead of waiting for a reboot.
# post_update.sh restarts monitor next, and `pio repair` starts the database writer.
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python -c \
    "import sys; from pioreactor.config import uses_local_mqtt_bridge; sys.exit(not uses_local_mqtt_bridge())" || exit 0

broker_accepts_login() (
    set +x # Keep the password out of the update log.
    username=$(sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio config get mqtt username 2>/dev/null || echo pioreactor)
    password=$(sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio config get mqtt password 2>/dev/null || echo raspberry)
    mosquitto_sub -h 127.0.0.1 -p 1883 -u "$username" -P "$password" -t '$SYS/broker/version' -C 1 -W 10 >/dev/null
)

# Units flashed with a worker-only image have no database, and a custom MQTT password is only set on the
# leader's broker. Neither can use the bridge, so keep them connected straight to the leader.
if ! { systemctl restart mosquitto.service && broker_accepts_login; }; then
    systemctl stop mosquitto.service || :  # Worker-only images may have no broker to stop.
    sudo -u pioreactor "$CRUDINI" --ini-options=nospace --set "$DOT_PIOREACTOR/unit_config.ini" mqtt local_bridge false
    chown pioreactor:www-data "$DOT_PIOREACTOR/unit_config.ini"
    sudo -u pioreactor -i pio log -l WARNING -m "The local MQTT bridge could not start, so this unit keeps using the leader's broker. Set [mqtt] local_bridge=false in unit_config.ini."
fi
