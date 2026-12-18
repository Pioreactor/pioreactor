# -*- coding: utf-8 -*-
import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from time import sleep
from time import time
from urllib.parse import quote

import click
from msgspec.json import encode as dumps
from pioreactor import types as pt
from pioreactor import whoami
from pioreactor.cli.model import format_model_assignment
from pioreactor.config import config
from pioreactor.config import leader_address
from pioreactor.config import leader_hostname
from pioreactor.config import resolve_global_config_path
from pioreactor.config import set_config_value_in_file
from pioreactor.exc import RsyncError
from pioreactor.exc import SSHError
from pioreactor.http_response import summarize_error_response
from pioreactor.logging import create_logger
from pioreactor.logging import CustomLogger
from pioreactor.mureq import HTTPErrorStatus
from pioreactor.mureq import HTTPException
from pioreactor.pubsub import delete_from_leader
from pioreactor.pubsub import get_from
from pioreactor.pubsub import get_from_leader
from pioreactor.pubsub import put_into_leader
from pioreactor.pubsub import subscribe
from pioreactor.utils import networking
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.timing import catchtime
from pioreactor.worker_ssh import secure_worker_ssh

WORKER_SSH_SETUP_SCRIPT = "/usr/local/bin/add_new_pioreactor_worker_from_leader.sh"


def get_workers_in_inventory() -> tuple[pt.Unit, ...]:
    result = get_from_leader("/api/workers")
    result.raise_for_status()
    return tuple(worker["pioreactor_unit"] for worker in result.json())


def get_active_workers_in_inventory() -> tuple[pt.Unit, ...]:
    result = get_from_leader("/api/workers")
    result.raise_for_status()
    return tuple(worker["pioreactor_unit"] for worker in result.json() if bool(worker["is_active"]))


def get_active_workers_in_experiment(experiment: pt.Experiment) -> tuple[pt.Unit, ...]:
    result = get_from_leader(f"/api/experiments/{experiment}/workers")
    result.raise_for_status()
    return tuple(worker["pioreactor_unit"] for worker in result.json() if bool(worker["is_active"]))


def get_workers_in_experiment(experiment: pt.Experiment) -> tuple[pt.Unit, ...]:
    result = get_from_leader(f"/api/experiments/{experiment}/workers")
    result.raise_for_status()
    return tuple(worker["pioreactor_unit"] for worker in result.json())


def _unique_worker_add_address_candidates(hostname: str, address: str | None) -> tuple[str, ...]:
    if address:
        return (address,)

    candidates: list[str | None] = [config.get("cluster.addresses", hostname, fallback=None)]
    try:
        candidates.extend(
            worker.ipv4_address
            for worker in networking.discover_workers_on_network(terminate=True)
            if worker.hostname == hostname
        )
    except OSError:
        pass

    candidates.append(networking.add_local(hostname))

    unique_candidates: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique_candidates:
            unique_candidates.append(candidate)

    return tuple(unique_candidates)


def _find_reachable_worker_add_address(hostname: str, candidates: tuple[str, ...]) -> str | None:
    checks, max_checks = 0, 15
    sleep_time = 3

    while checks < max_checks:
        for candidate in candidates:
            if networking.is_address_on_network(candidate, timeout=2):
                return candidate

        checks += 1
        click.echo(f"`{hostname}` not found on network - checking again.")
        if checks < max_checks:
            sleep(sleep_time)

    return None


def _set_up_ssh_to_worker(logger: CustomLogger, hostname: str, password: str, address: str) -> None:
    res = subprocess.run(
        ["bash", WORKER_SSH_SETUP_SCRIPT, hostname, address],
        capture_output=True,
        text=True,
        env={**os.environ, "SSHPASS": password},
    )
    if res.returncode != 0:
        message = f"Unable to set up SSH to {hostname}: {res.stderr.strip()}"
        logger.error(message)
        raise click.ClickException(message)


def _join_worker_to_cluster(
    logger: CustomLogger, hostname: str, address: str, model_name: str | None, model_version: str | None
) -> None:
    args = ["cluster", "join", "--leader-time", str(int(time()))]
    if model_name and model_version:
        args.extend(["--model-name", model_name, "--model-version", model_version])
    staged_config = ".pioreactor/.incoming-config.ini"
    try:
        # Pass the address, not the hostname: this process's config predates its new cluster.addresses entry.
        networking.cp_file_across_cluster(
            address, str(resolve_global_config_path()), staged_config, timeout=15
        )
        # Only a fresh worker needs the config installed before the CLI can start.
        networking.ssh(
            address,
            "set -ea; . /etc/pioreactor.env; set +a; "
            'active_config="${GLOBAL_CONFIG:-$DOT_PIOREACTOR/config.ini}"; '
            f'staged_config="$PWD/{staged_config}"; '
            """trap 'rm -f "$staged_config"' EXIT; """
            'test -f "$active_config" || cp -p "$staged_config" "$active_config"; '
            f'"$PIO_EXECUTABLE" {shlex.join(args)} --staged-config "$staged_config"',
            detach=False,
        )
    except (RsyncError, SSHError) as error:
        reason = str(error).removeprefix("Error: ")
        message = f"Unable to configure {hostname}: {reason}"
        logger.error(message)
        raise click.ClickException(message) from error


