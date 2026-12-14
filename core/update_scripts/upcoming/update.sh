#!/bin/bash

set -xeu

export LC_ALL=C

# Both images can lead, so every unit gets the same broker and writer start conditions.
bash "$(dirname "$0")/install-local-mqtt-bridge.sh"
systemctl daemon-reload

HOSTNAME=$(hostname)
LEADER_HOSTNAME=$(sudo -u pioreactor -i pio config get cluster.topology leader_hostname)

if [ "$HOSTNAME" = "$LEADER_HOSTNAME" ]; then
    DATABASE=$(sudo -u pioreactor -i pio config get storage database)
    test -f "$DATABASE"
    sudo -u pioreactor -i python3 - "$DATABASE" <<'PYTHON'
import sqlite3
import sys

with sqlite3.connect(sys.argv[1], timeout=60) as db:
    db.execute("BEGIN IMMEDIATE")
    # Keep od_readings.angle NOT NULL. These additions leave historical rows untouched.
    for table in ("od_readings", "raw_od_readings"):
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if table == "raw_od_readings" and "angle" not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN angle INTEGER")
        if "signal" not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN signal TEXT")
PYTHON
    chown pioreactor:www-data "$DATABASE"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "$SCRIPT_DIR/10_install_od_defaults.sh"
