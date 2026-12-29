# -*- coding: utf-8 -*-
"""Keep secrets out of editable INIs, including historical and proxied copies."""
import re
from pathlib import Path

from pioreactor.config import ConfigParserMod

MASK = "<redacted>"
CONFIG_FILENAMES = {"config.ini", "unit_config.ini"}
_SECRET = re.compile(r"^(\s*(?:password|passphrase)\s*[:=]\s*)(.*)$", re.IGNORECASE)


def _rewrite(text: str, current: ConfigParserMod | None = None) -> str:
    section = ""
    output: list[str] = []
    option_indent: int | None = None
    hiding = False
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.lstrip()
        if not stripped or stripped.startswith(("#", ";")):
            output.append(line)
            continue
        indent = len(line) - len(stripped)
        # An indented continuation can itself look like a section header.
        if option_indent is not None and indent > option_indent:
            if not hiding:
                output.append(line)
            continue
        hiding = False
        option_indent = indent
        header = ConfigParserMod.SECTCRE.match(stripped)
        if header:
            section = header["header"]
            option_indent = None
        match = _SECRET.match(line)
        if match and section.strip().lower() in {"mqtt", "local_access_point", "default"}:
            if current is None:
                hiding = True
                line = match[1] + MASK
            elif match[2].strip() == MASK:
                key = re.split("[:=]", match[1], maxsplit=1)[0].strip()
                value = current.get(section, key, raw=True, fallback=None)
                if value is None or value == MASK:
                    raise ValueError("A masked credential has no saved value. Enter a replacement.")
                line = match[1] + value.replace("\n", "\n" + " " * (indent + 1))
        output.append(line)
    return "\n".join(output)


def redact_config(text: str) -> str:
    return _rewrite(text)


def restore_config(text: str, path: Path) -> str:
    if MASK not in text:
        return text
    current = ConfigParserMod(strict=False)
    if path.exists():
        current.read_string(path.read_text(encoding="utf-8"))
    return _rewrite(text, current)


def redact_merged(config: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    # During rolling updates older workers still return unfiltered dictionaries.
    return {
        section: {
            key: MASK if key.lower() in {"password", "passphrase"} else value for key, value in items.items()
        }
        for section, items in config.items()
    }
