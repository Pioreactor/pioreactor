# -*- coding: utf-8 -*-
import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager

from pioreactor.paths import get_run_pioreactor_path


@contextmanager
def local_file_lock(name: str, *, blocking: bool = True, shared: bool = False) -> Iterator[None]:
    """Hold a process-scoped lock shared by the CLI and web service users on this unit."""
    fd = os.open(get_run_pioreactor_path() / name, os.O_CREAT | os.O_RDONLY, 0o644)
    with os.fdopen(fd, "rb") as lock_file:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(lock_file, flags)
        yield
