# -*- coding: utf-8 -*-
import re
from pathlib import Path

import pytest
from msgspec.yaml import decode
from pioreactor.automations import dosing
from pioreactor.automations import led
from pioreactor.automations import temperature
from pioreactor.background_jobs.dosing_automation import available_dosing_automations
from pioreactor.background_jobs.led_automation import available_led_automations
from pioreactor.background_jobs.temperature_automation import available_temperature_automations

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_UI_DIR = REPO_ROOT / "packaging" / "shared-assets" / "pioreactor" / "ui"


@pytest.mark.slow
def test_automations_and_their_yamls_have_the_same_data() -> None:
    for family, registry in [
        (led, available_led_automations),
        (temperature, available_temperature_automations),
        (dosing, available_dosing_automations),
    ]:
        # Plugins can subclass a built-in automation, but ship their own UI descriptors.
        builtins = {
            name: cls for name, cls in registry.items() if cls.__module__.startswith(f"{family.__name__}.")
        }
        directory = SHARED_UI_DIR / "automations" / family.__name__.split(".")[-1]
        for path in directory.glob("*.yaml"):
            data = decode(path.read_bytes())
            name = re.sub(r"^\d{2}_", "", path.stem)
            assert data["automation_name"] == name, path
            assert name in builtins, path
            settings = builtins.pop(name).published_settings
            for field in data["fields"]:
                if field["key"] != "duration":
                    assert field.get("unit", "") == settings[field["key"]].get("unit", ""), path
            for setting, metadata in settings.items():
                if metadata["settable"]:
                    assert any(field["key"] == setting for field in data["fields"]), (path, setting)

        assert not builtins, f"Missing UI descriptors for {list(builtins)}"
