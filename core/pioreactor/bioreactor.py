# -*- coding: utf-8 -*-
from __future__ import annotations

import math
import typing as t
from datetime import datetime
from time import monotonic

from msgspec.json import decode
from msgspec.json import encode
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.config import config
from pioreactor.pubsub import Client
from pioreactor.pubsub import publish as mqtt_publish
from pioreactor.pubsub import QOS
from pioreactor.utils import clamp
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_pioreactor_model


_MISSING: t.Final = object()

_BIOREACTOR_VARIABLES: dict[str, structs.BioreactorVariableDefinition] = {
    "current_volume_ml": structs.BioreactorVariableDefinition(
        key="current_volume_ml",
        minimum=0.0,
        maximum=None,
        default_config_key="initial_volume_ml",
        default_value=14.0,
    ),
    "efflux_tube_volume_ml": structs.BioreactorVariableDefinition(
        key="efflux_tube_volume_ml",
        minimum=0.0,
        maximum=None,
        default_config_key="efflux_tube_volume_ml",
        default_value=14.0,
    ),
    "alt_media_fraction": structs.BioreactorVariableDefinition(
        key="alt_media_fraction",
        minimum=0.0,
        maximum=1.0,
        default_config_key="initial_alt_media_fraction",
        default_value=0.0,
    ),
    "cumulative_media_added_ml": structs.BioreactorVariableDefinition(
        key="cumulative_media_added_ml",
        minimum=0.0,
        maximum=None,
        default_config_key="initial_cumulative_media_added_ml",
        default_value=0.0,
        cap_at_model_capacity=False,
    ),
    "cumulative_alt_media_added_ml": structs.BioreactorVariableDefinition(
        key="cumulative_alt_media_added_ml",
        minimum=0.0,
        maximum=None,
        default_config_key="initial_cumulative_alt_media_added_ml",
        default_value=0.0,
        cap_at_model_capacity=False,
    ),
    "cumulative_waste_removed_ml": structs.BioreactorVariableDefinition(
        key="cumulative_waste_removed_ml",
        minimum=0.0,
        maximum=None,
        default_config_key="initial_cumulative_waste_removed_ml",
        default_value=0.0,
        cap_at_model_capacity=False,
    ),
}


def _get_bioreactor_variable_definition(variable_name: str) -> structs.BioreactorVariableDefinition:
    return _BIOREACTOR_VARIABLES[variable_name]


def get_bioreactor_variable_definitions() -> dict[str, structs.BioreactorVariableDefinition]:
    return _BIOREACTOR_VARIABLES.copy()


def get_default_bioreactor_value(
    variable_name: str, *, validate_against_model_capacity: bool = True
) -> float:
    metadata = _get_bioreactor_variable_definition(variable_name)
    resolved_default = config.getfloat(
        "bioreactor",
        metadata.default_config_key,
        fallback=metadata.default_value,
    )
    return validate_bioreactor_value(
        variable_name,
        resolved_default,
        validate_against_model_capacity=validate_against_model_capacity,
    )


def validate_bioreactor_value(
    variable_name: str, value: object, *, validate_against_model_capacity: bool = True
) -> float:
    metadata = _get_bioreactor_variable_definition(variable_name)

    if isinstance(value, bool):
        raise ValueError(f"Invalid value for bioreactor variable `{variable_name}`.")
    try:
        parsed = _coerce_to_float(value)
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError(f"Invalid value for bioreactor variable `{variable_name}`.") from e
    # NaN passes range checks but becomes NULL in SQLite and JSON.
    if not math.isfinite(parsed):
        raise ValueError(f"Value for bioreactor variable `{variable_name}` must be finite.")

    minimum = metadata.minimum
    maximum = metadata.maximum
    if metadata.cap_at_model_capacity and validate_against_model_capacity:
        model_capacity = get_pioreactor_model().reactor_capacity_ml
        maximum = model_capacity if maximum is None else min(model_capacity, maximum)

    if parsed < minimum:
        raise ValueError(f"Value for bioreactor variable `{variable_name}` must be >= {minimum}.")

    if maximum is not None and parsed > maximum:
        raise ValueError(f"Value for bioreactor variable `{variable_name}` must be <= {maximum}.")

    return round(parsed, 4)


def _read_bioreactor_value(cache: t.Any, experiment: pt.Experiment, variable_name: str) -> float:
    stored_value = cache.get((experiment, variable_name), _MISSING)
    if stored_value is _MISSING:
        # only resolve (and validate) the default when nothing is stored.
        return get_default_bioreactor_value(variable_name)
    return validate_bioreactor_value(variable_name, stored_value)


def get_bioreactor_value(experiment: pt.Experiment, variable_name: str) -> float:
    with local_persistent_storage("bioreactor") as cache:
        return _read_bioreactor_value(cache, experiment, variable_name)


def get_all_bioreactor_values(experiment: pt.Experiment) -> dict[str, float]:
    with local_persistent_storage("bioreactor") as cache, cache.transaction():
        return {name: _read_bioreactor_value(cache, experiment, name) for name in _BIOREACTOR_VARIABLES}


