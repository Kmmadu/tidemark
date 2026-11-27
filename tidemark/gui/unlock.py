"""Shared unlock-and-retry helpers for GUI actions that need an unlocked store.

Helpers:

- ``RetryOnce`` — one retry per action. Either the caller creates one for
  their own flow (page-level, for worker-driven signals) or ``run_with_unlock``
  creates one for its own single synchronous retry. The two are independent
  because they protect different call stacks.

- ``guarded(page, worker, slot, attr="_worker")`` — bind worker; drop the
  call if ``worker is not getattr(page, attr)``. A wrong ``attr`` raises
  ``AttributeError`` at call time; it does not silently drop signals.

- ``create_passphrase(parent, store) -> bool`` — the shared create-new-file
  flow: two masked prompts, mismatch re-prompts, empty rejected. On success
  calls ``store.create(passphrase)`` and returns True. Used by
  ``MainWindow.ensure_unlocked`` when the file is missing and by
  ``CredentialsDialog._create_passphrase``. Both callers share the flow so
  the "what does a valid new passphrase look like" answer is in one place.

- ``run_with_unlock(action, unlocker, parent)`` — synchronous ``action()``
  with a single retry after a successful unlock. Not for worker-driven
  actions; those use ``RetryOnce`` + ``guarded`` in the worker's ``locked``
  slot.

- ``park_worker(worker, parked)`` — disposal; the disconnect is defence in
  depth, the guard is the correctness.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from typing import Any, TypeVar

from PySide6.QtCore import QObject
from PySide6.QtWidgets import (
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QWidget,
)

Unlocker = Callable[[QWidget | None], bool]

T = TypeVar("T")

# Bounded so a stuck create flow cannot loop forever. The dialog can always
# be cancelled by the user; this is a safety net for a hypothetical
# automated caller that ignores the cancel signal.
_CREATE_MAX_MISMATCHES = 10


class RetryOnce:
    """A per-action guard that allows exactly one retry."""

    __slots__ = ("_used",)

    def __init__(self) -> None:
        self._used = False

    def take(self) -> bool:
        if self._used:
            return False
        self._used = True
        return True


def guarded(
    page: Any,
    worker: QObject,
    slot: Callable[..., Any],
    attr: str = "_worker",
) -> Callable[..., Any]:
    """Bind ``worker`` to ``slot``; drop the call if ``worker`` is not the
    page's current worker under attribute name ``attr``.

    The ``attr`` name is looked up with no default. If a page does not
    define the attribute, the first signal emission raises
    ``AttributeError`` rather than silently doing nothing.
    """
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        current = getattr(page, attr)  # raises AttributeError on a typo
        if worker is not current:
            return None
        return slot(*args, **kwargs)

    return _wrapped


def create_passphrase(parent: QWidget | None, store: Any) -> bool:
    """Prompt twice for a new passphrase; on success write the file.

    Mismatch re-prompts (up to ``_CREATE_MAX_MISMATCHES``), empty is
    rejected at prompt time, and cancel returns False without writing
    anything. ``store`` must have a ``create(passphrase)`` method; that is
    ``EncryptedFileStore``.

    Returns True only after ``store.create()`` returns without raising —
    i.e. the file exists on disk and is readable by ``store``.
    """
    for _ in range(_CREATE_MAX_MISMATCHES):
        new1, ok = QInputDialog.getText(
            parent, "Create passphrase", "Passphrase:",
            QLineEdit.EchoMode.Password, "",
        )
        if not ok:
            return False
        if not new1:
            continue
        new2, ok = QInputDialog.getText(
            parent, "Create passphrase", "Confirm passphrase:",
            QLineEdit.EchoMode.Password, "",
        )
        if not ok:
            return False
        if new1 != new2:
            QMessageBox.warning(
                parent, "Mismatch", "Passphrases do not match. Try again."
            )
            continue
        try:
            store.create(new1)
        except ValueError as exc:
            # File exists or empty: both are caller errors, not transient.
            QMessageBox.warning(parent, "Create failed", str(exc))
            return False
        return True
    QMessageBox.warning(
        parent, "Cancelled",
        "Too many mismatch attempts. No passphrase was created.",
    )
    return False


def park_worker(worker: QObject | None, parked: list) -> None:
    """Park a worker for disposal. Disconnect is best-effort; the guard is
    the correctness."""
    if worker is None:
        return
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        for sig_name in ("progress", "finished_one", "finished_all", "failed", "locked"):
            try:
                getattr(worker, sig_name).disconnect()
            except (RuntimeError, TypeError):
                pass
        try:
            worker.done.disconnect()
        except (RuntimeError, TypeError):
            pass

    def _on_done() -> None:
        if worker in parked:
            parked.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        worker.done.connect(_on_done)
    parked.append(worker)


def run_with_unlock(
    action: Callable[[], T | None],
    *,
    unlocker: Unlocker | None,
    parent: QWidget | None,
    locked_message: str = "the credential store is locked",
) -> bool:
    """Synchronous ``action()`` with retry-once after a successful unlock.

    The ``RetryOnce`` here guards ``run_with_unlock``'s own call to the
    action: the first call is the attempt, the second is the retry after
    the unlock. It is distinct from any caller-owned ``RetryOnce`` used
    for worker signals — the caller's guard covers "one retry per user
    action", this one covers "this helper retries exactly once".

    Not for actions that start a ``BackupWorker``/``RestoreWorker``.
    """
    guard = RetryOnce()

    if action():
        return True

    if unlocker is None:
        QMessageBox.warning(parent, "Credentials locked", locked_message)
        return False

    if not unlocker(parent):
        return False

    if not guard.take():
        return False

    return bool(action())
