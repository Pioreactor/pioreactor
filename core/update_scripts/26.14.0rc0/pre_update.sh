#!/bin/bash

set -xeu

export LC_ALL=C

# Lower bound version
min_version="26.13.0"

# Get the current version of pio
current_version=$(sudo -u pioreactor -i pio version)

# Use sorting to determine if the current version is less than the minimum version
is_valid=$(printf "%s\n%s" "$current_version" "$min_version" | sort -V | head -n1)

# If the smallest version isn't the minimum version, then current version is too low
if [ "$is_valid" != "$min_version" ]; then
    sudo -u pioreactor -i pio log -l ERROR -m "Version error: installed version $current_version is lower than the minimum required version $min_version."
    exit 1
fi

echo "Version check passed: $current_version"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Plugin installs used `pip install --ignore-installed`, which could leave newer copies of pinned
# dependencies (e.g. Adafruit-Blinka 10) written over the installed ones. Restore them from the
# bundled wheels before this release's wheel installs.
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/repair_duplicate_python_packages.py" "$SCRIPT_DIR/wheels"