@click.command(name="add", short_help="add a pioreactor worker")
@click.argument("hostname")
@click.option("--password", "-p", default="raspberry")
@click.option(
    "--model-name",
    "-m",
)
@click.option(
    "--model-version",
    "-v",
)
@click.option("--address", "-a")
def add_worker(
    hostname: str, password: str, model_name: str | None, model_version: str | None, address: str | None
) -> None:
    """
    Add an idle Pioreactor to the cluster. The Pioreactor must be powered on and running this release.

    \b
    Steps, each safe to retry:
      1. find the worker on the network, and set up SSH keys to it
      2. register it with the leader
      3. send the shared config to `pio cluster join` on the unit for validation and installation
      4. reboot it
    """
    # Exit through ClickException, so stderr ends with `Error: <reason>`: the UI shows that line.
    if hostname.endswith(".local"):
        raise click.ClickException("Please provide the hostname without the `.local` suffix.")

    if hostname == whoami.get_unit_name():
        raise click.ClickException(
            "You cannot add the current leader Pioreactor as a worker this way. Email us at support@pioreactor.com"
        )

    if (model_name is None) != (model_version is None):
        raise click.BadParameter("Provide both --model-name and --model-version.")

    # A second CLI setup must not adopt a registration while the first may still roll it back.
    try:
        click.get_current_context().with_resource(
            local_file_lock(f"worker-setup-{quote(hostname, safe='')}.lock", blocking=False)
        )
    except BlockingIOError as error:
        raise click.ClickException(f"Setup is already in progress for {hostname}.") from error

    logger = create_logger(
        "add_pioreactor",
        unit=whoami.get_unit_name(),
        experiment=whoami.UNIVERSAL_EXPERIMENT,
    )
    logger.info(f"Adding new pioreactor `{hostname}` to cluster.")

    address_candidates = _unique_worker_add_address_candidates(hostname, address)
    worker_address: str | None = None

    if not whoami.is_testing_env():
        with catchtime() as elapsed:
            worker_address = _find_reachable_worker_add_address(hostname, address_candidates)
        if worker_address is None:
            message = (
                f"`{hostname}` not found on network after {round(elapsed())} seconds. "
                f"Checked: {', '.join(address_candidates)}. Check that i) the name is correct, ii) worker is powered on, iii) any WiFi credentials to the network are correct."
            )
            logger.error(message)
            raise click.ClickException(message)

        _set_up_ssh_to_worker(logger, hostname, password, worker_address)
        if address is not None and networking.is_ipv4_address(address):
            # Only pin an address the user chose: a discovered one is often a DHCP lease that later changes.
            set_config_value_in_file(resolve_global_config_path(), "cluster.addresses", hostname, address)

    # Register before configuring the worker, so it can report its model to the leader.
    try:
        r = put_into_leader(
            "/api/workers",
            json={"pioreactor_unit": hostname, "model_name": model_name, "model_version": model_version},
        )
        r.raise_for_status()
    except HTTPErrorStatus:
        message = f"Did not add worker {hostname} to the inventory. {summarize_error_response(r)}"
        logger.error(message)
        raise click.ClickException(message)
    except HTTPException:
        message = f"Not able to connect to leader's backend at {leader_address}."
        logger.error(message)
        raise click.ClickException(message)

    if worker_address is not None:
        try:
            _join_worker_to_cluster(logger, hostname, worker_address, model_name, model_version)
        except click.ClickException:
            if r.status_code == 201 and (added_at := r.json().get("added_at")):
                try:
                    rollback = delete_from_leader(f"/api/workers/{hostname}/registration/{added_at}")
                    rollback.raise_for_status()
                except HTTPException as error:
                    logger.warning(f"Could not roll back the inventory registration for {hostname}: {error}")
            raise
        try:
            secure_worker_ssh(hostname, worker_address, whoami.get_unit_name())
        except SSHError as error:
            # Rebooting now could cancel the worker's pending SSH rollback.
            message = (
                f"`{hostname}` joined but was not rebooted. Could not verify key-only SSH: {error}. "
                "Check leader key access and retry enrollment."
            )
            logger.error(message)
            raise click.ClickException(message) from error
        try:
            networking.ssh(worker_address, "sudo reboot")
        except SSHError as error:
            message = f"{hostname} joined the cluster, but couldn't be rebooted: {error} Reboot it manually."
            logger.error(message)
            raise click.ClickException(message) from error

    logger.notice(f"New pioreactor `{hostname}` successfully added to cluster. `{hostname}` will reboot now.")


