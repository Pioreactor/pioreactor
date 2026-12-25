# -*- coding: utf-8 -*-
"""Unit-local pump installations. Only the registry assigns identity and roles."""
import re
from typing import Literal
from uuid import uuid4

import msgspec
from pioreactor import config as cfg
from pioreactor.utils import cache
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_persistent_storage

type Role = Literal["media", "alt_media", "waste"]

ROLES: tuple[Role, ...] = ("media", "alt_media", "waste")
REQUIRED_ROLES = {
    "chemostat": ("media", "waste"),
    "turbidostat": ("media", "waste"),
    "fed_batch": ("media",),
    "pid_morbidostat": ROLES,
}


class Pump(msgspec.Struct, forbid_unknown_fields=True):
    id: str
    name: str
    port: str
    tracking: Literal["inflow", "outflow", "untracked"]
    role: Role | None = None
    model: Literal["peristaltic-v1.0"] = "peristaltic-v1.0"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,63}", self.name) or self.name != self.name.strip():
            raise ValueError("Use a name of 1–64 characters starting with a letter or number.")
        if self.role and self.tracking != ("outflow" if self.role == "waste" else "inflow"):
            raise ValueError("The automation role is incompatible with volume tracking.")

    @property
    def assignment(self) -> str:
        return self.role or f"pump:{self.name}"


def _read(storage: cache) -> list[Pump] | None:
    # Missing means pre-upgrade. An empty list is a deliberate choice of zero pumps.
    value = storage.getjson("installed")
    return None if value is None else msgspec.convert(value, type=list[Pump])


def read_registry() -> list[Pump] | None:
    with local_persistent_storage("pumps") as storage:
        return _read(storage)


def configured_pumps() -> list[Pump] | None:
    """Only pre-migration units with legacy PWM assignments need the old controls."""
    pumps = read_registry()
    if pumps is None and len(missing_roles(ROLES)) == len(ROLES):
        return []
    return pumps


def installed() -> list[Pump]:
    return read_registry() or []


def device_label(device: str) -> str:
    """Return a unit-local display label without exposing a pump storage key."""
    if device not in ("media_pump", "alt_media_pump", "waste_pump") and not device.startswith("pump_"):
        return device
    for pump in installed():
        if pump.id == device:
            return pump.name
    return "Removed pump" if re.fullmatch(r"pump_[0-9a-f]{32}", device) else device


def for_device(pumps: list[Pump], device: str) -> Pump | None:
    return next((p for p in pumps if p.role and device == p.role + "_pump"), None)


def missing_roles(roles: tuple[str, ...]) -> list[str]:
    pumps = read_registry()
    if pumps is None:
        return [r for r in roles if not cfg.config.get("PWM_reverse", r, fallback="")]
    return [r for r in roles if not any(p.role == r for p in pumps)]


def read_pwm() -> dict[str, str]:
    local = cfg.resolve_local_config_path()
    config = cfg.build_config(
        cfg.resolve_global_config_path().read_text(), local.read_text() if local.exists() else ""
    )
    return dict(config["PWM"]) if "PWM" in config else {}


def apply_pump_assignments(config: cfg.ConfigParserMod) -> None:
    """Project the installed pumps into a fresh runtime config, never a file being validated."""
    pumps = read_registry()
    if pumps is None:
        return
    pwm = dict(config["PWM"]) if "PWM" in config else {}
    for port, load in pwm.items():
        if load in ROLES:
            pwm[port] = ""
    for pump in pumps:
        if not pwm.get(pump.port):
            pwm[pump.port] = pump.assignment
    config["PWM"] = pwm
    config["PWM_reverse"] = config.invert_section("PWM")


def available_ports(pwm: dict[str, str]) -> list[str]:
    from pioreactor.hardware import get_pwm_to_pin_map

    return sorted(port for port in get_pwm_to_pin_map() if not pwm.get(port) or pwm[port] in ROLES)


def inventory() -> dict:
    from pioreactor.version import get_hardware_version

    pumps = read_registry() or []
    pwm = read_pwm()
    hardware = get_hardware_version()
    ports = [port for port in available_ports(pwm) if all(p.port != port for p in pumps)]
    return dict(
        pumps=msgspec.to_builtins(pumps),
        ports=ports,
        hat=".".join(map(str, hardware[:2])) if hardware else None,
    )


