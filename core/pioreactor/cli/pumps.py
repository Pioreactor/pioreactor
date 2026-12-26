# -*- coding: utf-8 -*-
import click
from msgspec.json import encode
from pioreactor.pump_registry import AERATION_MODEL
from pioreactor.pump_registry import installed
from pioreactor.pump_registry import inventory
from pioreactor.pump_registry import update_registry


@click.command("pumps")
@click.argument("action", type=click.Choice(["list", "add", "edit", "remove"]))
@click.argument("pump_name", required=False)
@click.option("--model", type=click.Choice(["peristaltic-v1.0", AERATION_MODEL]))
@click.option("--name")
@click.option("--port")
@click.option("--tracking", type=click.Choice(["inflow", "outflow", "untracked"]))
@click.option("--role", type=click.Choice(["media", "alt_media", "waste", "none"]))
def pumps(action: str, pump_name: str | None, **options: str | None) -> None:
    """Manage this unit's pumps. Use the current name for edit or remove. Calibrate with --device pump:NAME."""
    try:
        if action != "list":
            values = {
                k: None if k == "role" and v == "none" else v for k, v in options.items() if v is not None
            }
            pump_id = ""
            if pump_name:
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
