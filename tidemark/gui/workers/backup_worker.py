"""
Runs backups off the GUI thread via ``QThreadPool``.

Uses the ``BackupRunner`` protocol exactly as M2a shipped it. ``DirectBackupRunner``
is passed by default; M4's ``DaemonBackupRunner`` will be a drop-in.

M3.1-4h:
- New ``locked`` signal. When the runner raises ``CredentialStoreLocked``
  (file-backend store not yet unlocked), the worker emits ``locked`` and
  ``done`` — not ``failed``. The page that created the worker connects
  ``locked`` to a handler that calls ``MainWindow.ensure_unlocked`` and
  retries the run exactly once. Emitting ``failed`` here would show one
  error per device; the whole run is aborted and retried as a unit instead.

M3.1-4h-3c:
- ``_safe_emit`` swallows ``RuntimeError`` from a signal whose underlying
  ``QObject`` has been deleted. When the user kills the GUI (Ctrl-C, or
  closing the window) while a pool thread is running, ``QApplication``
  destruction deletes ``_Signals``; the pool thread's final emit raises
  ``RuntimeError: Signal source has been deleted`` and prints a traceback.
  There is no receiver left to act on it, so the only useful behaviour is
  to stop the thread cleanly. This affects every emit in ``_go`` —
  ``finished_one`` / ``finished_all``, ``failed`` and ``done``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from tidemark.core.credentials import CredentialStoreLocked
from tidemark.core.engine import BackupRunner
from tidemark.core.models import BackupResult, Device
from tidemark.core.progress import ProgressEvent


def _safe_emit(sig: Signal, *args: object) -> bool:
    """Emit ``sig`` unless its source object has been deleted.

    Returns True if the emit succeeded, False if the source was gone.
    The False case means the QApplication was torn down while this pool
    thread was still running; there is nothing left to deliver to, so the
    caller should stop.
    """
    try:
        sig.emit(*args)
        return True
    except RuntimeError:
        # "Signal source has been deleted". Expected on GUI teardown
        # mid-run; not an error the user can act on.
        return False


class _Signals(QObject):
    progress = Signal(ProgressEvent)
    finished_one = Signal(object)   # BackupResult
    finished_all = Signal(list)     # list[BackupResult]
    failed = Signal(str)
    locked = Signal()
    done = Signal()


class _Runnable(QRunnable):
    def __init__(self, fn: Callable[[], None]) -> None:
        super().__init__()
        self._fn = fn

    def run(self) -> None:  # noqa: D401 - QRunnable
        self._fn()


class BackupWorker(QObject):
    """Public façade: create, connect to signals, call ``run_one`` / ``run_all``."""

    def __init__(self, runner: BackupRunner, device: Device | None = None) -> None:
        super().__init__()
        self._runner = runner
        self._device = device
        self._cancel = threading.Event()
        self._signals = _Signals()

    @property
    def progress(self):  # noqa: ANN201
        return self._signals.progress

    @property
    def finished_one(self):  # noqa: ANN201
        return self._signals.finished_one

    @property
    def finished_all(self):  # noqa: ANN201
        return self._signals.finished_all

    @property
    def failed(self):  # noqa: ANN201
        return self._signals.failed

    @property
    def locked(self):  # noqa: ANN201
        return self._signals.locked

    @property
    def done(self):  # noqa: ANN201
        return self._signals.done

    def cancel(self) -> None:
        self._cancel.set()

    def run_one(self) -> None:
        device = self._device
        if device is None:
            _safe_emit(self._signals.failed, "no device")
            return

        def _go() -> None:
            try:
                result = self._runner.run_one(
                    device,
                    on_progress=self._signals.progress.emit,
                    cancel_event=self._cancel,
                )
                if not _safe_emit(self._signals.finished_one, result):
                    return
            except CredentialStoreLocked:
                if not _safe_emit(self._signals.locked):
                    return
            except Exception as exc:  # noqa: BLE001
                if not _safe_emit(self._signals.failed, str(exc)):
                    return
            finally:
                _safe_emit(self._signals.done)

        QThreadPool.globalInstance().start(_Runnable(_go))

    def run_all(self) -> None:
        def _go() -> None:
            try:
                results: list[BackupResult] = self._runner.run_all(
                    on_progress=self._signals.progress.emit,
                    cancel_event=self._cancel,
                )
                if not _safe_emit(self._signals.finished_all, results):
                    return
            except CredentialStoreLocked:
                if not _safe_emit(self._signals.locked):
                    return
            except Exception as exc:  # noqa: BLE001
                if not _safe_emit(self._signals.failed, str(exc)):
                    return
            finally:
                _safe_emit(self._signals.done)

        QThreadPool.globalInstance().start(_Runnable(_go))