def set_bioreactor_values(
    experiment: pt.Experiment, values: dict[str, object]
) -> dict[str, tuple[float | None, float]]:
    """Commit one edit before publishing any of it. Return old and new values for the log."""
    updates = {name: validate_bioreactor_value(name, value) for name, value in values.items()}
    changes: dict[str, tuple[float | None, float]] = {}
    with local_persistent_storage("bioreactor") as cache, cache.transaction():
        for name, value in updates.items():
            try:
                previous = _read_bioreactor_value(cache, experiment, name)
            except ValueError:
                # An explicit correction can replace an invalid value saved by an older version.
                previous = None
            cache[(experiment, name)] = value
            changes[name] = previous, value
    return changes


def set_bioreactor_value(experiment: pt.Experiment, variable_name: str, value: object) -> float:
    parsed_value = validate_bioreactor_value(variable_name, value)

    with local_persistent_storage("bioreactor") as cache:
        cache[(experiment, variable_name)] = parsed_value

    return parsed_value


def get_bioreactor_topic(unit: pt.Unit, experiment: pt.Experiment, variable_name: str) -> str:
    return f"pioreactor/{unit}/{experiment}/bioreactor/{variable_name}"


def encode_bioreactor_payload(value: float, timestamp: datetime) -> bytes:
    return encode(structs.BioreactorValue(timestamp=timestamp, value=value))


def decode_bioreactor_payload(variable_name: str, payload: pt.MQTTMessagePayload) -> float:
    return validate_bioreactor_value(variable_name, decode(payload, type=structs.BioreactorValue).value)


def publish_bioreactor_value(
    mqtt_client: Client,
    unit: pt.Unit,
    experiment: pt.Experiment,
    variable_name: str,
    value: object,
) -> float:
    parsed_value = validate_bioreactor_value(variable_name, value)
    msg_info = mqtt_client.publish(
        get_bioreactor_topic(unit, experiment, variable_name),
        encode_bioreactor_payload(parsed_value, current_utc_datetime()),
        qos=QOS.EXACTLY_ONCE,
        retain=True,
    )
    msg_info.wait_for_publish(timeout=10)
    return parsed_value


def set_and_publish_bioreactor_value(
    mqtt_client: Client,
    unit: pt.Unit,
    experiment: pt.Experiment,
    variable_name: str,
    value: object,
) -> float:
    parsed_value = set_bioreactor_value(experiment, variable_name, value)
    publish_bioreactor_value(mqtt_client, unit, experiment, variable_name, parsed_value)
    return parsed_value


def calculate_updated_current_volume(
    dosing_event: structs.DosingEvent,
    current_volume_ml: float,
    efflux_tube_volume_ml: float,
    capacity_ml: float,
) -> float:
    """
    Project the vial volume after a dosing event.

    Current invariant: `remove_waste` lowers the projected volume only to the
    efflux-tube level, never below it. Once the estimated volume is at or below
    `efflux_tube_volume_ml`, additional `remove_waste` events do not reduce it.
    """
    volume, event = float(dosing_event.volume_change), dosing_event.event

    if event == "add_alt_media" or event.startswith("add_"):
        # Liquid beyond the vial's capacity spills over, so cap rather than reject: rejecting would
        # drop the whole event, and downstream overfill safety checks would never see it.
        vol = min(max(current_volume_ml + volume, 0.0), capacity_ml)

    elif event == "remove_pump":
        vol = max(0.0, current_volume_ml - volume)
    elif event == "remove_waste":
        # Waste removal is modeled as draining toward the passive overflow / efflux
        # height, not as pulling the reactor arbitrarily lower than that level.
        if current_volume_ml <= efflux_tube_volume_ml:
            vol = max(current_volume_ml, 0.0)
        else:
            vol = max(current_volume_ml - volume, efflux_tube_volume_ml, 0.0)
    else:
        raise ValueError(f"Unknown dosing event type `{event}`.")

    return validate_bioreactor_value("current_volume_ml", vol)


def calculate_updated_alt_media_fraction(
    dosing_event: structs.DosingEvent,
    current_alt_media_fraction: float,
    current_volume_ml: float,
) -> float:
    volume, event = float(dosing_event.volume_change), dosing_event.event

    if event == "add_media":
        frac = _calculate_alt_media_fraction_after_addition(
            current_alt_media_fraction,
            media_delta=volume,
            alt_media_delta=0.0,
            current_volume_ml=current_volume_ml,
        )

    elif event == "add_alt_media":
        frac = _calculate_alt_media_fraction_after_addition(
            current_alt_media_fraction,
            media_delta=0.0,
            alt_media_delta=volume,
            current_volume_ml=current_volume_ml,
        )

    elif event == "remove_waste":
        frac = current_alt_media_fraction

    else:
        frac = current_alt_media_fraction

    return validate_bioreactor_value("alt_media_fraction", frac)


