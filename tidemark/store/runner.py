"""
tidemark.store.runner
─────────────────────
``PersistingBackupRunner`` — a ``BackupRunner`` that actually saves.

``DirectBackupRunner`` (in ``tidemark.core.engine``) runs ``run_backup`` and
throws the result away; it is only useful for "Test connection". The GUI's
real backup buttons must persist, which means calling
``backup_and_persist`` from ``tidemark.store.service``, which is a store-layer
concern. This module is that store-layer runner.

The two callers the GUI passes to ``MainWindow`` are:

- ``runner``: ``PersistingBackupRunner``. Used for Backup now / Backup all.
- ``tester``: ``DirectBackupRunner``. Used for Test connection, where a
  snapshot must not be written.

M3.1-4e (F2, F10):
- ``device_source`` is a callable returning the current ENABLED devices, so
  devices added, edited or enabled after construction are picked up.
- ``run_all`` filters disabled devices out of the list up front and
  returns results for enabled devices only.
- A ``CredentialNotFound`` produces a FAILED result AND a FAILED run row
  (via ``record_failed_run``), with no retry.
- A busy device (``DeviceLockedError`` from ``backup_and_persist``) produces
  a FAILED "busy" result; no retry.
- ``cancel_event`` is checked between devices. A device in progress is not
  interrupted; ``backup_and_persist`` is not asked to honour it today.
- Results come back in ``device_source()`` order, not completion order.

M3.1-4e-fix:
- ``gui/app.py`` constructs both runners via ``build_runners`` and passes
  ``tester=`` to ``MainWindow``. Without this, GUI Backup now / Backup all
  used the tester path and never wrote snapshots, despite the 4e runner
  existing.
- ``run_all`` no longer returns a FAILED "disabled" result for disabled
  devices; it filters them out before dispatch. This matches the contract
  that ``device_source`` returns enabled devices and makes the disabled
  case a non-event rather than a per-device failure.
- Removed the redundant ``index_of`` dict and the production ``assert``
  that guarded against a wiring bug. Under the new indexing every entry is
  filled by construction; the trailing comprehension cannot drop an entry.

M3.1-4h:
- ``run_all`` re-raises ``CredentialStoreLocked`` (imported from
  ``tidemark.core.credentials``; **not** from store — the frozen rule is
  that core never imports store). Without this, a locked store would
  become N per-device "unexpected error: the credential store is locked"
  results instead of one typed signal. The GUI catches it once and shows
  one unlock dialog.
- ``run_one`` already re-raises ``CredentialStoreLocked`` because it has
  no handler for it; ``resolve_credentials`` propagates, and the worker
  catches it. No code change to ``run_one``.

Known limitation: ``backup_and_persist`` does not forward
``run_backup``'s ``on_progress`` callbacks, so the GUI only sees a start
and a finish per device, not the connect/fetch/normalise phases.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from tidemark.core.credentials import (
    CredentialNotFound,
    CredentialProvider,
    CredentialStoreLocked,
    resolve_credentials,
)
from tidemark.core.models import BackupResult, Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.progress import ProgressEvent, ProgressPhase
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import DeviceLockedError
from tidemark.store.service import backup_and_persist, record_failed_run

logger = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _emit(
    cb: Callable[[ProgressEvent], None] | None,
    device: Device,
    phase: ProgressPhase,
    message: str = "",
) -> None:
    if cb is None:
        return
    try:
        cb(ProgressEvent(device_name=device.display_name(), phase=phase, message=message))
    except Exception:  # noqa: BLE001
        logger.exception("progress callback raised")


class PersistingBackupRunner:
    """A ``BackupRunner`` that persists each backup via ``backup_and_persist``.

    See module docstring for the design contract. Takes a ``device_source``
    callable rather than a device list, so devices added, edited or enabled
    after the runner was constructed are seen on the next ``run_all``.
    """

    def __init__(
        self,
        db: Database,
        config_repo: ConfigRepo,
        profiles: ProfileRegistry,
        credential_provider: CredentialProvider,
        state_dir,
        device_source: Callable[[], list[Device]],
        *,
        max_workers: int = 5,
    ) -> None:
        self._db = db
        self._config_repo = config_repo
        self._profiles = profiles
        self._credential_provider = credential_provider
        self._state_dir = state_dir
        self._device_source = device_source
        self._max_workers = max_workers

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BackupResult:
        """Back up one device and persist. ``cancel_event`` is checked once
        before starting; between devices is ``run_all``'s concern."""
        if cancel_event is not None and cancel_event.is_set():
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=_now_utc(),
                finished_at_utc=_now_utc(),
                error="cancelled before start",
            )

        started = _now_utc()
        _emit(on_progress, device, ProgressPhase.CONNECTING)
        try:
            credentials = resolve_credentials(device, self._credential_provider)
        except CredentialNotFound as exc:
            # Missing ref: FAILED result, one FAILED run row, no retry.
            finished = _now_utc()
            record_failed_run(
                self._db, device,
                started_at_utc=started, finished_at_utc=finished,
                error=str(exc),
            )
            _emit(on_progress, device, ProgressPhase.FAILED, str(exc))
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=finished,
                error=str(exc),
            )
        # CredentialStoreLocked propagates from resolve_credentials to the
        # caller (BackupWorker catches it and emits ``locked``). No catch
        # here — the exception means the store was never unlocked, so the
        # runner has nothing to do but let it through.

        profile = self._profiles.get(device.profile_id)
        try:
            result = backup_and_persist(
                device, profile, credentials,
                self._db, self._config_repo,
                state_dir=self._state_dir,
                retries=2,
            )
        except DeviceLockedError as exc:
            # Busy: FAILED result, no retry, no run row (the lock was never
            # taken, so no fetch happened). This mirrors what the CLI reports.
            finished = _now_utc()
            msg = f"device busy: {exc}"
            _emit(on_progress, device, ProgressPhase.FAILED, msg)
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=finished,
                error=msg,
            )

        if result.status is RunStatus.FAILED:
            _emit(on_progress, device, ProgressPhase.FAILED, result.error or "unknown")
        else:
            _emit(on_progress, device, ProgressPhase.DONE)
        return result

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]:
        """Run every enabled device in parallel; return in ``device_source()``
        order. ``cancel_event`` is checked between devices; a device in
        progress is allowed to finish. Disabled devices are filtered out
        before dispatch and produce no result.

        A locked store aborts the whole run with ``CredentialStoreLocked``;
        the GUI catches it once and shows one unlock dialog. Other in-flight
        futures complete normally; their results are discarded because the
        run aborts. That is correct — the store was never unlocked, so
        nothing persisted.
        """
        devices = [d for d in self._device_source() if d.enabled]
        results: list[BackupResult | None] = [None] * len(devices)

        def _one(idx: int, device: Device) -> None:
            if cancel_event is not None and cancel_event.is_set():
                now = _now_utc()
                results[idx] = BackupResult(
                    device=device,
                    status=RunStatus.FAILED,
                    started_at_utc=now,
                    finished_at_utc=now,
                    error="cancelled",
                )
                return
            try:
                results[idx] = self.run_one(
                    device, on_progress=on_progress, cancel_event=cancel_event,
                )
            except CredentialStoreLocked:
                # Propagate to the caller. See the docstring.
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "unexpected error backing up %s", device.display_name(),
                )
                now = _now_utc()
                results[idx] = BackupResult(
                    device=device,
                    status=RunStatus.FAILED,
                    started_at_utc=now,
                    finished_at_utc=now,
                    error=f"unexpected error: {exc}",
                )

        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            futures = [
                pool.submit(_one, idx, device)
                for idx, device in enumerate(devices)
            ]
            for f in futures:
                f.result()

        # Every entry is filled by construction (both the cancel branch and
        # the run branch set results[idx]). The comprehension below is a
        # type-checker friendly copy; it drops nothing in practice.
        return [r for r in results if r is not None]  # type: ignore[misc]
