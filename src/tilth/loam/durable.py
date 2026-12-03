"""Write a file so that it is either the old one or the new one, never half of each:
a complete, fsynced temporary file, renamed into place, and the directory fsynced."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def own_mode(fd: int, mode: int) -> None:
    """Set a file's mode if this uid owns it: a tight umask must not leave a
    file this code created at 000, and a file another uid owns is left alone."""
    if os.fstat(fd).st_uid == os.getuid():
        os.fchmod(fd, mode)


def _temp(path: Path, data: bytes, mode: int) -> str:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return tmp


def durable_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path = Path(path)
    tmp = _temp(path, data, mode)
    try:
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)