def calculate_updated_cumulative_volume(
    variable_name: str,
    dosing_event: structs.DosingEvent,
    current_cumulative_volume_ml: float,
) -> float:
    volume, event = float(dosing_event.volume_change), dosing_event.event

    if variable_name == "cumulative_media_added_ml" and event == "add_media":
        updated = current_cumulative_volume_ml + volume
    elif variable_name == "cumulative_alt_media_added_ml" and event == "add_alt_media":
        updated = current_cumulative_volume_ml + volume
    elif variable_name == "cumulative_waste_removed_ml" and event == "remove_waste":
        updated = current_cumulative_volume_ml + volume
    else:
        updated = current_cumulative_volume_ml

    return validate_bioreactor_value(variable_name, max(updated, 0.0))


def apply_dosing_event_to_bioreactor(
    unit: pt.Unit,
    experiment: pt.Experiment,
    dosing_event: structs.DosingEvent,
    mqtt_client: Client | None = None,
) -> dict[str, float]:
    capacity_ml = get_pioreactor_model().reactor_capacity_ml

    with local_persistent_storage("bioreactor") as cache, cache.transaction():
        current_state = {
            variable_name: _read_bioreactor_value(cache, experiment, variable_name)
            for variable_name in _BIOREACTOR_VARIABLES
        }

        updated_state = {
            "alt_media_fraction": calculate_updated_alt_media_fraction(
                dosing_event,
                current_alt_media_fraction=current_state["alt_media_fraction"],
                current_volume_ml=current_state["current_volume_ml"],
            ),
            "current_volume_ml": calculate_updated_current_volume(
                dosing_event,
                current_volume_ml=current_state["current_volume_ml"],
                efflux_tube_volume_ml=current_state["efflux_tube_volume_ml"],
                capacity_ml=capacity_ml,
            ),
            "cumulative_media_added_ml": calculate_updated_cumulative_volume(
                "cumulative_media_added_ml",
                dosing_event,
                current_state["cumulative_media_added_ml"],
            ),
            "cumulative_alt_media_added_ml": calculate_updated_cumulative_volume(
                "cumulative_alt_media_added_ml",
                dosing_event,
                current_state["cumulative_alt_media_added_ml"],
            ),
            "cumulative_waste_removed_ml": calculate_updated_cumulative_volume(
                "cumulative_waste_removed_ml",
                dosing_event,
                current_state["cumulative_waste_removed_ml"],
            ),
        }

        for variable_name, updated_value in updated_state.items():
            if updated_value != current_state[variable_name]:
                cache[(experiment, variable_name)] = updated_value

    if mqtt_client is None:
        for variable_name, updated_value in updated_state.items():
            mqtt_publish(
                get_bioreactor_topic(unit, experiment, variable_name),
                encode_bioreactor_payload(updated_value, dosing_event.timestamp),
                qos=QOS.EXACTLY_ONCE,
                retain=True,
            )
        return updated_state

    publications = []
    for variable_name, updated_value in updated_state.items():
        topic = get_bioreactor_topic(unit, experiment, variable_name)
        publications.append(
            (
                topic,
                mqtt_client.publish(
                    topic,
                    encode_bioreactor_payload(updated_value, dosing_event.timestamp),
                    qos=QOS.EXACTLY_ONCE,
                    retain=True,
                ),
            )
        )

    deadline = monotonic() + 10.0
    unacknowledged_topics: list[str] = []
    for topic, message_info in publications:
        try:
            message_info.wait_for_publish(timeout=max(deadline - monotonic(), 0.0))
        except (RuntimeError, ValueError):
            unacknowledged_topics.append(topic)
            continue

        if not message_info.is_published():
            unacknowledged_topics.append(topic)

    if unacknowledged_topics:
        raise RuntimeError(
            "Unable to confirm retained bioreactor state publication for: " + ", ".join(unacknowledged_topics)
        )

    return updated_state


def _calculate_alt_media_fraction_after_addition(
    current_alt_media_fraction: float,
    media_delta: float,
    alt_media_delta: float,
    current_volume_ml: float,
) -> float:
    total_addition = media_delta + alt_media_delta
    denominator = current_volume_ml + total_addition
    if denominator <= 0:
        return current_alt_media_fraction

    updated = (current_alt_media_fraction * current_volume_ml + alt_media_delta) / denominator

    tol = 1e-12

    if abs(updated) < tol:
        return 0.0
    if abs(1.0 - updated) < tol:
        return 1.0
    return clamp(0.0, updated, 1.0)


def _coerce_to_float(value: object) -> float:
    if isinstance(value, bytes):
        return float(value.decode("utf-8"))

    if isinstance(value, bytearray):
        return float(bytes(value).decode("utf-8"))

    if isinstance(value, memoryview):
        return float(value.tobytes().decode("utf-8"))

    if isinstance(value, str | int | float):
        return float(value)

    return float(t.cast(t.SupportsFloat, value))
