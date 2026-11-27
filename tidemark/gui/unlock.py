"""Shared unlock-and-retry helpers for GUI actions that need an unlocked store.

See previous versions for the full flow. This is the version with the
``attr=`` kwarg on ``guarded()`` and the fail-loud getattr.

- ``RetryOnce`` — one retry per action.
- ``guarded(page, worker, slot, attr="_worker")`` — bind worker; drop the
  call if ``worker is not getattr(page, attr)``. A wrong ``attr`` raises
  ``AttributeError`` at call time; it does not silently drop signals. That
  is deliberate: a typo in ``attr`` is a bug that should fail loudly.
- ``run_with_unlock(...)`` — synchronous callers only.
- ``park_worker(worker, parked)`` — disposal; the disconnect is defence in
  depth, the guard is the correctness.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from typing import Any, TypeVar

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QMessageBox, QWidget

Unlocker = Callable[[QWidget | None], bool]

T = TypeVar("T")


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
    ``AttributeError`` rather than silently doing nothing. This makes a
    typo in ``attr`` a loud failure at test time, not a silent UI hang at
    runtime.

    Pages with more than one concurrent worker pass a different ``attr``:
    ``"_backup_worker"``, ``"_test_worker"``, ``"_refresh_worker"``,
    ``"_restore_worker"``.
    """
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        current = getattr(page, attr)  # raises AttributeError on a typo
        if worker is not current:
            return None
        return slot(*args, **kwargs)

    return _wrapped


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
    """Synchronous ``action()`` with retry-once. Not for workers."""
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
