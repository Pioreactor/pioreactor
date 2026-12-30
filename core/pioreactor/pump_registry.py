# -*- coding: utf-8 -*-
"""Unit-local pump installations. Only the registry assigns identity and roles."""
import re
from collections.abc import Sequence
from typing import ClassVar
from typing import Literal
from uuid import uuid4

import msgspec
from pioreactor import config as cfg
from pioreactor import hardware
from pioreactor.utils import cache
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_persistent_storage

type Role = Literal["media", "alt_media", "waste"]

ROLES: tuple[Role, ...] = ("media", "alt_media", "waste")
GENERIC_PWM_MODEL = "generic-pwm"
AERATION_MODEL = "aeration-pump-v1.0"
PUMP_LOADS = (*ROLES, "air_bubbler")


class Pump(msgspec.Struct, tag="peristaltic-v1.0", tag_field="model", forbid_unknown_fields=True):
    id: str
    name: str
    port: str
    tracking: Literal["inflow", "outflow", "untracked"]
    role: Role | None = None
    model: ClassVar[str] = "peristaltic-v1.0"

    def __post_init__(self) -> None:
        # The same name must work unquoted in commands, profile expressions and calibrations.
        if not re.fullmatch(r"[a-z0-9][a-z0-9_]{0,63}", self.name):
            raise ValueError(
                "Use 1–64 lowercase letters, numbers and underscores, starting with a letter or number."
            )
        if self.name in ROLES and self.name != self.role:
            raise ValueError(f"The name `{self.name}` requires the `{self.name}` automation role.")
        if self.role and self.tracking != ("outflow" if self.role == "waste" else "inflow"):
            raise ValueError("The automation role is incompatible with volume tracking.")

    @property
    def device_label(self) -> str:
        return f"{self.name} (pump)"

    @property
    def selector(self) -> str:
        return f"pump:{self.name}"

    @property
    def assignment(self) -> str:
        return self.role or self.selector


class GenericPWMPump(Pump, tag=GENERIC_PWM_MODEL):
    model: ClassVar[str] = GENERIC_PWM_MODEL


class AerationPump(msgspec.Struct, tag=AERATION_MODEL, tag_field="model", forbid_unknown_fields=True):
    id: str
    port: str
    model: ClassVar[str] = AERATION_MODEL
    name: ClassVar[str] = "Aeration"
    assignment: ClassVar[str] = "air_bubbler"


type Installation = Pump | GenericPWMPump | AerationPump


def _read(storage: cache) -> list[Installation]:
    return msgspec.convert(storage.getjson("installed") or [], type=list[Installation])


def installed() -> list[Installation]:
    """This unit's pumps. A unit without a registry has none."""
    with local_persistent_storage("pumps") as storage:
        return _read(storage)


def dosing_pumps() -> list[Pump]:
    return [p for p in installed() if isinstance(p, Pump)]


def device_label(device: str, *, cli: bool = False) -> str:
    """Return a unit-local display label without exposing a pump storage key."""
    return calibration_device_info(device, cli=cli)[0]


def calibration_device_info(device: str, *, cli: bool = False) -> tuple[str, bool]:
    """Return the calibration label and whether its pump has been removed."""
    if device not in ("media_pump", "alt_media_pump", "waste_pump") and not device.startswith("pump_"):
        return device, False
    with local_persistent_storage("pumps") as storage:
        for pump in _read(storage):
            if isinstance(pump, Pump) and pump.id == device:
                return (pump.selector if cli else pump.device_label), False
        name = storage.get(f"removed:{device}")
    if name:
        return f"{name} (removed pump)", True
    if re.fullmatch(r"pump_[0-9a-f]{32}", device):
        return "Removed pump", True
    return device, False


def for_device(pumps: list[Pump], device: str) -> Pump | None:
    return next((p for p in pumps if p.role and device == p.role + "_pump"), None)


def missing_roles(roles: tuple[str, ...]) -> list[str]:
    pumps = dosing_pumps()
    return [r for r in roles if not any(p.role == r for p in pumps)]


def read_pwm() -> dict[str, str]:
    local = cfg.resolve_local_config_path()
    config = cfg.build_config(
        cfg.resolve_global_config_path().read_text(), local.read_text() if local.exists() else ""
    )
    return dict(config["PWM"]) if "PWM" in config else {}


def apply_pump_assignments(config: cfg.ConfigParserMod) -> None:
    """Project the installed pumps into a fresh runtime config, never a file being validated."""
    pwm = dict(config["PWM"]) if "PWM" in config else {}
    for port, load in pwm.items():
        if load in PUMP_LOADS:
            pwm[port] = ""
    for pump in installed():
        if not pwm.get(pump.port):
            pwm[pump.port] = pump.assignment
    config["PWM"] = pwm
    config["PWM_reverse"] = config.invert_section("PWM")


def available_ports(pwm: dict[str, str]) -> list[str]:
    heater = hardware.get_heater_pwm_channel()
    return sorted(
        port
        for port in hardware.get_pwm_to_pin_map()
        if port != heater and (not pwm.get(port) or pwm[port] in PUMP_LOADS)
    )


