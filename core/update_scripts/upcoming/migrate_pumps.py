# -*- coding: utf-8 -*-
"""Import this unit's pumps from the [PWM] config section, once."""
from msgspec.json import encode
from pioreactor.calibrations import load_active_calibration
from pioreactor.logging import create_logger
from pioreactor.pump_registry import Pump
from pioreactor.pump_registry import read_pwm
from pioreactor.pump_registry import ROLES
from pioreactor.structs import SimplePeristalticPumpCalibration
from pioreactor.utils import local_persistent_storage
from pioreactor.whoami import UNIVERSAL_EXPERIMENT


def legacy_pumps(pwm: dict[str, str]) -> list[Pump]:
    # A role assigned to several ports ran on the last one, as PWM_reverse keeps one port per role.
    ports = {load: port for port, load in pwm.items()}
    pumps = [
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


def migrate() -> None:
    pwm = read_pwm()
    with local_persistent_storage("pumps") as storage, storage.transaction():
        # An empty registry is a deliberate choice of zero pumps, so only import when there is none.
        if "installed" in storage:
            return
        pumps = legacy_pumps(pwm)
        storage["installed"] = encode(pumps)

    logger = create_logger("pumps", experiment=UNIVERSAL_EXPERIMENT)
    for pump in pumps:
        unused_ports = [port for port, load in pwm.items() if load == pump.role and port != pump.port]
        if unused_ports:
            logger.warning(
                f"`{pump.name}` was assigned to several PWM ports. Imported it on port {pump.port}, the one in use, "
                f"and ignored port {', '.join(unused_ports)}. Check the connection in Inventory."
            )
        if not has_usable_calibration(pump):
            logger.warning(
                f"Imported pump `{pump.name}` on PWM port {pump.port} without a usable active calibration. "
                "Check the connection and calibrate the pump in Inventory, or remove it if unused."
            )


migrate()
