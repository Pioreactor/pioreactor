# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sys
import time
from functools import cache
from typing import Any
from typing import TYPE_CHECKING

from pioreactor.exc import NoModelAssignedError
from pioreactor.exc import NotAssignedAnExperimentError
from pioreactor.exc import NoWorkerFoundError
from pioreactor.exc import UnknownModelAssignedError

if TYPE_CHECKING:
    from pioreactor import types as pt
    from pioreactor.structs import Model


UNIVERSAL_IDENTIFIER = "$broadcast"
UNIVERSAL_EXPERIMENT = "$experiment"
NO_EXPERIMENT = "$no_experiment_present"


def get_testing_experiment_name() -> "pt.Experiment":
    try:
        exp = get_assigned_experiment_name(get_unit_name())
        return f"_testing_{exp}"
    except NotAssignedAnExperimentError:
        return f"_testing_{NO_EXPERIMENT}"


def get_assigned_experiment_name(unit_name: "pt.Unit") -> "pt.Experiment":
    return _get_assigned_experiment_name(unit_name)


def _get_assigned_experiment_name(unit_name: "pt.Unit") -> "pt.Experiment":

    if os.environ.get("EXPERIMENT") is not None:
        return os.environ["EXPERIMENT"]
    elif is_testing_env():
        return "_testing_experiment"

    # Lazy imports avoid the config -> whoami cycle. Only this unit's own
    # assignment is replicated. Profile checks for other units stay live.
    from pioreactor.config import uses_local_mqtt_bridge

    if unit_name == get_unit_name() and uses_local_mqtt_bridge():
        from pioreactor.cluster_membership import standalone_config_path
        from pioreactor.experiment_assignments import local_experiment

        if standalone_config_path().exists():
            return local_experiment(unit_name)

    return get_assigned_experiment_name_from_leader(unit_name)


def get_assigned_experiment_name_from_leader(unit_name: "pt.Unit") -> "pt.Experiment":
    """
    Always asks the leader, ignoring this process's EXPERIMENT env.
    Use for checks about another unit's live membership.
    """
    return get_assignment_from_leader(unit_name)["experiment"]


def get_assignment_from_leader(unit_name: "pt.Unit") -> dict[str, Any]:
    """Return the unit's live `experiment`, and the leader's mirror of its `is_active`, in one request."""
    from pioreactor.pubsub import get_from_leader
    from pioreactor.config import leader_address
    from pioreactor.mureq import HTTPErrorStatus
    from pioreactor.mureq import HTTPException

    retries = 6

    for attempt in range(retries):
        try:
            result = get_from_leader(f"/api/workers/{unit_name}/experiment")
            result.raise_for_status()
            return result.json()
        except HTTPErrorStatus as e:
            if e.status_code == 401:
                # auth error, something is wrong
                raise HTTPException(
                    f"Error in authentication to UI. Check http://{leader_address} and config.ini for api_key."
                )
            elif e.status_code == 404:
                data = result.json()
                raise NotAssignedAnExperimentError(data["error"])
        except HTTPException:
            raise HTTPException(
                f"Not able to access experiments in UI. Check http://{leader_address} is online and check network."
            )
        except Exception:
            # some other error? Keep trying
            pass
        if attempt < retries - 1:
            time.sleep(0.5 * attempt)
    else:
        raise ConnectionError(
            f"Not able to access experiments in UI. Check http://{leader_address}/api/experiments."
        )


def is_active(unit_name: "pt.Unit") -> bool:
    return _is_active(unit_name)


def _is_active(unit_name: "pt.Unit") -> bool:
    if unit_name == get_unit_name():
        # Lazy import avoids the config/utils -> whoami import cycle.
        from pioreactor.unit_active import is_locally_active

        # Each unit owns whether it's active. Reads never write.
        return is_locally_active()
    elif is_testing_env():
        return True

    # The leader mirrors each unit's value.
    from pioreactor.pubsub import get_from_leader
    from pioreactor.mureq import HTTPErrorStatus
    from pioreactor.mureq import HTTPException

    try:
        result = get_from_leader(f"/api/workers/{unit_name}")
        result.raise_for_status()
        data = result.json()
        return bool(data["is_active"])
    except HTTPErrorStatus as e:
        if e.status_code == 404:
            raise NoWorkerFoundError(f"Worker {unit_name} is not present in leader's inventory")
        else:
            raise e
    except HTTPException as e:
        raise e


