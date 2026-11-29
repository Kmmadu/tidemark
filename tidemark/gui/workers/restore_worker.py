"""
Runs ``apply_restore`` off the GUI thread.

The ``RestoreWorker`` wraps the synchronous ``apply_restore`` call in a
``QThreadPool`` task and reports phases via Qt signals. It also exposes a
``cancel_event`` for the wizard to consult — but the underlying
``apply_restore`` does not check it mid-flight, by design. Aborting between
commands and ``write memory`` would leave the device in exactly the state
the verify-before-save design exists to make recoverable. The wizard
therefore disables Back/Cancel while the worker is running.

M3.1-5: ``acknowledge_unverified_ids`` is passed through to ``apply_restore``
so the wizard can express "I have inspected this device after a prior
unverified attempt."

M3.1-4f: ``state_dir`` is passed through to ``apply_restore`` — it is a
required keyword-only argument there, and forgetting it raised ``TypeError``
before any SSH happened (F3). ``DeviceLockedError`` is caught explicitly
and reported as "device busy", because it is not a ``RestoreError`` and
would otherwise be reported as "unexpected error".

M3.1-4h: new ``locked`` signal for ``CredentialStoreLocked``. The wizard
connects it to ``MainWindow.ensure_unlocked`` and retries the restore
exactly once. Emitting ``failed`` here would show the restore as a plain
error instead of prompting for the passphrase.

M3.1-4h-3c: ``_safe_emit`` swallows ``RuntimeError: Signal source has been
deleted`` from a GUI torn down mid-apply. Same rationale as
``backup_worker.py``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from tidemark.core.credentials import Credentials, CredentialStoreLocked
from tidemark.core.restore import RestoreError, RestorePlan, apply_restore
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import DeviceLockedError
from tidemark.store.restore_attempts import AttemptOutcome


def _safe_emit(sig: Signal, *args: object) -> bool:
    """Emit ``sig`` unless its source object has been deleted."""
    try:
        sig.emit(*args)
        return True
    except RuntimeError:
        return False


class _Signals(QObject):
    progress = Signal(str)
    finished = Signal(object)   # AttemptOutcome
    failed = Signal(str)        # error message
    locked = Signal()
    done = Signal()


class _Runnable(QRunnable):
    def __init__(self, fn: Callable[[], None]) -> None:
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        self._fn()


class RestoreWorker(QObject):
    """Create, connect signals, call ``start``. One shot per instance."""

    def __init__(
        self,
        plan: RestorePlan,
        typed_token: str,
        acknowledged: list[str],
        credentials: Credentials,
        db: Database,
        config_repo: ConfigRepo,
        *,
        state_dir: Path,
        acknowledge_unverified_ids: list[int] | None = None,
    ) -> None:
        super().__init__()
        self._plan = plan
        self._typed_token = typed_token
        self._acknowledged = acknowledged
        self._credentials = credentials
        self._db = db
        self._config_repo = config_repo
        self._state_dir = state_dir
        self._acknowledge_unverified_ids = acknowledge_unverified_ids or []
        self._cancel = threading.Event()
        self._signals = _Signals()

    @property
    def progress(self):  # noqa: ANN201
        return self._signals.progress

    @property
    def finished(self):  # noqa: ANN201
        return self._signals.finished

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
        # Advisory only: apply_restore does not check this mid-flight.
        self._cancel.set()

    def start(self) -> None:
        def _go() -> None:
            try:
                outcome: AttemptOutcome = apply_restore(
                    self._plan,
                    self._typed_token,
                    self._acknowledged,
                    self._credentials,
                    self._db,
                    self._config_repo,
                    state_dir=self._state_dir,
                    acknowledge_unverified_ids=self._acknowledge_unverified_ids,
                    on_progress=self._signals.progress.emit,
                )
                if not _safe_emit(self._signals.finished, outcome):
                    return
            except CredentialStoreLocked:
                if not _safe_emit(self._signals.locked):
                    return
            except DeviceLockedError as exc:
                if not _safe_emit(self._signals.failed, f"device busy: {exc}"):
                    return
            except RestoreError as exc:
                if not _safe_emit(self._signals.failed, str(exc)):
                    return
            except Exception as exc:  # noqa: BLE001
                if not _safe_emit(self._signals.failed, f"unexpected error: {exc}"):
                    return
            finally:
                _safe_emit(self._signals.done)

        QThreadPool.globalInstance().start(_Runnable(_go))
