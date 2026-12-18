# -*- coding: utf-8 -*-
"""The leader must prove key access before a joined worker disables passwords."""
import shlex
import subprocess
from pathlib import Path

from pioreactor.exc import SSHError

SSH_POLICY = Path("/etc/ssh/sshd_config.d/00-pioreactor-worker.conf")

# This script only runs inside a fresh, public-key-only session. A second login
# must cancel the rollback. Even a disconnected leader cannot strand the worker.
_APPLY = r"""
set -eu
policy=$1
timer=pioreactor-ssh-rollback
if ! test -e "$policy"; then
    systemd-run --quiet --expand-environment=no --on-active=90s --collect --unit="$timer" \
        /bin/sh -ec 'rm -f "$1"; systemctl reload ssh' sh "$policy"
    printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' > "$policy"
    /usr/sbin/sshd -t
    systemctl reload ssh
fi
"""
_CONFIRM = r"""
set -eu
test -f "$1"
settings=$(/usr/sbin/sshd -T)
grep -qx 'passwordauthentication no' <<< "$settings"
grep -qx 'kbdinteractiveauthentication no' <<< "$settings"
if systemctl is-active --quiet pioreactor-ssh-rollback.timer; then
    systemctl stop pioreactor-ssh-rollback.timer
fi
"""


def secure_worker_ssh(worker: str, address: str, leader: str) -> None:
    if worker == leader:
        raise SSHError("Refusing to change SSH on the leader.")

    # No agent, existing multiplexed connection, password, or untrusted host key.
    ssh = [
        "ssh",
        "-S",
        "none",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "IdentityAgent=none",
        "-o",
        "StrictHostKeyChecking=yes",
        f"pioreactor@{address}",
    ]
    # Ignore stale inventory entries and wait for the worker's leave support
    # to be installed during a rolling upgrade.
    check = (
        f'test "$(hostname)" = {shlex.quote(worker)} && '
        f'test "$(pio config get cluster.topology leader_hostname)" = {shlex.quote(leader)} && '
        '/opt/pioreactor/venv/bin/python -c "import pioreactor.worker_ssh"'
    )
    command = check + " && sudo -n /bin/bash -s -- " + str(SSH_POLICY)
    for script in ("true", _APPLY, _CONFIRM):
        try:
            result = subprocess.run([*ssh, command], input=script, text=True, capture_output=True, timeout=25)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SSHError(str(error)) from error
        if result.returncode:
            raise SSHError(
                result.stderr.strip() or "Check the worker's hostname, membership and software version."
            )