def is_testing_env() -> bool:
    return ("pytest" in sys.modules) or (os.environ.get("TESTING", "") == "1")


def get_hostname() -> str:
    import socket

    if os.environ.get("HOSTNAME"):
        return os.environ["HOSTNAME"]
    elif is_testing_env():
        from pioreactor.config import leader_hostname

        return leader_hostname
    else:
        return socket.gethostname()


def get_unit_name() -> "pt.Unit":
    hostname = get_hostname()

    if hostname == "raspberrypi":
        raise ValueError("Did you forget to set the hostname?")
    else:
        return hostname


@cache
def am_I_leader() -> bool:
    if is_testing_env():
        return True

    from pioreactor.config import leader_hostname

    return get_unit_name() == leader_hostname


@cache
def am_I_a_worker() -> bool:
    if is_testing_env():
        return True

    from pioreactor.pubsub import get_from_leader
    from pioreactor.mureq import HTTPErrorStatus

    try:
        result = get_from_leader(f"/api/workers/{get_unit_name()}")
        result.raise_for_status()
        return True
    except HTTPErrorStatus as e:
        if e.status_code == 404:
            return False
        else:
            raise e


def get_pioreactor_model(unit_name: pt.Unit | None = None) -> Model:
    """
    Return the Pioreactor model for a specific unit. Defaults to the local unit.
    """
    from pioreactor.models import get_registered_models

    target_unit_name = unit_name or get_unit_name()

    name, version = _get_pioreactor_model_name_and_version(target_unit_name)

    if name is None or version is None:
        raise NoModelAssignedError(
            f"No Pioreactor model assigned to {target_unit_name}. Assign one from the leader's Inventory page, or run `pio model set <name> <version>` on {target_unit_name}."
        )

    try:
        return get_registered_models()[(name, version)]
    except KeyError:
        raise UnknownModelAssignedError(f"Unknown Pioreactor model {name} v{version}.")


def _get_pioreactor_model_name_and_version(unit_name: "pt.Unit") -> tuple[str | None, str | None]:
    if unit_name != get_unit_name():
        # The leader mirrors each unit's model.
        return _get_pioreactor_model_name_and_version_from_leader(unit_name)

    # Lazy import avoids the config/utils -> whoami import cycle.
    from pioreactor.unit_model import get_local_model

    # Each unit owns its model, saved when it joins a cluster or its model is set. Reads never write.
    if (local := get_local_model()) is not None:
        return local

    # Development and CI environments set the model in the environment.
    return os.environ.get("MODEL_NAME") or None, os.environ.get("MODEL_VERSION") or None


def _get_pioreactor_model_name_and_version_from_leader(
    unit_name: "pt.Unit",
) -> tuple[str | None, str | None]:
    from pioreactor.pubsub import get_from_leader
    from pioreactor.mureq import HTTPErrorStatus

    try:
        result = get_from_leader(f"/api/workers/{unit_name}")
        result.raise_for_status()
    except HTTPErrorStatus as e:
        if e.status_code == 404:
            raise NoWorkerFoundError(f"Worker {unit_name} is not found or not assigned a model.")
        raise

    data = result.json()
    return data["model_name"], data["model_version"]


@cache
def get_image_git_hash() -> str:
    try:
        with open("/home/pioreactor/.pioreactor/.image_info") as f:
            return f.read().strip().split("=")[1]
    except OSError:  # catch FileNotFoundError, PermissionError, and other file-related exceptions
        return "<Failed to fetch>"


@cache
def check_firstboot_successful() -> bool:
    if is_testing_env():
        return True
    return not os.path.isfile("/usr/local/bin/firstboot.sh")
