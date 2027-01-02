# -*- coding: utf-8 -*-
import re
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT_DIRECTORY = Path(__file__).resolve().parents[1] / "update_scripts" / "upcoming"


@pytest.mark.parametrize(
    ("unit", "bridge", "should_continue"),
    [("worker", None, True), ("worker", "false", True), ("worker", "true", False), ("leader", None, False)],
)
def test_upgrade_when_previously_running_broker_stops(
    tmp_path: Path, unit: str, bridge: str | None, should_continue: bool
) -> None:
    # On 26.13.0 a joined leader-worker can still have a running broker. The new
    # ExecCondition skips it during package installation, before post_update.sh.
    (tmp_path / "config.ini").write_text(
        "[cluster.topology]\nleader_hostname=leader\nleader_address=leader.local\n"
    )
    if bridge is not None:
        (tmp_path / "unit_config.ini").write_text(f"[mqtt]\nlocal_bridge={bridge}\n")
    for helper in (
        "migrate_job_ids.py",
        "install-local-mqtt-bridge.sh",
        "install-browser-mqtt.sh",
        "install-trixie-packages.sh",
    ):
        (tmp_path / helper).touch()
    script = (SCRIPT_DIRECTORY / "update.sh").read_text().replace("/home/pioreactor/", f"{tmp_path}/")
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
            export HOSTNAME=$1 TESTING=0 GLOBAL_CONFIG=$PWD/config.ini LOCAL_CONFIG=$PWD/unit_config.ini
            python_bin=$2
            sudo() { shift 4; "$python_bin" "$@"; }
            dpkg-query() { echo installed; }
            sha256sum() { :; }
            systemctl() {
                case "$1" in
                    show) echo 836 ;;
                    daemon-reload) : ;;
                    is-active) return 3 ;;
                    *) exit 99 ;;
                esac
            }
            """
            + script,
            "update.sh",
            unit,
            sys.executable,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    if should_continue:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "Mosquitto is not active" in result.stderr


def test_trixie_release_packages_cover_all_targets() -> None:
    manifest = SCRIPT_DIRECTORY / "trixie-packages.sha256"
    pins = {}
    for line in manifest.read_text().splitlines():
        digest, filename = line.split()
        assert re.fullmatch("[0-9a-f]{64}", digest)
        name, version, arch = filename.removesuffix(".deb").split("_")
        assert (name, arch) not in pins
        pins[name, arch] = version

    for arch in ("amd64", "arm64", "armhf"):
        assert pins["sqlite3", arch] == pins["libsqlite3-0", arch] == pins["sqlite3", "arm64"]
        assert pins["mosquitto", arch] == pins["mosquitto-clients", arch] == pins["libmosquitto1", arch]
        assert pins["mosquitto", arch] == pins["mosquitto", "arm64"]
        assert pins["libmicrohttpd12t64", arch]


def test_mosquitto_upgrade_keeps_browser_credentials_and_privileged_preparation(tmp_path: Path) -> None:
    # Run the shared scripts twice in a fake filesystem. Mosquitto 2.1 refuses
    # to create a password file that already exists, even with -c.
    broker = tmp_path / "etc/mosquitto"
    broker.mkdir(parents=True)
    (broker / "mosquitto.conf").write_text(f"acl_file {broker}/ui.acl\n")
    for directory in ("conf-available", "conf-enabled"):
        (tmp_path / "etc/lighttpd" / directory).mkdir(parents=True)
    for script in ("install-local-mqtt-bridge.sh", "install-browser-mqtt.sh"):
        source = (SCRIPT_DIRECTORY / script).read_text().replace("/etc/", f"{tmp_path}/etc/")
        for _ in range(2):
            subprocess.run(
                [
                    "bash",
                    "-c",
                    """
install() { :; }
chown() { :; }
lighttpd() { :; }
mosquitto_passwd() {
    [[ ! -e $3 ]] || return 1
    echo 'pioreactor_ui:hash' > "$3"
}
"""
                    + source,
                ],
                check=True,
                cwd=tmp_path,
            )

    assert (broker / "ui.pw").read_text() == "pioreactor_ui:hash\n"
    unit = tmp_path / "etc/systemd/system/mosquitto.service.d/30-pioreactor-local-bridge.conf"
    assert (
        "ExecCondition=!/usr/bin/python3 -I /usr/local/libexec/pioreactor/prepare-mosquitto.py"
        in unit.read_text()
    )
    assert (broker / "mosquitto.conf").read_text().count("include_dir ") == 1
