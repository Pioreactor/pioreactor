# -*- coding: utf-8 -*-
from copy import deepcopy as copy
from shlex import quote

import click
from msgspec import ValidationError
from msgspec.yaml import decode as yaml_decode
from msgspec.yaml import encode as yaml_encode
from pioreactor import structs
from pioreactor.calibrations import CALIBRATION_PATH
from pioreactor.calibrations import list_devices
from pioreactor.calibrations import list_of_calibrations_by_device
from pioreactor.calibrations import load_active_calibration
from pioreactor.calibrations import load_calibration
from pioreactor.calibrations.registry import get_calibration_protocols
from pioreactor.calibrations.utils import crunch_data_and_confirm_with_user
from pioreactor.calibrations.utils import curve_to_callable
from pioreactor.calibrations.utils import plot_data
from pioreactor.plugin_management import load_plugins
from pioreactor.pump_registry import device_label
from pioreactor.pump_registry import dosing_pumps


def _resolve_device(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    if value is None or not value.startswith("pump:"):
        return value
    name = value.removeprefix("pump:")
    for pump in dosing_pumps():
        if pump.name == name:
            return pump.id
    raise click.BadParameter(f"Unknown pump `{name}`.")


def _device_option(device: str) -> str:
    pump = next((p for p in dosing_pumps() if p.id == device), None)
    return "pump:" + pump.name if pump else device_label(device)


def green(string: str) -> str:
    return click.style(string, fg="green")


def bold(string: str) -> str:
    return click.style(string, bold=True)


@click.group(short_help="calibration utils")
def calibration() -> None:
    """
    interface for all calibrations.
    """
    load_plugins()


@calibration.command(name="list")
@click.option("--device", callback=_resolve_device, required=False)
def list_calibrations(device: str | None) -> None:
    """
    List existing calibrations for the given device if provided, else all.
    """

    header = f"{'Device':<25}{'Name':<50}{'Calibration type':<50}{'Created at':<25}{'Active?':<10}"
    click.echo(header)
    click.echo("-" * len(header))

    if device is None:
        for device in list_devices():
            _display_calibrations_by_device(device)
    else:
        _display_calibrations_by_device(device)


def _display_calibrations_by_device(device: str) -> None:
    calibration_dir = CALIBRATION_PATH / device
    if not calibration_dir.is_dir():
        click.echo(
            f"No calibrations found for device '{device_label(device)}'. Directory does not exist.",
            err=True,
        )
        return

    calibrations_by_device = list_of_calibrations_by_device(device)

    if len(calibrations_by_device) == 0:
        return

    for name in calibrations_by_device:
        try:
            location = (calibration_dir / name).with_suffix(".yaml")
            data = yaml_decode(location.read_bytes(), type=structs.subclass_union(structs.CalibrationBase))
            row = f"{device_label(device):<25}{data.calibration_name:<50}{data.calibration_type:<50}{data.created_at.strftime('%Y-%m-%d %H:%M:%S'):<25}{'✅' if data.is_active(device) else '':<10}"
            click.echo(row)
        except Exception as e:
            click.echo(f"Error reading {device_label(device)} calibration `{name}`: {e}", err=True)


@calibration.command(name="run", context_settings=dict(ignore_unknown_options=True, allow_extra_args=True))
@click.option(
    "--device",
    "device",
    callback=_resolve_device,
    required=True,
    help="Target device, e.g. od, stirring or pump:Water.",
)
@click.option("--protocol-name", required=False, help="name of protocol, defaults to basic builtin protocol")
@click.option("-y", is_flag=True, help="Skip asking for confirmation for active.")
@click.pass_context
def run_calibration(ctx: click.Context, device: str, protocol_name: str | None, y: bool) -> None:
    """
    Run an interactive calibration assistant for a specific protocol.
    On completion, stores a YAML file in: /home/pioreactor/.pioreactor/storage/calibrations/<device>/<calibration_name>.yaml
    """

    if "--protocol" in ctx.args:
        raise click.UsageError("Please use --protocol-name instead of --protocol")

    # Dispatch to the assistant function for that device
    if protocol_name is None:
        protocols_by_device = get_calibration_protocols().get(device, {})
        if len(protocols_by_device.keys()) == 0:
            click.echo(
                f"No protocols found for device '{device_label(device)}'. Try `pio calibrations protocols` to see available protocols."
            )
            raise click.Abort()
        protocols_sorted = sorted(
            protocols_by_device.values(),
            key=lambda protocol: protocol.priority,
        )
        protocol_names_sorted = [protocol.protocol_name for protocol in protocols_sorted]
        if len(protocol_names_sorted) == 1:
            protocol_name = protocol_names_sorted[0]
        else:
            # user will choose using click.prompt and click.Choice
            click.clear()
            click.echo()
            click.echo(f"Available protocols for {device_label(device)}:")
            click.echo()
            for protocol in protocols_sorted:
                click.echo(bold(f"  • {protocol.protocol_name}"))
                click.echo(f"        Description: {protocol.description}")
            click.echo()
            protocol_name = click.prompt(
                green("Choose a protocol"),
                type=click.Choice(protocol_names_sorted),
            )

    assistant = get_calibration_protocols().get(device, {}).get(protocol_name)
    if assistant is None:
        available_protocols = list(get_calibration_protocols().get(device, {}).keys())
        click.echo(
            f"No protocols found for device '{device_label(device)}'. Available {device_label(device)} protocols: {available_protocols}"
        )
        raise click.Abort()

    calibration_structs = assistant().run(
        target_device=device,
        **{ctx.args[i][2:].replace("-", "_"): ctx.args[i + 1] for i in range(0, len(ctx.args), 2)},
    )

    if isinstance(calibration_structs, list):
        calibrations = calibration_structs
    else:
        calibrations = [calibration_structs]

    output_rows: list[tuple[structs.CalibrationBase, str, str]] = []
    for calibration in calibrations:
        if isinstance(calibration, structs.ODCalibration):
            calibration_device = f"od{calibration.angle}"
        else:
            calibration_device = device

        out_file = calibration.save_to_disk_for_device(calibration_device)
        output_rows.append((calibration, calibration_device, out_file))

    if not y:
        click.echo()
        if len(output_rows) == 1:
            confirm_message = "Do you want to set this calibration as the active calibration for its device?"
        else:
            confirm_message = (
                "Do you want to set these calibrations as the active calibrations for their devices?"
            )
        if click.confirm(green(confirm_message), default=True):
            for calibration, calibration_device, _ in output_rows:
                calibration.set_as_active_calibration_for_device(calibration_device)
                click.echo(
                    f"Set {calibration.calibration_name} as the active calibration for {device_label(calibration_device)}."
                )
        else:
            if len(output_rows) == 1:
                for calibration, calibration_device, _ in output_rows:
                    click.echo(
                        f"Okay. You can use 'pio calibrations set-active --device {quote(_device_option(calibration_device))} --name {quote(calibration.calibration_name)}' to set this calibration as the active one."
                    )
            else:
                click.echo(
                    "Okay. You can use 'pio calibrations set-active --device <device> --name <calibration_name>' to set a calibration as active."
                )
    else:
        for calibration, calibration_device, _ in output_rows:
            calibration.set_as_active_calibration_for_device(calibration_device)

    click.echo()
    for calibration, calibration_device, out_file in output_rows:
        label = device_label(calibration_device)
        location = f" to {out_file}" if label == calibration_device else ""
        click.echo(f"Calibration '{calibration.calibration_name}' of device '{label}' saved{location}")


@calibration.command(name="protocols")
def list_protocols() -> None:
    """
    List available protocols for device calibrations.
    """
    for device, protocols in get_calibration_protocols().items():
        sorted_protocols = sorted(protocols.values(), key=lambda protocol: protocol.priority)
        protocol_names = [protocol.protocol_name for protocol in sorted_protocols]
        click.echo(f"{bold(_device_option(device))}: {', '.join(protocol_names)}")


@calibration.command(name="display")
@click.option("--device", callback=_resolve_device, required=True, help="Calibration device.")
@click.option("--name", "calibration_name", required=True, help="Name of calibration to display.")
def display_calibration(device: str, calibration_name: str) -> None:
    """
    Display the contents of a calibration YAML file.
    """
    try:
        data = load_calibration(device, calibration_name)
    except (FileNotFoundError, ValidationError) as exc:
        click.echo(f"Error: {exc}", err=True)
        raise click.Abort()

    click.echo()
    curve = curve_to_callable(data.curve_data_)
    plot_data(
        data.included_recorded_data()["x"],
        data.included_recorded_data()["y"],
        calibration_name,
        data.x,
        data.y,
        interpolation_curve=curve,
    )

    click.echo()
    click.echo()
    click.echo("==== YAML output ====")
    click.echo()
    click.echo(yaml_encode(data))


@calibration.command(name="set-active")
@click.option(
    "--device", callback=_resolve_device, required=True, help="Which calibration device to set as active."
)
@click.option("--name", "calibration_name", required=False, help="Which calibration name to set as active.")
def set_active_calibration(device: str, calibration_name: str | None) -> None:
    """
    Mark a specific calibration as 'active' for that calibration device.
    """

    if calibration_name is None:
        try:
            present = load_active_calibration(device)  # type: ignore
        except FileNotFoundError:
            present = None

        if present is not None:
            click.echo(f"Clearing active calibration for {device_label(device)}.")
            present.remove_as_active_calibration_for_device(device)
        else:
            click.echo(f"Tried clearing active calibration for {device_label(device)}, but didn't find one.")

    else:
        data = load_calibration(device, calibration_name)
        data.set_as_active_calibration_for_device(device)


@calibration.command(name="delete")
@click.option(
    "--device", callback=_resolve_device, required=True, help="Which calibration device to delete from."
)
@click.option("--name", "calibration_name", required=True, help="Which calibration name to delete.")
@click.confirmation_option(prompt=green("Are you sure you want to delete this calibration?"))
def delete_calibration(device: str, calibration_name: str) -> None:
    """
    Delete a calibration file from local storage.

    Example usage:
      calibration delete --device od --name my_od_cal_v1
    """
    target_file = CALIBRATION_PATH / device / f"{calibration_name}.yaml"

    if not target_file.is_file():
        click.echo(f"No calibration {calibration_name} for {device_label(device)}")
        raise click.Abort()

    cal = load_calibration(device, calibration_name)
    cal.remove_as_active_calibration_for_device(device)

    target_file.unlink()

    click.echo(f"Deleted calibration '{calibration_name}' of device '{device_label(device)}'.")


@calibration.command(name="analyze")
@click.option(
    "--device", callback=_resolve_device, required=True, help="Which calibration device to delete from."
)
@click.option("--name", "calibration_name", required=True, help="Which calibration name to delete.")
@click.option(
    "--fit",
    "fit",
    default="poly",
    type=click.Choice(["poly", "spline", "akima"]),
    show_default=True,
    help="Curve fit type to use when analyzing.",
)
def analyze_calibration(device: str, calibration_name: str, fit: str) -> None:
    """
    Analyze a calibration file from local storage.
    """
    target_file = CALIBRATION_PATH / device / f"{calibration_name}.yaml"
    if not target_file.is_file():
        click.echo(f"No calibration {calibration_name} for {device_label(device)}")
        raise click.Abort()

    calibration = load_calibration(device, calibration_name)

    new_calibration = crunch_data_and_confirm_with_user(copy(calibration), initial_degree=3, fit=fit)

    new_calibration.save_to_disk_for_device(device)
