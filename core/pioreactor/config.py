# -*- coding: utf-8 -*-
import configparser
import os
import re
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Final
from typing import Mapping
from typing import TYPE_CHECKING

from pioreactor.paths import get_dot_pioreactor_path

if TYPE_CHECKING:
    from configparser import _SectionName as _ConfigSectionName
else:
    _ConfigSectionName = str

_FALLBACK_SENTINEL: Final = object()
_CONFIGPARSER_UNSET: Final = getattr(configparser, "_UNSET")

# (section, option) entries that are recreated from their replacements for backwards compatibility.
_DEPRECATED_OPTIONS: Final = {
    (
        "od_reading.config",
        "samples_per_second",
    ): "`samples_per_second` in [od_reading.config] is deprecated and will be removed in a future version. Use `seconds_between_readings` instead (samples_per_second = 1 / seconds_between_readings).",
}
_warned_deprecated_options: set[tuple[str, str]] = set()


def __getattr__(attr: str) -> Any:
    """
    This dynamically creates the module level variables, so if
    we don't call them, they are never created, saving time - mostly in the CLI.
    """
    if attr == "leader_hostname":
        return get_leader_hostname()
    elif attr == "leader_address":
        return get_leader_address()
    elif attr == "mqtt_address":
        return _get_mqtt_address()
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {attr!r}")


def normalize_ini_text(code: str) -> str:
    # https://github.com/Pioreactor/pioreactor/issues/539
    code = code.replace(chr(8211), chr(45))
    code = code.replace(chr(8212), chr(45))
    return code


