# -*- coding: utf-8 -*-
from typing import Literal
from typing import overload
from typing import TypeVar

from msgspec import ValidationError
from msgspec.yaml import decode as yaml_decode
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.calibrations.registry import CalibrationProtocol  # re-export
from pioreactor.calibrations.registry import get_calibration_protocols  # re-export
from pioreactor.paths import get_dot_pioreactor_path
from pioreactor.structs import artifact_path_component
from pioreactor.utils import local_persistent_storage


CALIBRATION_PATH = get_dot_pioreactor_path() / "storage" / "calibrations"

Device = TypeVar("Device", bound=str)

__all__ = [
    "CALIBRATION_PATH",
    "load_active_pump_calibration_for_role",
    "CalibrationProtocol",
    "get_calibration_protocols",
    "list_devices",
    "list_of_calibrations_by_device",
    "load_active_calibration",
    "load_calibration",
]


@overload
def load_active_calibration(device: pt.ODCalibrationDevices) -> structs.ODCalibration | None:
    pass


@overload
def load_active_calibration(
    device: pt.PumpCalibrationDevices,
) -> structs.SimplePeristalticPumpCalibration | None:
    pass


@overload
def load_active_calibration(device: Literal["stirring"]) -> structs.SimpleStirringCalibration | None:
    pass


@overload
def load_active_calibration(device: str) -> structs.AnyCalibration | None: ...


def load_active_calibration(device: Device) -> structs.AnyCalibration | None:
    with local_persistent_storage("active_calibrations") as c:
        active_cal_name = c.get(device)

    if active_cal_name is None:
        return None

    return load_calibration(device, str(active_cal_name))


def load_active_pump_calibration_for_role(
    device: pt.PumpCalibrationDevices,
) -> structs.SimplePeristalticPumpCalibration | None:
    """Resolve a role like media_pump to the installation that currently owns it."""
    from pioreactor import pump_registry

    pumps = pump_registry.read_registry()
    if pumps is None:
        return load_active_calibration(device)
    pump = pump_registry.for_device(pumps, device)
    if pump is None:
        return None
    calibration = load_active_calibration(pump.id)
    return calibration if isinstance(calibration, structs.SimplePeristalticPumpCalibration) else None


def load_calibration(device: Device, calibration_name: str) -> structs.AnyCalibration:
    valid_device = artifact_path_component(device, "device")
    valid_calibration_name = artifact_path_component(calibration_name, "calibration_name")
    target_file = CALIBRATION_PATH / valid_device / f"{valid_calibration_name}.yaml"

    if not target_file.is_file():
        from pioreactor.pump_registry import device_label

        raise FileNotFoundError(
            f"Calibration {calibration_name} was not found for {device_label(valid_device)}"
        )
    elif target_file.stat().st_size == 0:
        raise FileNotFoundError(f"Calibration {calibration_name} is empty")

    try:
        data = yaml_decode(target_file.read_bytes(), type=structs.subclass_union(structs.CalibrationBase))
        return data
    except ValidationError as e:
        raise ValidationError(f"Error reading {target_file.stem}: {e}")


def list_of_calibrations_by_device(device: Device) -> list[str]:
    valid_device = artifact_path_component(device, "device")
    device_dir = CALIBRATION_PATH / valid_device
    if not device_dir.is_dir():
        return []
    return [file.stem for file in device_dir.glob("*.yaml")]


def list_devices() -> list[str]:
    calibration_dir = CALIBRATION_PATH
    if not calibration_dir.is_dir():
        return []

    return [f.name for f in calibration_dir.iterdir() if f.is_dir()]


# Import protocols so they are discoverable by get_calibration_protocols.
from pioreactor.calibrations.protocols.camera_manual_focus import (  # noqa: F401,E402
    ManualCameraFocusProtocol,
)
from pioreactor.calibrations.protocols.od_fusion_standards import (
    FusionStandardsODProtocol,
)  # noqa: F401,E402
from pioreactor.calibrations.protocols.od_fusion_offset import (  # noqa: F401,E402
    FusionOffsetODProtocol,
)
from pioreactor.calibrations.protocols.od_standards import StandardsODProtocol  # noqa: F401,E402
from pioreactor.calibrations.protocols.pump_duration_based import DurationBasedPumpProtocol  # noqa: F401,E402
from pioreactor.calibrations.protocols.stirring_dc_based import DCBasedStirringProtocol  # noqa: F401,E402
