"""
tidemark.store.locks
────────────────────
Per-device file locks.

Two mechanisms, because two different failure modes need covering:

1. **`fcntl.flock` on `<state_dir>/locks/<device>.lock`** — cross-process
   exclusion. If the daemon holds a lock on `core`, the CLI's `backup` sees
   `EWOULDBLOCK` and raises `DeviceLockedError`. `flock` is per-file-descriptor
   on Linux, so it does *not* refuse a second acquisition from the same
   process. Hence mechanism 2.

2. **An in-process registry** — same-process exclusion. `flock` treats
   repeat acquisitions from the same process as upgrades, so a second
   `device_lock("core")` from the same process (two threads, or the same
   thread twice) would not be refused by `flock` alone. The registry
   guarantees that a device is locked at most once per process at a time.

Both are advisory. Neither protects against a rogue process that ignores
the lock protocol.
"""

from __future__ import annotations

import fcntl
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

# Per-process registry of currently-locked device names.
_held: dict[str, int] = {}
_held_lock = threading.Lock()


class DeviceLockedError(RuntimeError):
    """Raised when a device is already locked by another operation."""


class DeviceLock:
    """A non-blocking exclusive lock on a single device."""

    def __init__(self, state_dir: Path, device_name: str) -> None:
        self.device_name = device_name
        self.path = Path(state_dir) / "locks" / f"{device_name}.lock"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = None

    def __enter__(self) -> DeviceLock:
        # In-process check first: a second acquisition from the same process
        # must fail, even though flock would allow it.
        with _held_lock:
            if self.device_name in _held:
                raise DeviceLockedError(
                    f"device {self.device_name!r} is already locked by this "
                    f"process"
                )
            _held[self.device_name] = 1

        # Cross-process check.
        try:
            self._fh = self.path.open("a+")
            try:
                fcntl.flock(
                    self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                )
            except BlockingIOError as exc:
                self._fh.close()
                self._fh = None
                raise DeviceLockedError(
                    f"device {self.device_name!r} is locked by another "
                    f"process ({self.path})"
                ) from exc
        except DeviceLockedError:
            with _held_lock:
                _held.pop(self.device_name, None)
            raise
        except Exception:
            with _held_lock:
                _held.pop(self.device_name, None)
            raise

        return self

    def __exit__(self, *_: object) -> None:
        try:
            if self._fh is not None:
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._fh.close()
                    self._fh = None
        finally:
            with _held_lock:
                _held.pop(self.device_name, None)


@contextmanager
def device_lock(state_dir: Path, device_name: str) -> Iterator[DeviceLock]:
    """Context manager for ``DeviceLock``. See class docstring."""
    lock = DeviceLock(state_dir, device_name)
    with lock:
        yield lock