@click.command(name="remove", short_help="remove a pioreactor worker")
@click.argument("worker")
def remove_worker(worker: pt.Unit) -> None:
    try:
        r = delete_from_leader(f"/api/workers/{worker}")
        r.raise_for_status()
    except HTTPErrorStatus:
        if r.status_code >= 500:
            click.echo("Server error. Could not complete. See UI logs.")
        else:
            click.echo(f"Worker {worker} not present to be removed. Check hostname.")
        raise click.Abort()
    except HTTPException:
        click.echo(f"Not able to connect to leader's backend at {leader_address}.")
        raise click.Abort()
    else:
        click.echo(f"Removed {worker} from cluster.")  # this needs to shutdown the worker too???


@click.command(name="assign", short_help="assign a pioreactor worker")
@click.argument("worker")
@click.argument("experiment")
def assign_worker_to_experiment(worker: pt.Unit, experiment: pt.Experiment) -> None:
    try:
        r = put_into_leader(
            f"/api/experiments/{experiment}/workers",
            json={"pioreactor_unit": worker},
        )
        r.raise_for_status()
    except HTTPErrorStatus as error:
        raise click.ClickException(summarize_error_response(r)) from error
    except HTTPException:
        click.echo("Not able to connect to leader's backend.")
        raise click.Abort()
    else:
        click.echo(f"Assigned {worker} to {experiment}")


@click.command(name="unassign", short_help="unassign a pioreactor worker")
@click.argument("worker")
@click.argument("experiment")
def unassign_worker_from_experiment(worker: pt.Unit, experiment: pt.Experiment) -> None:
    try:
        r = delete_from_leader(
            f"/api/experiments/{experiment}/workers/{worker}",
        )
        r.raise_for_status()
    except HTTPErrorStatus:
        click.echo("Error")
        raise click.Abort()
    except HTTPException:
        click.echo("Not able to connect to leader's backend.")
        raise click.Abort()
    else:
        click.echo(f"Unassigned {worker} from {experiment}")


@click.command(name="update-active", short_help="change active of worker")
@click.argument("hostname")
@click.argument("active", type=click.IntRange(0, 1))
def update_active(hostname: pt.Unit, active: int) -> None:
    try:
        r = put_into_leader(
            f"/api/workers/{hostname}/is_active",
            json={"is_active": active},
        )
        r.raise_for_status()
    except HTTPErrorStatus:
        raise click.ClickException(summarize_error_response(r))
    except HTTPException:
        click.echo("Not able to connect to leader's backend.")
        raise click.Abort()
    else:
        click.echo(f"Updated {hostname}'s active to {bool(active)}")


@click.group(name="model", short_help="get or set a worker's model")
def worker_model() -> None:
    pass


@worker_model.command(name="get", short_help="print the worker's model assignment")
@click.argument("worker")
@click.option("--json", "json_output", is_flag=True, help="output as json")
def get_worker_model(worker: pt.Unit, json_output: bool) -> None:
    try:
        r = get_from_leader(f"/api/workers/{worker}/model")
        r.raise_for_status()
    except HTTPErrorStatus:
        raise click.ClickException(summarize_error_response(r))
    except HTTPException:
        raise click.ClickException("Not able to connect to leader's backend.")

    data = r.json()
    if json_output:
        click.echo(dumps({"model_name": data["model_name"], "model_version": data["model_version"]}).decode())
    else:
        click.echo(
            data.get("display_name") or format_model_assignment(data["model_name"], data["model_version"])
        )


@worker_model.command(name="set", short_help="update a worker's model")
@click.argument("worker")
@click.argument("model_name")
@click.argument("model_version")
def set_worker_model(worker: pt.Unit, model_name: str, model_version: str) -> None:
    try:
        r = put_into_leader(
            f"/api/workers/{worker}/model",
            json={"model_name": model_name, "model_version": model_version},
        )
        r.raise_for_status()
    except HTTPErrorStatus:
        if r.status_code >= 500:
            click.echo("Server error. Could not complete. See UI logs.")
        else:
            click.echo("Not valid data. Check model name or version.")
        raise click.Abort()
    except HTTPException:
        click.echo("Not able to connect to leader's backend.")
        raise click.Abort()
    else:
        click.echo(f"Updated {worker} to {model_name} v{model_version}.")


