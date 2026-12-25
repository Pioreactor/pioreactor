# -*- coding: utf-8 -*-
"""Unit-local pump installations. Only the registry assigns identity and roles."""
import fcntl
import re
from pathlib import Path
from typing import Literal
from uuid import uuid4

import msgspec
from pioreactor import config as cfg
from pioreactor.paths import get_dot_pioreactor_path
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_persistent_storage
from pioreactor.utils.files import write_file_atomically

ROLES = ("media", "alt_media", "waste")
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
    role: Literal["media", "alt_media", "waste"] | None = None
    model: Literal["peristaltic-v1.0"] = "peristaltic-v1.0"
    confirmed: bool = True

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,63}", self.name) or self.name != self.name.strip():
            raise ValueError("Use a name of 1–64 characters starting with a letter or number.")
        if self.role and self.tracking != ("outflow" if self.role == "waste" else "inflow"):
            raise ValueError("The automation role is incompatible with volume tracking.")

    @property
    def assignment(self) -> str:
        return (self.role or self.id) if self.confirmed else ""


def registry_path() -> Path:
    return get_dot_pioreactor_path() / "storage" / "pumps.json"


def read_registry() -> list[Pump] | None:
    # An empty registry means the unit has explicitly configured zero pumps.
    try:
        raw = registry_path().read_bytes()
    except FileNotFoundError:
        return None
    return msgspec.json.decode(raw, type=list[Pump])


def configured_pumps() -> list[Pump] | None:
    """Only pre-migration units with legacy PWM assignments need the old controls."""
    pumps = read_registry()
    if pumps is None and len(missing_roles(ROLES)) == len(ROLES):
        return []
    return pumps


def installed() -> list[Pump]:
    return [p for p in read_registry() or [] if p.confirmed]


def for_device(device: str) -> Pump | None:
    return next((p for p in installed() if p.role and device == p.role + "_pump"), None)


def missing_roles(roles: tuple[str, ...]) -> list[str]:
    pumps = read_registry()
    if pumps is None:
        return [r for r in roles if not cfg.config.get("PWM_reverse", r, fallback="")]
    return [r for r in roles if not any(p.confirmed and p.role == r for p in pumps)]


def read_pwm() -> dict[str, str]:
    local = cfg.resolve_local_config_path()
    config = cfg.build_config(
        cfg.resolve_global_config_path().read_text(), local.read_text() if local.exists() else ""
    )
    return dict(config["PWM"]) if "PWM" in config else {}


def available_ports(pwm: dict[str, str]) -> list[str]:
    from pioreactor.hardware import get_pwm_to_pin_map

    return sorted(port for port in get_pwm_to_pin_map() if not pwm.get(port))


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
    from pioreactor.calibrations import load_active_calibration
    from pioreactor.structs import SimplePeristalticPumpCalibration

    pumps: list[Pump] = []
    for port, role in pwm.items():
        if role not in ROLES:
            continue
        if any(p.role == role for p in pumps):
            raise ValueError(f"Multiple PWM ports for {role}. Resolve the duplicate before migration.")
        device = role + "_pump"
        try:
            active = load_active_calibration(device)
        except FileNotFoundError:
            active = None
        # The existing device key becomes an immutable installation ID, even after role changes.
        pumps.append(
            msgspec.convert(
                dict(
                    id=device,
                    name=role,
                    port=port,
                    role=role,
                    tracking="outflow" if role == "waste" else "inflow",
                    confirmed=isinstance(active, SimplePeristalticPumpCalibration)
                    and active.calibration_name != "__default_pump_calibration",
                ),
                type=Pump,
            )
        )
    return pumps


def validate_mirror(pwm: dict[str, str], pumps: list[Pump]) -> None:
    """A pump must never silently take over another peripheral's output."""
    for pump in pumps:
        if pwm.get(pump.port, "") != pump.assignment:
            raise ValueError(f"PWM {pump.port} belongs to pump `{pump.name}`. Change it in Inventory first.")
        if pump.assignment and any(
            value == pump.assignment and key != pump.port for key, value in pwm.items()
        ):
            raise ValueError(f"Multiple PWM ports assigned to `{pump.assignment}`.")


def change_installation(
    pumps: list[Pump], pwm: dict[str, str], action: str, pump_id: str, values: dict
) -> list[Pump]:
    if action not in ("add", "edit", "remove", "confirm"):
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
    candidate = msgspec.convert(data | values | {"confirmed": True}, type=Pump)
    if any(p.name.casefold() == candidate.name.casefold() for p in others):
        raise ValueError("This pump name is already in use.")
    if candidate.role and any(p.role == candidate.role for p in others):
        raise ValueError("This role is already in use.")
    if any(p.port == candidate.port for p in others) or (
        (not current or candidate.port != current.port) and candidate.port not in available_ports(pwm)
    ):
        raise ValueError("This PWM port is unavailable.")
    return sorted([*others, candidate], key=lambda p: p.port)


def update_registry(action: str, pump_id: str = "", values: dict | None = None) -> None:
    path = registry_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read_registry()
        pwm = read_pwm()
        if old is None:
            old = legacy_pumps(pwm)
        elif action != "migrate":
            validate_mirror(pwm, old)
        elif any(
            pwm.get(p.port, "") not in (p.assignment, p.role if not p.confirmed else p.assignment)
            for p in old
        ):
            raise ValueError("Resolve PWM conflicts before retrying pump migration.")
        pumps = old if action == "migrate" else change_installation(old, pwm, action, pump_id, values or {})
        touched = {p.port for p in old + pumps}
        local = cfg.resolve_local_config_path()
        previous = local.read_text() if local.exists() else ""
        text = previous
        assignments = {p.port: p.assignment for p in pumps}
        for port in sorted(touched):
            pwm[port] = assignments.get(port, "")
            text = cfg.replace_or_append_config_entry(text, "PWM", port, pwm[port])
        validate_mirror(pwm, pumps)
        # Persist migration candidates before clearing inherited PWM defaults. On
        # interruption a retry can complete the mirror without losing pending rows.
        if action == "migrate":
            if not path.exists():
                write_file_atomically(path, msgspec.json.encode(pumps), new_file_mode=0o664)
            if text != previous:
                cfg.write_config_text(local, text)
            return
        if text != previous:
            cfg.write_config_text(local, text)
        try:
            write_file_atomically(path, msgspec.json.encode(pumps), new_file_mode=0o664)
        except OSError:
            if text != previous:
                cfg.write_config_text(local, previous)
            raise
        if action == "remove":
            with local_persistent_storage("active_calibrations") as cache:
                if pump_id in cache:
                    del cache[pump_id]
