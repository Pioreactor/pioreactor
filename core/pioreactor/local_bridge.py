# -*- coding: utf-8 -*-
"""Prepare the packaged Mosquitto service on a Pioreactor image.

systemd runs a root-owned copy with the system Python in isolated mode.
Only standard-library imports belong here.
"""
import configparser
import os
import re
import socket
import sys
import tempfile
from pathlib import Path


def bridge_topic_rules(unit: str) -> str:
    # Job settings (<job>/<setting>) and events (events/<type>) share the same depth.
    up_topics = (
        "+/+/+",
        "+/logs/+/+/#",
    )
    rules = [f"topic pioreactor/{unit}/{topic} out 2" for topic in up_topics]
    for target in (unit, "$broadcast"):
        rules.append(f"topic pioreactor/{target}/+/+/+/set in 1")
        rules.append(f"topic pioreactor/{target}/+/monitor/commands/identify in 1")
    rules.append(f"topic pioreactor/{unit}/$experiment/assignment in 1")
    return "\n".join(rules) + "\n"


def prepare_broker(config: configparser.ConfigParser, unit: str, fragment: Path) -> bool:
    """
    Return whether this unit runs Mosquitto. Every image can lead, so the broker starts unless
    the configuration names another leader and this unit has not opted in to the bridge.
    A bridged worker must already have its history DB.
    """
    fragment.unlink(missing_ok=True)
    leader_hostname = config.get("cluster.topology", "leader_hostname", fallback=None)
    if not leader_hostname or leader_hostname == unit:
        return True
    if not config.getboolean("mqtt", "local_bridge", fallback=False):
        return False

    database = Path(config["storage"]["database"])
    if not database.is_file():
        raise FileNotFoundError(f"Cannot start MQTT bridge: worker database {database} is missing.")

    leader_address = config.get("cluster.topology", "leader_address", fallback="localhost")
    host = config.get("mqtt", "broker_address", fallback=leader_address).split(";")[0].strip()
    port = config.getint("mqtt", "broker_port", fallback=1883)
    username = config.get("mqtt", "username", fallback="pioreactor")
    password = config.get("mqtt", "password", fallback="raspberry")
    if any(not s or any(char in s for char in "\r\n\x00") for s in (unit, host, username, password)):
        raise ValueError("MQTT bridge settings must be nonempty single-line values.")
    if any(c.isspace() or c in "+#/" for c in unit + host):
        raise ValueError("Invalid MQTT bridge hostname.")
    tls = "bridge_capath /etc/ssl/certs\n" if config.getboolean("mqtt", "use_tls", fallback=False) else ""

    # The directory is root-owned and setgid mosquitto so the daemon can reread on reload.
    pending = fragment.with_suffix(".tmp")
    pending.write_text(
        "persistence true\nmax_queued_messages 10000\n"
        f"connection {unit}-bridge\naddress {host}:{port}\n"
        f"remote_username {username}\nremote_password {password}\n{tls}"
        "cleansession true\nlocal_cleansession false\n" + bridge_topic_rules(unit)
    )
    pending.replace(fragment)
    return True


def configure_listener(path: Path, worker: bool) -> None:
    """Change only the packaged TCP listener. Preserve custom loopback bindings on promotion."""
    public = "listener 1883"
    local = "listener 1883 127.0.0.1"
    marker = "# Pioreactor worker TCP listener"
    text = path.read_text(encoding="utf-8")
    before, after = public, f"{marker}\n{local}"
    if not worker:
        before, after = after, before
    updated = re.sub(f"^{re.escape(before)}$", after, text, flags=re.MULTILINE)
    if updated == text:
        if worker and local not in text.splitlines():
            raise ValueError("Expected the packaged MQTT listener or a loopback listener on port 1883.")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        pending.write(updated.encode())
        os.fchmod(pending.fileno(), path.stat().st_mode & 0o777)
    os.replace(pending.name, path)


def main(dot_pioreactor: Path, unit: str, fragment: Path, broker_config: Path) -> int:
    """Exit code for systemd's ExecCondition: 0 starts Mosquitto, 1 skips it, and 255 fails it."""
    config = configparser.ConfigParser(strict=False, allow_no_value=True)
    config.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        # Missing or unreadable files are skipped, which leaves the leader's broker running.
        config.read([dot_pioreactor / "config.ini", dot_pioreactor / "unit_config.ini"], encoding="utf-8")
    except (configparser.Error, ValueError) as exc:
        fragment.unlink(missing_ok=True)
        print(
            f"Starting Mosquitto without a bridge. Unreadable Pioreactor configuration: {exc}",
            file=sys.stderr,
        )
        return 0

    try:
        if not prepare_broker(config, unit, fragment):
            return 1
        leader = config.get("cluster.topology", "leader_hostname", fallback="")
        if leader:
            configure_listener(broker_config, worker=leader != unit)
        return 0
    except (OSError, ValueError, KeyError, configparser.Error) as exc:
        print(exc, file=sys.stderr)
        return 255


if __name__ == "__main__":
    os.umask(0o027)
    sys.exit(
        main(
            Path("/home/pioreactor/.pioreactor"),
            socket.gethostname(),
            Path("/etc/mosquitto/pioreactor.d/bridge.conf"),
            Path("/etc/mosquitto/mosquitto.conf"),
        )
    )
