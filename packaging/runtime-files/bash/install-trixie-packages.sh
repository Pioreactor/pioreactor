#!/bin/bash
# The signed update archive carries all three architectures. Fresh installations
# download only their own packages, without adding a rolling APT source.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
mode=${1:-install}
case "$mode" in
    bundle) dest=$dir ;;
    offline|install)
        # shellcheck source=/dev/null
        . /etc/os-release
        if [[ ${VERSION_CODENAME:-} != trixie ]]; then
            echo "These packages require Debian or Raspberry Pi OS Trixie." >&2
            exit 1
        fi
        arch=$(dpkg --print-architecture)
        case "$arch" in
            armhf|arm64|amd64) ;;
            *) echo "Unsupported Trixie architecture: $arch" >&2; exit 1 ;;
        esac
        dest=$dir
        if [[ $mode == install ]]; then
            dest=$(mktemp -d)
            trap 'rm -rf "$dest"' EXIT
            chmod 755 "$dest"
        fi
        ;;
    *) exit 2 ;;
esac

installed_version() {
    dpkg-query -W -f='${db:Status-Status} ${Version}' "$1" 2>/dev/null | sed -n 's/^installed //p' || :
}

cd "$dest"
packages=()
while read -r digest file; do
    if [[ $mode != bundle ]]; then
        [[ $file == *"_$arch.deb" ]] || continue
        name=${file%%_*}
        version=${file#*_}
        current=$(installed_version "$name")
        # Never downgrade newer installations or add a broker to a brokerless worker.
        if [[ $mode == offline && $name != *sqlite3* && -z $(installed_version mosquitto) ]]; then
            continue
        fi
        if [[ -n $current ]] && dpkg --compare-versions "$current" ge "${version%_*}"; then
            continue
        fi
    fi
    if [[ $mode != offline ]]; then
        snapshot=https://snapshot.debian.org/archive/debian/20261215T000000Z/pool/main
        case "$file" in
            *sqlite3*) base=$snapshot/s/sqlite3 ;;
            *mosquitto*) base=https://repo.mosquitto.org/debian/pool/main/m/mosquitto ;;
            libmicrohttpd*) base=$snapshot/libm/libmicrohttpd ;;
            *) exit 1 ;;
        esac
        curl -fsSL --retry 3 "$base/$file" -o "$file"
    fi
    echo "$digest  $file" | sha256sum -c -
    if [[ $mode != bundle ]]; then
        [[ $(dpkg-deb -f "$file" Architecture) == "$arch" ]]
        [[ $(dpkg-deb -f "$file" Package) == "$name" ]]
        packages+=("$dest/$file")
    fi
done < "$dir/trixie-packages.sha256"

if (( ${#packages[@]} )); then
    options=(--no-remove -y -o Dpkg::Options::=--force-confold)
    if [[ $mode == offline ]]; then
        # --no-download also disables local .deb acquisition on Trixie. Resolve
        # exclusively against installed packages and the signed sidecars.
        options+=(-o Dir::Etc::sourcelist=- -o Dir::Etc::sourceparts=-)
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install "${options[@]}" "${packages[@]}"
fi
