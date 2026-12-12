"""Process locks for migration and synchronization on local filesystems."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class LockBusy(RuntimeError):
    """Another process owns the requested lock."""


class FileLock:
    def __init__(self, path: Path, *, blocking: bool = True):
        self.path = Path(path)
        self.blocking = blocking
        self._file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(
            self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        self._file = os.fdopen(fd, "a+")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            self._file.close()
            self._file = None
            raise LockBusy(str(self.path)) from exc
        return self

    def __exit__(self, *_args):
        if self._file is not None:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            self._file.close()
            self._file = None
