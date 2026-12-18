#!/bin/bash

set -xeu

export LC_ALL=C

# The leader updates first. Run one pass after workers have had time to upgrade.
# Pass the source to systemd because the release directory is removed on exit.
if [[ $(hostname) == "$(sudo -u pioreactor -i pio config get cluster.topology leader_hostname)" ]]; then
    if systemctl is-active --quiet pioreactor-worker-ssh.timer pioreactor-worker-ssh.service; then
        exit 0
    fi
    migration="$(dirname "$0")/migrate_worker_ssh.py"
    test -s "$migration"
    systemd-run --collect --on-active=15min --unit=pioreactor-worker-ssh \
        --uid=pioreactor --property=EnvironmentFile=/etc/pioreactor.env \
        /opt/pioreactor/venv/bin/python3 -c "$(cat "$migration")"
fi
