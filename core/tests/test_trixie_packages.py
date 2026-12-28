# -*- coding: utf-8 -*-
import re
import subprocess
from pathlib import Path


SCRIPT_DIRECTORY = Path(__file__).resolve().parents[1] / "update_scripts" / "upcoming"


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
