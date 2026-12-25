# -*- coding: utf-8 -*-
import click
from msgspec.json import encode
from pioreactor.pump_registry import inventory
from pioreactor.pump_registry import update_registry


@click.command("pumps")
@click.argument("action", type=click.Choice(["list", "add", "edit", "remove", "confirm", "migrate"]))
@click.argument("pump_id", required=False)
@click.option("--name")
@click.option("--port")
@click.option("--tracking", type=click.Choice(["inflow", "outflow", "untracked"]))
@click.option("--role", type=click.Choice(["media", "alt_media", "waste", "none"]))
def pumps(action: str, pump_id: str | None, **options: str | None) -> None:
    """Manage this unit's pumps. Use the ID from list for edit, confirm, remove and calibration."""
    try:
        if action != "list":
            values = {
                k: None if k == "role" and v == "none" else v for k, v in options.items() if v is not None
            }
            update_registry(action, pump_id or "", values)
        if action != "migrate":
            click.echo(encode(inventory()).decode())
    except ValueError as e:
        raise click.ClickException(str(e)) from e