@click.command(
    name="discover",
    short_help="discover all pioreactor workers on the network",
)
@click.option(
    "-t",
    "--terminate",
    is_flag=True,
    help="Terminate after dumping a more or less complete list",
)
def discover_workers(terminate: bool) -> None:
    from pioreactor.utils.networking import discover_workers_on_network

    for worker in discover_workers_on_network(terminate):
        click.echo(f"{worker.hostname}\t{worker.ipv4_address}")


@click.command(name="status", short_help="report information on the cluster")
def cluster_status() -> None:
    import socket

    def get_metadata(hostname: str) -> tuple[str, str, bool, str, str]:
        resolved_address = "localhost"
        # get ip
        if whoami.get_unit_name() == hostname:
            ip = networking.get_ip()
            resolved_address = "localhost"
        else:
            try:
                resolved_address = networking.resolve_to_address(hostname)
                ip = socket.gethostbyname(resolved_address)
            except (OSError, Exception):
                ip = "unknown"
                resolved_address = hostname

        # get state
        result = subscribe(
            f"pioreactor/{hostname}/{whoami.UNIVERSAL_EXPERIMENT}/monitor/$state",
            timeout=1,
            name="CLI",
        )
        if result:
            state = result.payload.decode()
        else:
            state = "unknown"

        # is web API reachable?
        web_ok = False
        try:
            web_resp = get_from(resolved_address, "/unit_api/health", timeout=2)
            web_ok = web_resp.ok
        except HTTPException:
            web_ok = False

        if state == "unknown" and web_ok:
            state = "unknown(mqtt)"

        # get version
        try:
            r = get_from(resolved_address, "/unit_api/versions/app", timeout=2)
            r.raise_for_status()
            app_version = r.json()["version"]
        except HTTPException:
            app_version = "unknown(api)" if web_ok else "unknown"

        # Prefer the unit API health check; ICMP is a fallback for hosts whose webserver is unavailable.
        reachable = web_ok or networking.is_reachable(resolved_address)

        # get experiment
        try:
            r = get_from_leader(f"/api/workers/{hostname}/experiment")
            r.raise_for_status()
            experiment = r.json()["experiment"]
        except HTTPException:
            experiment = ""

        return ip, state, reachable, app_version, experiment

    def display_data_for(worker: dict[str, str]) -> str:
        hostname, is_active = worker["pioreactor_unit"], worker["is_active"]

        ip, state, reachable, version, experiment = get_metadata(hostname)

        state_lower = state.lower()
        if state_lower in ("ready", "init"):
            state_color = "green"
        elif state_lower.startswith("unknown"):
            state_color = "yellow"
        else:
            state_color = "red"
        statef = click.style(f"{state:15s}", fg=state_color, bold=True)
        ipf = f"{ip if (ip is not None) else 'unknown':20s}"

        is_leader_value = "Y" if hostname == leader_hostname else ""
        is_leader_color = "green" if is_leader_value == "Y" else "red"
        is_leaderf = click.style(f"{is_leader_value:15s}", fg=is_leader_color, bold=True)
        hostnamef = f"{hostname:20s}"
        reachable_value = "Y" if reachable else "N"
        reachable_color = "green" if reachable else "red"
        reachablef = click.style(f"{reachable_value:14s}", fg=reachable_color, bold=True)
        versionf = f"{version:15s}"
        is_active_value = "Y" if is_active else "N"
        is_active_color = "green" if is_active else "red"
        is_activef = click.style(f"{is_active_value:15s}", fg=is_active_color, bold=True)
        experimentf = f"{experiment:15s}"

        return f"{hostnamef} {is_leaderf} {ipf} {statef} {is_activef} {reachablef} {versionf} {experimentf}"

    response = get_from_leader("/api/workers")
    try:
        response.raise_for_status()
    except HTTPErrorStatus as error:
        raise click.ClickException(f"Unable to get workers. {summarize_error_response(response)}") from error
    workers = response.json()

    n_workers = len(workers)

    click.secho(
        f"{'Name':20s} {'Is leader?':15s} {'IP address':20s} {'State':15s} {'Active?':15s} {'Reachable?':14s} {'Version':15s} {'Experiment':15s}",
        bold=True,
    )
    if n_workers == 0:
        return

    with ThreadPoolExecutor(max_workers=n_workers) as executor:
        results = executor.map(display_data_for, workers)
        for result in results:
            click.echo(result)

    return
