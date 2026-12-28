# -*- coding: utf-8 -*-
import click
from msgspec.json import encode
from pioreactor.pump_registry import AERATION_MODEL
from pioreactor.pump_registry import GENERIC_PWM_MODEL
from pioreactor.pump_registry import installed
from pioreactor.pump_registry import inventory
from pioreactor.pump_registry import update_registry


@click.command("pumps")
@click.argument("action", type=click.Choice(["list", "add", "edit", "remove"]))
@click.argument("pump_name", required=False)
@click.option("--model", type=click.Choice(["peristaltic-v1.0", AERATION_MODEL, GENERIC_PWM_MODEL]))
@click.option("--name", help="New name when editing a pump.")
@click.option("--port")
@click.option("--tracking", type=click.Choice(["inflow", "outflow", "untracked"]))
@click.option("--role", type=click.Choice(["media", "alt_media", "waste", "none"]))
def pumps(action: str, pump_name: str | None, **options: str | None) -> None:
    """Manage this unit's pumps. Calibrate with --device pump:NAME.

    \b
    pio pumps add water --port 2 --tracking inflow
    pio pumps edit water --name feed
    pio pumps edit feed --port 3  (swaps ports if another pump uses port 3)
    pio pumps remove feed
    pio pumps add --model aeration-pump-v1.0 --port 3
    """
    if action != "edit" and options["name"] is not None:
        raise click.UsageError("Use a positional pump name. --name is only for renaming a pump.")
    if action == "list" and pump_name is not None:
        raise click.UsageError("list takes no pump name.")
    try:
        if action != "list":
            values = {
                k: None if k == "role" and v == "none" else v for k, v in options.items() if v is not None
            }
            pump_id = ""
            if action == "add":
                if values.get("model") == AERATION_MODEL:
                    if pump_name is not None:
                        raise click.UsageError("The aeration pump takes no pump name.")
                elif not pump_name:
                    raise click.UsageError("Provide a pump name after add.")
                else:
                    values["name"] = pump_name
            else:
                if not pump_name:
                    raise click.UsageError(f"Provide the current pump name after {action}.")
                match = next((p for p in installed() if p.name == pump_name), None)
                if not match:
                    raise click.ClickException(f"Unknown pump `{pump_name}`.")
                pump_id = match.id
            update_registry(action, pump_id, values)
        data = inventory()
        for pump in data["pumps"]:
            del pump["id"]
        click.echo(encode(data).decode())
    except ValueError as e:
        raise click.ClickException(str(e)) from e
