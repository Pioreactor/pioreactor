# -*- coding: utf-8 -*-
"""Prepare the packaged Mosquitto service on a Pioreactor image.

systemd runs a root-owned copy with the system Python in isolated mode.
Only standard-library imports belong here.
"""
import configparser
import os
import socket
import sys
from pathlib import Path


def bridge_topic_rules(unit: str) -> str:
    # Job settings have one fewer topic level than the corresponding /set command.
    up_topics = (
        "+/dosing_events",
        "+/led_change_events",
        "+/+/+",
        "+/logs/+/+/#",
        "+/od_blank/mean/+",
        "+/experiment_profile/+/experiment_profile_name",
    )
    rules = [f"topic pioreactor/{unit}/{topic} out 2" for topic in up_topics]
    for target in (unit, "$broadcast"):
        for suffix in (
            "+/+/+/set",
            "+/monitor/flicker_led_response_okay",
            "+/monitor/flicker_led_with_error_code",
        ):
            rules.append(f"topic pioreactor/{target}/{suffix} in 1")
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


def main(dot_pioreactor: Path, unit: str, fragment: Path) -> int:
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
        return 0 if prepare_broker(config, unit, fragment) else 1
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
        )
    )
