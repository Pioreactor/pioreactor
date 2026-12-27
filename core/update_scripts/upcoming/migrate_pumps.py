# -*- coding: utf-8 -*-
"""Import this unit's pumps from the [PWM] config section, once."""
from pathlib import Path

from iniparse import INIConfig
from msgspec.json import encode
from pioreactor import config as cfg
from pioreactor import exc
from pioreactor.calibrations import load_active_calibration
from pioreactor.logging import create_logger
from pioreactor.pump_registry import AerationPump
from pioreactor.pump_registry import available_ports
from pioreactor.pump_registry import Installation
from pioreactor.pump_registry import Pump
from pioreactor.pump_registry import PUMP_LOADS
from pioreactor.pump_registry import read_pwm
from pioreactor.pump_registry import ROLES
from pioreactor.structs import SimplePeristalticPumpCalibration
from pioreactor.utils import local_persistent_storage
from pioreactor.whoami import UNIVERSAL_EXPERIMENT


def legacy_pumps(pwm: dict[str, str]) -> list[Installation]:
    # A role assigned to several ports ran on the last one, as PWM_reverse keeps one port per role.
    ports = {load: port for port, load in pwm.items()}
    pumps: list[Installation] = [
        Pump(
            # The existing device key becomes an immutable installation ID, so calibrations stay with their pump.
            id=role + "_pump",
            name=role,
            port=ports[role],
            role=role,
            tracking="outflow" if role == "waste" else "inflow",
        )
        for role in ROLES
        if role in ports
    ]
    if "air_bubbler" in ports:
        pumps.append(AerationPump(id="air_bubbler", port=ports["air_bubbler"]))
    return sorted(pumps, key=lambda p: p.port)


def has_usable_calibration(pump: Pump) -> bool:
    try:
        active = load_active_calibration(pump.id)
    except (OSError, ValueError):
        # Missing or unreadable. The pump is already imported, so this must not fail the software update.
        return False
    return (
        isinstance(active, SimplePeristalticPumpCalibration)
        and active.calibration_name != "__default_pump_calibration"
    )


def clear_pump_assignments(path: Path) -> None:
    # Clear rather than delete: a blank local port must still mask a shared plugin assignment.
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as file:
        ini = INIConfig(file)
    if "PWM" not in list(ini):
        return
    pwm = ini["PWM"]
    ports = [port for port in pwm if pwm[port] in PUMP_LOADS]
    if ports:
        for port in ports:
            pwm[port] = ""
        cfg.write_config_text(path, str(ini))


def migrate() -> None:
    pwm = read_pwm()
    logger = create_logger("pumps", experiment=UNIVERSAL_EXPERIMENT)
    candidates = legacy_pumps(pwm)
    # Resolving hardware can read the unit model from the same database.
    # Do this before acquiring the registry's write lock.
    try:
        ports = available_ports(pwm) if candidates else []
    except (exc.HardwareError, exc.UnknownModelAssignedError, KeyError) as error:
        logger.warning(f"Unable to check PWM ports ({error}). Leaving legacy pump assignments intact.")
        return

    with local_persistent_storage("pumps") as storage, storage.transaction():
        # Once imported, even an empty registry is authoritative.
        if "installed" in storage:
            candidates = []
        else:
            storage["installed"] = encode([pump for pump in candidates if pump.port in ports])

    # Each unit updates only its own copies. A retry can finish either file
    # after an interruption without replacing the committed registry.
    clear_pump_assignments(cfg.resolve_global_config_path())
    clear_pump_assignments(cfg.resolve_local_config_path())

    for pump in candidates:
        if pump.port not in ports:
            logger.warning(
                f"Skipped pump `{pump.name}` on unavailable PWM port {pump.port}. Check Inventory."
            )
            continue
        unused_ports = [port for port, load in pwm.items() if load == pump.assignment and port != pump.port]
        if unused_ports:
            logger.warning(
                f"`{pump.name}` was assigned to several PWM ports. Imported it on port {pump.port}, the one in use, "
                f"and ignored port {', '.join(unused_ports)}. Check the connection in Inventory."
            )
        if isinstance(pump, Pump) and not has_usable_calibration(pump):
            logger.warning(
                f"Imported pump `{pump.name}` on PWM port {pump.port} without a usable active calibration. "
                "Check the connection and calibrate the pump in Inventory, or remove it if unused."
            )


migrate()
