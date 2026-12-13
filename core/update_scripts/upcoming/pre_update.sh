#!/bin/bash

set -xeu

export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# SQLite has no ADD COLUMN IF NOT EXISTS. Leave older assignments unknown.
database=$(sudo -u pioreactor -i pio config get storage database)
if [ -f "$database" ]; then
    add_column() {
        local table=$1 column=$2
        local present
        present=$(sqlite3 "$database" "SELECT count(*) FROM pragma_table_info('$table') WHERE name='$column'")
        if [ "$present" = 0 ]; then
            sqlite3 -bail -cmd '.timeout 10000' "$database" "ALTER TABLE $table ADD COLUMN $column TEXT"
        fi
    }
    add_column workers software_version
    for column in model_name model_version software_version; do
        add_column experiment_worker_assignments_history "$column"
    done
fi

# Make installed packages match the bundled wheels: plugin installs could leave newer copies of pinned
# dependencies (e.g. Adafruit-Blinka 10) written over the installed ones, and Pi-built wheels can carry
# requirements the release does not bundle (rpi_ws281x from piwheels' Blinka). Run before the offline install.
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/repair_python_packages.py" "$SCRIPT_DIR/wheels"