def legacy_pumps(pwm: dict[str, str]) -> list[Pump]:
    # A role assigned to several ports ran on the last one, as PWM_reverse keeps one port per role.
    ports = {load: port for port, load in pwm.items()}
    pumps = [
        Pump(
            # The existing device key becomes an immutable installation ID, even after role changes.
            id=role + "_pump",
            name=role,
            port=ports[role],
            role=role,
            tracking="outflow" if role == "waste" else "inflow",
        )
        for role in ROLES
        if role in ports
    ]
    return sorted(pumps, key=lambda p: p.port)


def validate_ports(pwm: dict[str, str], pumps: list[Pump]) -> None:
    """Legacy role assignments are superseded by the registry. Other loads still own their ports."""
    for pump in pumps:
        load = pwm.get(pump.port)
        if load and load not in ROLES:
            raise ValueError(
                f"PWM port {pump.port} belongs to pump `{pump.name}`. Change it in Inventory first."
            )


def change_installation(
    pumps: list[Pump], ports: list[str], action: str, pump_id: str, values: dict
) -> list[Pump]:
    if action not in ("add", "edit", "remove"):
        raise ValueError("Unknown pump operation.")
    if any(
        is_pio_job_running(["dosing_automation", "add_media", "add_alt_media", "remove_waste", "run_pump"])
    ):
        raise ValueError("Stop dosing and pump jobs before changing pumps.")
    current = next((p for p in pumps if p.id == pump_id), None)
    if action == "add":
        if pump_id:
            raise ValueError("A new pump cannot reuse an existing ID.")
        data = {"id": "pump_" + uuid4().hex}
    elif current is None:
        raise ValueError("Unknown pump.")
    else:
        data = msgspec.to_builtins(current)
    others = [p for p in pumps if p is not current]
    if action == "remove":
        return others
    if values.keys() - {"name", "role", "tracking", "port", "model"}:
        raise ValueError("Unknown pump field.")
    candidate = msgspec.convert(data | values, type=Pump)
    if any(p.name.casefold() == candidate.name.casefold() for p in others):
        raise ValueError("This pump name is already in use.")
    if candidate.role and any(p.role == candidate.role for p in others):
        raise ValueError("This role is already in use.")
    if any(p.port == candidate.port for p in others) or (
        (not current or candidate.port != current.port) and candidate.port not in ports
    ):
        raise ValueError("This PWM port is unavailable.")
    return sorted([*others, candidate], key=lambda p: p.port)


def update_registry(action: str, pump_id: str = "", values: dict | None = None) -> None:
    pwm = read_pwm()
    ports = available_ports(pwm) if action in ("add", "edit") else []
    with local_persistent_storage("pumps") as storage, storage.transaction():
        old = _read(storage)
        if old is not None and action == "migrate":
            return
        if old is None:
            old = legacy_pumps(pwm)
            imported = old
        else:
            imported = []
        pumps = old if action == "migrate" else change_installation(old, ports, action, pump_id, values or {})
        validate_ports(pwm, pumps)
        storage["installed"] = msgspec.json.encode(pumps)

    for pump in imported:
        if pump in pumps:
            warn_about_import(pump, pwm)

    if action == "remove":
        with local_persistent_storage("active_calibrations") as active:
            active.pop(pump_id, None)


def warn_about_import(pump: Pump, pwm: dict[str, str]) -> None:
    from pioreactor.calibrations import load_active_calibration
    from pioreactor.logging import create_logger
    from pioreactor.structs import SimplePeristalticPumpCalibration
    from pioreactor.whoami import UNIVERSAL_EXPERIMENT

    logger = create_logger("pumps", experiment=UNIVERSAL_EXPERIMENT)

    unused_ports = [port for port, load in pwm.items() if load == pump.role and port != pump.port]
    if unused_ports:
        logger.warning(
            f"`{pump.name}` was assigned to several PWM ports. Imported it on port {pump.port}, the one in use, "
            f"and ignored port {', '.join(unused_ports)}. Check the connection in Inventory."
        )

    try:
        active = load_active_calibration(pump.id)
    except (OSError, ValueError):
        # Missing or unreadable. The pump is already imported, so this must not fail the software update.
        active = None
    if (
        not isinstance(active, SimplePeristalticPumpCalibration)
        or active.calibration_name == "__default_pump_calibration"
    ):
        logger.warning(
            f"Imported pump `{pump.name}` on PWM port {pump.port} without a usable active calibration. "
            "Check the connection and calibrate the pump in Inventory, or remove it if unused."
        )
