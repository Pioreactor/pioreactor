#!/bin/bash

set -xeu

export LC_ALL=C

# Lower bound version
min_version="26.13.0"

# Get the current version of pio
current_version=$(sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio version)

# Use sorting to determine if the current version is less than the minimum version
is_valid=$(printf "%s\n%s" "$current_version" "$min_version" | sort -V | head -n1)

# If the smallest version isn't the minimum version, then current version is too low
if [ "$is_valid" != "$min_version" ]; then
    sudo -u pioreactor -i pio log -l ERROR -m "Version error: installed version $current_version is lower than the minimum required version $min_version."
    exit 1
fi

echo "Version check passed: $current_version"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Install mod_magnet offline. Keep an already-installed matching module or newer Lua.
arch=$(dpkg --print-architecture)
installed() {
    [[ $(dpkg-query -W -f='${Status}' "$1" 2>/dev/null) == 'install ok installed' ]]
}
if ! installed lighttpd-modules-lua; then
    (
        cd "$SCRIPT_DIR"
        case "$arch" in arm64|armhf|amd64) ;; *) exit 1 ;; esac
        version=$(dpkg-query -W -f='${Version}' lighttpd)
        case "$arch:$version" in
            armhf:1.4.79-1) lua_version=5.4.7-1 ;; # Raspbian Trixie
            *:1.4.79-2) lua_version=5.4.7-1+b2 ;; # Debian Trixie
            *)
                echo "Install lighttpd-modules-lua matching lighttpd $version before upgrading." >&2
                exit 1
                ;;
        esac
        packages=("lighttpd-modules-lua_${version}_${arch}.deb")
        if ! installed liblua5.4-0; then
            packages=("liblua5.4-0_${lua_version}_${arch}.deb" "${packages[@]}")
        fi
        for package in "${packages[@]}"; do
            grep -F "  $package" mqtt.sha256 | sha256sum -c -
            [[ $(dpkg-deb -f "$package" Architecture) == "$arch" ]]
            [[ $(dpkg-deb -f "$package" Package) == "${package%%_*}" ]]
        done
        dpkg -i "${packages[@]}"
        installed lighttpd-modules-lua
    )
fi

# SQLite has no ADD COLUMN IF NOT EXISTS. Leave older assignments unknown.
database=$(sudo -u pioreactor -H /opt/pioreactor/venv/bin/pio config get storage database)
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
    add_column dosing_events pump_name
    add_column dosing_events pump_model
    for column in model_name model_version software_version; do
        add_column experiment_worker_assignments_history "$column"
    done
fi

# Make installed packages match the bundled wheels: plugin installs could leave newer copies of pinned
# dependencies (e.g. Adafruit-Blinka 10) written over the installed ones, and Pi-built wheels can carry
# requirements the release does not bundle (rpi_ws281x from piwheels' Blinka). Run before the offline install.
sudo -u pioreactor -i /opt/pioreactor/venv/bin/python "$SCRIPT_DIR/repair_python_packages.py" "$SCRIPT_DIR/wheels"
