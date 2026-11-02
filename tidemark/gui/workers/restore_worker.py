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
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from tidemark.core.credentials import Credentials
from tidemark.core.restore import RestoreError, RestorePlan, apply_restore
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.restore_attempts import AttemptOutcome


class _Signals(QObject):
    progress = Signal(str)
    finished = Signal(object)   # AttemptOutcome
    failed = Signal(str)        # error message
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
        acknowledge_unverified_ids: list[int] | None = None,
    ) -> None:
        super().__init__()
        self._plan = plan
        self._typed_token = typed_token
        self._acknowledged = acknowledged
        self._credentials = credentials
        self._db = db
        self._config_repo = config_repo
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
                    acknowledge_unverified_ids=self._acknowledge_unverified_ids,
                    on_progress=self._signals.progress.emit,
                )
                self._signals.finished.emit(outcome)
            except RestoreError as exc:
                self._signals.failed.emit(str(exc))
            except Exception as exc:  # noqa: BLE001
                self._signals.failed.emit(f"unexpected error: {exc}")
            finally:
                self._signals.done.emit()

        QThreadPool.globalInstance().start(_Runnable(_go))
