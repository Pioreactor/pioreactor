#!/bin/bash

set -xeu

export LC_ALL=C

bash "$(dirname "$0")/enable_local_bridge.sh"

# This release renames MQTT topics these services subscribe to, so load the new code now.
# Skip stopped services: `pio repair` starts the ones this unit needs.
systemctl try-restart pioreactor_startup_run@monitor.service || :
systemctl try-restart pioreactor_startup_run@mqtt_to_db_streaming.service || :

# The leader updates first. Run one pass after workers have had time to upgrade.
# Pass the source to systemd because the release directory is removed on exit.
leader_hostname=$(sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio config get cluster.topology leader_hostname)
if [[ $(hostname) == "$leader_hostname" ]]; then
    if systemctl is-active --quiet pioreactor-worker-ssh.timer pioreactor-worker-ssh.service; then
        exit 0
    fi
    migration="$(dirname "$0")/migrate_worker_ssh.py"
    test -s "$migration"
    systemd-run --collect --on-active=15min --unit=pioreactor-worker-ssh \
        --uid=pioreactor --property=EnvironmentFile=/etc/pioreactor.env \
        /opt/pioreactor/venv/bin/python3 -c "$(cat "$migration")"
fi