def has_usable_calibration(pump: Pump) -> bool:
    from pioreactor.calibrations import load_active_calibration
    from pioreactor.structs import SimplePeristalticPumpCalibration

    try:
        active = load_active_calibration(pump.id)
    except (OSError, ValueError):
        # An unreadable calibration must not block inventory or migration.
        return False
    return (
        isinstance(active, SimplePeristalticPumpCalibration)
        and active.calibration_name != "__default_pump_calibration"
    )


def inventory() -> dict:
    from pioreactor.version import get_hardware_version

    pumps = installed()
    pwm = read_pwm()
    hat = get_hardware_version()
    ports = [port for port in available_ports(pwm) if all(p.port != port for p in pumps)]
    entries = []
    for pump in pumps:
        entry = msgspec.to_builtins(pump) | {"name": pump.name}
        if isinstance(pump, Pump):
            entry["has_active_calibration"] = has_usable_calibration(pump)
        entries.append(entry)
    return dict(
        pumps=entries,
        ports=ports,
        hat=".".join(map(str, hat[:2])) if hat else None,
    )


def validate_ports(pwm: dict[str, str], pumps: list[Installation]) -> None:
    """Legacy pump assignments are superseded by the registry. Other loads still own their ports."""
    for pump in pumps:
        if pump.port == hardware.get_heater_pwm_channel():
            raise ValueError(
                f"PWM port {pump.port} is reserved for the heater. Move pump `{pump.name}` in Inventory."
            )
        load = pwm.get(pump.port)
        if load and load not in PUMP_LOADS:
            raise ValueError(
                f"PWM port {pump.port} belongs to pump `{pump.name}`. Change it in Inventory first."
            )


def running_pump_jobs(pumps: Sequence[Installation]) -> list[str]:
    """Calibration and registry edits both require exclusive access to liquid pumps."""
    jobs = ["dosing_automation", "add_media", "add_alt_media", "remove_waste", "pump"]
    jobs.extend(p.selector for p in pumps if isinstance(p, Pump) and p.role is None)
    return [job for job, running in zip(jobs, is_pio_job_running(jobs)) if running]


def change_installation(
    pumps: list[Installation], ports: list[str], action: str, pump_id: str, values: dict
) -> list[Installation]:
    if action not in ("add", "edit", "remove"):
        raise ValueError("Unknown pump operation.")
    current = next((p for p in pumps if p.id == pump_id), None)
    # Editing a pump onto another pump's port swaps the two, so each keeps its identity and calibration.
    displaced = next(
        (p for p in pumps if action == "edit" and p is not current and p.port == values.get("port")), None
    )
    aeration = isinstance(current, AerationPump) if current else values.get("model") == AERATION_MODEL
    if (aeration or isinstance(displaced, AerationPump)) and any(
        is_pio_job_running(["air_bubbler", "air_bubbler_continuous"])
    ):
        raise ValueError("Stop aeration before changing the aeration pump.")
    if (not aeration or isinstance(displaced, Pump)) and running_pump_jobs(pumps):
        raise ValueError("Stop dosing and pump jobs before changing pumps.")
    if action == "add":
        if pump_id:
            raise ValueError("A new pump cannot reuse an existing ID.")
        data = {"id": "pump_" + uuid4().hex, "model": Pump.model}
    elif current is None:
        raise ValueError("Unknown pump.")
    else:
        data = msgspec.to_builtins(current)
    others = [p for p in pumps if p is not current]
    if action == "remove":
        return others
    if values.keys() - {"name", "role", "tracking", "port", "model"}:
        raise ValueError("Unknown pump field.")
    if current and "model" in values and values["model"] != data["model"]:
        raise ValueError("Remove the pump before changing its model.")
    candidate = msgspec.convert(data | values, type=Installation)
    if isinstance(candidate, AerationPump) and any(isinstance(p, AerationPump) for p in others):
        raise ValueError("An aeration pump is already installed.")
    if any(p.name == candidate.name for p in others):
        raise ValueError("This pump name is already in use.")
    if (
        isinstance(candidate, Pump)
        and candidate.role
        and any(isinstance(p, Pump) and p.role == candidate.role for p in others)
    ):
        raise ValueError("This role is already in use.")
    if current and displaced:
        others = [msgspec.structs.replace(p, port=current.port) if p is displaced else p for p in others]
    if (
        candidate.port not in ports
        or (current and displaced and current.port not in ports)
        or any(p.port == candidate.port for p in others)
    ):
        raise ValueError("This PWM port is unavailable.")
    return sorted([*others, candidate], key=lambda p: p.port)


def update_registry(action: str, pump_id: str = "", values: dict | None = None) -> None:
    pwm = read_pwm()
    ports = available_ports(pwm) if action in ("add", "edit") else []
    with local_persistent_storage("pumps") as storage, storage.transaction():
        previous = _read(storage)
        pumps = change_installation(previous, ports, action, pump_id, values or {})
        if action == "remove":
            removed = next(p for p in previous if p.id == pump_id)
            if isinstance(removed, Pump):
                storage[f"removed:{pump_id}"] = removed.name
        else:
            validate_ports(pwm, pumps)
        storage["installed"] = msgspec.json.encode(pumps)

    if action == "remove":
        with local_persistent_storage("active_calibrations") as active:
            active.pop(pump_id, None)