class ConfigParserMod(configparser.ConfigParser):
    # https://stackoverflow.com/a/19359720/1895939
    optionxform = str  # type: ignore
    BOOLEAN_STATES = {
        **{k: False for k in ("0", "false", "no", "off")},
        **{k: True for k in ("1", "yes", "true", "on")},
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, allow_no_value=True, **kwargs)

    # Persistent storage itself needs config. Defer the overlay until the first
    # PWM lookup, then keep the same process-local snapshot as the other sections.
    _load_pumps = False

    def _ensure_pwm(self, section: _ConfigSectionName) -> None:
        if self._load_pumps and section in ("PWM", "PWM_reverse"):
            from pioreactor.pump_registry import apply_pump_assignments

            self._load_pumps = False
            try:
                apply_pump_assignments(self)
            except Exception:
                self._load_pumps = True
                raise

    def __getitem__(self, key: _ConfigSectionName) -> configparser.SectionProxy:
        self._ensure_pwm(key)
        return super().__getitem__(key)

    def has_option(self, section: _ConfigSectionName, option: str) -> bool:
        self._ensure_pwm(section)
        return super().has_option(section, option)

    def items(self, section: Any = _FALLBACK_SENTINEL, **kwargs: Any) -> Any:  # type: ignore[override]
        if section is _FALLBACK_SENTINEL:
            return super().items(**kwargs)
        self._ensure_pwm(section)
        return super().items(section, **kwargs)

    def as_dict(self) -> dict[str, dict[str, str]]:
        """Serialize the merged config without reporting deprecated options as individual reads."""
        return {
            section: {
                key: self.get(section, key) if value and "%" in value else value
                for key, value in self.items(section, raw=True)
            }
            for section in self.sections()
        }

    def invert_section(self, section: str) -> dict[str, str]:
        """
        creates an inverted lookup from a config section. Useful to find LEDs and PWM.
        """
        return {v: k for k, v in self[section].items() if v != ""}

    def _get_conv(  # type: ignore[override]
        self,
        section: str,
        option: str,
        conv: Callable[[str], Any],
        *,
        raw: bool = False,
        vars: Mapping[str, str] | None = None,
        fallback: Any = _FALLBACK_SENTINEL,
        **kwargs: Any,
    ) -> Any:
        fallback_provided = fallback is not _FALLBACK_SENTINEL and fallback is not _CONFIGPARSER_UNSET
        if fallback_provided and vars is None and not self.has_option(section, option):
            # configparser doesn't pass the fallback down to `get`, which would log the option as missing.
            return fallback

        try:
            if not fallback_provided:
                return super()._get_conv(section, option, conv, raw=raw, vars=vars, **kwargs)

            return super()._get_conv(section, option, conv, raw=raw, vars=vars, fallback=fallback, **kwargs)
        except (configparser.NoSectionError, configparser.NoOptionError, TypeError) as e:
            if not fallback_provided:
                from pioreactor.logging import create_logger

                create_logger("read config").error(f"Error in [{section}] parameter {option}: {e}")
                raise
            return fallback

    def getboolean(
        self,
        section: _ConfigSectionName,
        option: str,
        *,
        raw: bool = False,
        vars: Mapping[str, str] | None = None,
        fallback: Any = _FALLBACK_SENTINEL,
    ) -> Any:
        kwargs_for_super: dict[str, Any] = {"raw": raw, "vars": vars}
        fallback_provided = fallback is not _FALLBACK_SENTINEL
        if isinstance(fallback, str) and fallback.lower() in self.BOOLEAN_STATES:
            # configparser returns a fallback as-is, and a string like "false" is truthy.
            fallback = self.BOOLEAN_STATES[fallback.lower()]

        try:
            if fallback_provided:
                result = super().getboolean(section, option, fallback=fallback, **kwargs_for_super)
            else:
                result = super().getboolean(section, option, **kwargs_for_super)
            return result
        except (configparser.NoSectionError, configparser.NoOptionError):
            if fallback_provided:
                return fallback

            from pioreactor.logging import create_logger

            logger = create_logger("read config")

            msg = f"""Not found in configuration: '{section}.{option}'. Are you missing the following in your config?

[{section}]
{option}=some_value

"""

            logger.warning(msg)
            raise

    def get(self, section: str, option: str, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self._ensure_pwm(section)
        fallback = kwargs.get("fallback", _CONFIGPARSER_UNSET)

        if (section, option) in _DEPRECATED_OPTIONS and (section, option) not in _warned_deprecated_options:
            _warned_deprecated_options.add((section, option))
            from pioreactor.logging import create_logger

            create_logger("read config").debug(_DEPRECATED_OPTIONS[(section, option)])  # warning is too noisy

        try:
            return super().get(section, option, *args, **kwargs)
        except (configparser.NoSectionError, configparser.NoOptionError):
            if fallback is not _CONFIGPARSER_UNSET:
                return fallback

            from pioreactor.logging import create_logger

            create_logger("read config").warning(
                f"""Not found in configuration: '{section}.{option}'. Are you missing the following in your config?

[{section}]
{option}=some value

"""
            )
            raise


def replace_or_append_config_entry(
    config_text: str, section_name: str, parameter_name: str, value: str
) -> str:
    """Return config text with one entry updated while preserving comments and layout."""
    newline = "\r\n" if "\r\n" in config_text else "\n"
    lines = config_text.splitlines()
    section_header = f"[{section_name}]"
    section_start: int | None = None
    section_end = len(lines)
    parameter_pattern = re.compile(rf"^(\s*){re.escape(parameter_name)}(\s*[:=]).*$")

    for index, line in enumerate(lines):
        if line.strip() == section_header:
            section_start = index
            break

    if section_start is not None:
        for index in range(section_start + 1, len(lines)):
            stripped_line = lines[index].strip()
            if stripped_line.startswith("[") and stripped_line.endswith("]"):
                section_end = index
                break

        for index in range(section_start + 1, section_end):
            match = parameter_pattern.match(lines[index])
            if match is not None:
                indentation, delimiter = match.groups()
                lines[index] = f"{indentation}{parameter_name}{delimiter}{value}"
                return newline.join(lines) + newline

        lines.insert(section_end, f"{parameter_name}={value}")
        return newline.join(lines) + newline

    new_lines = list(lines)
    if new_lines and new_lines[-1].strip() != "":
        new_lines.append("")
    new_lines.append(section_header)
    new_lines.append(f"{parameter_name}={value}")
    return newline.join(new_lines) + newline


def write_config_text(config_path: Path, config_text: str) -> None:
    """Atomically replace a config file, after checking that the new text parses."""
    from pioreactor.utils.files import write_file_atomically

    ConfigParserMod(strict=False).read_string(config_text)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    write_file_atomically(config_path, config_text.encode("utf-8"), new_file_mode=0o664)


def remove_config_values_in_file(config_path: Path, entries: list[tuple[str, str]]) -> None:
    """Remove (section, key) entries from a config file, keeping its comments and layout."""
    # iniparse, unlike configparser, keeps comments and layout when written back.
    from iniparse import INIConfig  # type: ignore[import-untyped]

    if not config_path.is_file():
        return

    with config_path.open(encoding="utf-8") as file:
        ini = INIConfig(file)
    sections = list(ini)
    present = [
        (section, key) for section, key in entries if section in sections and key in list(ini[section])
    ]
    for section, key in present:
        del ini[section][key]
    if present:
        write_config_text(config_path, str(ini))


def set_config_value_in_file(config_path: Path, section_name: str, parameter_name: str, value: str) -> None:
    current_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    write_config_text(
        config_path, replace_or_append_config_entry(current_text, section_name, parameter_name, value)
    )


def _apply_runtime_config_sections(config: ConfigParserMod) -> ConfigParserMod:
    if "leds" in config:
        config["leds_reverse"] = config.invert_section("leds")
    if "PWM" in config:
        config["PWM_reverse"] = config.invert_section("PWM")

    if "od_config.photodiode_channel" in config:
        # remove the empty lines, see https://github.com/Pioreactor/pioreactor/issues/131
        for channel, value in list(config["od_config.photodiode_channel"].items()):
            if value == "":
                config.remove_option("od_config.photodiode_channel", channel)

    # recreate the deprecated samples_per_second from seconds_between_readings, for plugins and scripts that still read it.
    if (
        "od_reading.config" in config
        and config.has_option("od_reading.config", "seconds_between_readings")
        and not config.has_option("od_reading.config", "samples_per_second")
    ):
        try:
            seconds_between_readings = float(config["od_reading.config"]["seconds_between_readings"])
        except ValueError:
            pass
        else:
            if seconds_between_readings > 0:
                config.set("od_reading.config", "samples_per_second", str(1 / seconds_between_readings))

    # add this for hostname resolution using config.ini, see pioreactor.utils.networking.resolve_to_address
    if "cluster.addresses" not in config:
        config.add_section("cluster.addresses")

    leader_hostname = config.get("cluster.topology", "leader_hostname")
    leader_address = config.get("cluster.topology", "leader_address")
    config.set("cluster.addresses", leader_hostname, leader_address)

    return config


def build_config(
    global_config_text: str,
    local_config_text: str = "",
) -> ConfigParserMod:
    """
    Build a layered Pioreactor config from raw text.

    Note:
    `get_config()` below is intentionally cached for runtime use, but some callers
    need an uncached view built from current disk contents or from candidate
    `unit_config.ini` text before it is written to disk. Keep the merge logic here
    so the cached runtime path and the uncached validation/read paths don't drift.
    """
    config = ConfigParserMod(strict=False)
    config.read_string(global_config_text)

    if local_config_text.strip():
        config.read_string(local_config_text)

    return _apply_runtime_config_sections(config)


def resolve_config_file_path(explicit_env_var: str, filename: str) -> Path:
    if explicit_env_var in os.environ:
        return Path(os.environ[explicit_env_var])

    return get_dot_pioreactor_path() / filename


def resolve_global_config_path() -> Path:
    return resolve_config_file_path("GLOBAL_CONFIG", "config.ini")


def resolve_local_config_path() -> Path:
    return resolve_config_file_path("LOCAL_CONFIG", "unit_config.ini")


@cache
def get_config() -> ConfigParserMod:
    """
    This function reads from disk and initializes the configuration logic for the Pioreactor cluster.

    Locally, `config.ini` configurations can be overwritten by `unit_config.ini` (hence the very
    specific order we use in `config.read`)

    We also insert some **dynamic** config sections: PWM_reverse and leds_reverse, and the deprecated
    `samples_per_second` in [od_reading.config], derived from `seconds_between_readings`. Ex: `PWM` is
    designed for users to edit:

        [PWM]
        0=stirring
        1=heating
        2=alt_media
        3=waste
        4=media


    and `PWM_reverse` is easier for computers to access (Note this is not in the config.ini file, but only in memory)

        [PWM_reverse]
        stirring=0
        heating=1
        alt_media=2
        waste=3
        media=4

    """
    global_config_path = resolve_global_config_path()
    local_config_path = resolve_local_config_path()

    if not global_config_path.is_file():
        raise FileNotFoundError(
            f"Configuration file at {global_config_path} is missing. Has it completed initializing? Does it need to connect to a leader? Alternatively, use the env variable GLOBAL_CONFIG to specify its location."
        )
    config = ConfigParserMod(strict=False)
    try:
        global_config_text = global_config_path.read_text(encoding="utf-8")
        local_config_text = (
            local_config_path.read_text(encoding="utf-8") if local_config_path.exists() else ""
        )
        config.read_string(global_config_text)
        if local_config_text.strip():
            config.read_string(local_config_text)
    except configparser.MissingSectionHeaderError:
        # this can happen in the following situation:
        # on the leader (as worker) Rpi, the unit_config.ini is malformed. When leader_config.ini is fixed in the UI
        # pios sync tries to run, it uses a malformed unit_config.ini and hence the leader_config.ini can't be deployed
        # to replace the malformed unit_config.ini.
        print(f"Bad config state. Check {local_config_path} on leader for malformed configuration?")
        raise
    except configparser.DuplicateSectionError as e:
        print(e)
        pass

    _apply_runtime_config_sections(config)
    config._load_pumps = True
    return config


config = get_config()


@cache
def get_leader_hostname() -> str:
    return get_config().get("cluster.topology", "leader_hostname", fallback="localhost")


@cache
def get_leader_address() -> str:
    return get_config().get("cluster.topology", "leader_address", fallback="localhost")


@cache
def _get_mqtt_address() -> str:
    return get_mqtt_connection()[0]


def uses_local_mqtt_bridge() -> bool:
    from pioreactor.whoami import get_unit_name

    return (
        config.getboolean("mqtt", "local_bridge", fallback=False) and get_unit_name() != get_leader_hostname()
    )


def get_upstream_mqtt_connection() -> tuple[str, int, bool]:
    host = config.get("mqtt", "broker_address", fallback=get_leader_address()).split(";")[0].strip()
    return (
        host,
        config.getint("mqtt", "broker_port", fallback=1883),
        config.getboolean("mqtt", "use_tls", fallback=False),
    )


def get_mqtt_connection() -> tuple[str, int, bool]:
    if uses_local_mqtt_bridge():
        return "127.0.0.1", 1883, False
    return get_upstream_mqtt_connection()


def temporary_config_change(config: ConfigParserMod, section: str, parameter: str, new_value: str) -> Any:
    """
    A context manager to temporarily change a value in a ConfigParser object.
    """
    return temporary_config_changes(config, [(section, parameter, new_value)])


@contextmanager
def temporary_config_changes(config: ConfigParserMod, changes: list[tuple[str, str, str | None]]) -> Any:
    """
    A context manager to temporarily change multiple values in a ConfigParser object.

    Parameters:
      config: The ConfigParser object.
      changes: An iterable of tuples, each containing (section, parameter, new_value).
    """
    # Dictionary to store the original values for restoration.
    originals = {}
    to_delete = []
    sections_to_delete = []

    try:
        for section, parameter, new_value in changes:
            if not config.has_section(section):
                config.add_section(section)
                sections_to_delete.append(section)

            if config.has_section(section) and config.has_option(section, parameter):
                # Save the original value
                originals[(section, parameter)] = config.get(section, parameter)
                # Apply the temporary change
                config.set(section, parameter, new_value)
            else:
                # delete after
                config.set(section, parameter, new_value)
                to_delete.append((section, parameter))
        yield
    finally:
        # Restore all the original values
        for (section, parameter), original_value in originals.items():
            config.set(section, parameter, original_value)
        for section, parameter in to_delete:
            config.remove_option(section, parameter)
        for section in sections_to_delete:
            if config.has_section(section) and not config.options(section):
                config.remove_section(section)
