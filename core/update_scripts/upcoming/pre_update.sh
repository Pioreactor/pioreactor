#!/bin/bash

set -xeu

export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Make installed packages match the bundled wheels: plugin installs could leave newer copies of pinned
# dependencies (e.g. Adafruit-Blinka 10) written over the installed ones, and Pi-built wheels can carry
# requirements the release does not bundle (rpi_ws281x from piwheels' Blinka). Run before the offline install.
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/repair_python_packages.py" "$SCRIPT_DIR/wheels"
