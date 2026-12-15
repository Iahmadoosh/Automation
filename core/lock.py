"""One co-op run at a time. A lock older than 3 hours is from a crashed run and is replaced."""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from core.errors import RunLockedError

STALE_AFTER_S = 3 * 3600


def refresh_lock(path: Path) -> None:
    """Mark a long run as alive so its lock never looks stale."""
    path.touch(exist_ok=True)


@contextmanager
def run_lock(path: Path, stale_after_s: float = STALE_AFTER_S) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and time.time() - path.stat().st_mtime > stale_after_s:
        print(f"Replacing a stale run lock ({path}).")
        path.unlink(missing_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RunLockedError(
            f"another co-op run is in progress (lock {path}); delete it if no run is going."
        ) from None
    with os.fdopen(fd, "w") as fh:
        fh.write(f"pid {os.getpid()} started {datetime.now():%Y-%m-%d %H:%M:%S}\n")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)
