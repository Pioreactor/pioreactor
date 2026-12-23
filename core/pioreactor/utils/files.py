# -*- coding: utf-8 -*-
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


_ALLOWED_UNIX_FILENAME = re.compile(r"^[A-Za-z0-9._-]+( [A-Za-z0-9._-]+)*$")


def write_file_atomically(path: Path, content: bytes, *, new_file_mode: int = 0o644) -> None:
    """Publish complete bytes using the destination's permissions, or `new_file_mode` for a new file."""
    temporary = NamedTemporaryFile(dir=path.parent, prefix=".artifact-", delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(content)
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            mode = new_file_mode
        temporary_path.chmod(mode)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def is_valid_unix_filename(name: str, *, max_bytes: int = 255) -> bool:
    """
    Return True iff *name* is a single portable filename component.

    Artifact names are path components, not arbitrary strings. Validate them
    before constructing calibration, estimator, profile, or descriptor paths.
    """
    if not name:
        return False
    if name in {".", ".."}:
        return False
    if name[0] in ".-":
        return False
    if "/" in name or "\\" in name:
        return False
    if any(ord(c) < 0x20 for c in name):
        return False
    if len(name.encode()) > max_bytes:
        return False
    return bool(_ALLOWED_UNIX_FILENAME.fullmatch(name))
