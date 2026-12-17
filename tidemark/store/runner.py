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
  used the tester path and never wrote snapshots.
- ``run_all`` no longer returns a FAILED "disabled" result for disabled
  devices; it filters them out before dispatch.

M3.1-4h:
- ``run_all`` re-raises ``CredentialStoreLocked`` (from core, not store)
  so a locked store aborts the whole run, not one failure per device.

M3.1-4j:
- ``run_all`` creates one ``AuthFailureTracker`` per invocation (via the
  constructor's ``auth_tracker_factory``), passes it to ``backup_and_persist``
  so consecutive auth failures on one credential ref are limited within the
  run. A different user click creates a fresh tracker; the persisted
  cross-process cooldown is an M4 prerequisite.
- ``run_one`` accepts an optional ``auth_tracker`` so a page that calls
  ``run_one`` in a loop (Backup now per device in sequence) shares one
  tracker across the action. When ``None``, a fresh tracker is created per
  call: correct for a single device, and a page that loops must pass one in.

M3.1-4j-fix:
- ``run_one`` now actually calls ``tracker.begin`` (the 4j patch created the
  tracker and finished it, but nothing ever asked it whether to proceed, so
  the breaker was inert here). It does so BEFORE resolving credentials.
- A device the tracker refuses to start gets a FAILED result and, unless the
  run was cancelled, a FAILED run row (``record_failed_run``). The message
  never names the credential ref.
- ``run_one`` owns its ticket and releases it in a ``finally``. That covers
  ``CredentialNotFound``, ``CredentialStoreLocked`` and ``DeviceLockedError``
  (which is raised in ``backup_and_persist`` before ``run_backup`` is
  entered, so ``run_backup`` cannot release for it) and any unexpected error.

Known limitation: ``backup_and_persist`` does not forward
``run_backup``'s ``on_progress`` callbacks, so the GUI only sees a start
and a finish per device.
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
from tidemark.core.engine import OTHER, AuthFailureTracker, SkipReason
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
        auth_tracker_factory: Callable[[], AuthFailureTracker] | None = None,
    ) -> None:
        self._db = db
        self._config_repo = config_repo
        self._profiles = profiles
        self._credential_provider = credential_provider
        self._state_dir = state_dir
        self._device_source = device_source
        self._max_workers = max_workers
        self._auth_tracker_factory = auth_tracker_factory or AuthFailureTracker

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
        auth_tracker: AuthFailureTracker | None = None,
    ) -> BackupResult:
        """Back up one device and persist.

        When ``auth_tracker`` is None, a fresh tracker is created for this
        call. A caller that loops over devices for one user action must
        pass a shared tracker in, or each call gets its own and the per-ref
        breaker never trips across the loop.
        """
        if cancel_event is not None and cancel_event.is_set():
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=_now_utc(),
                finished_at_utc=_now_utc(),
                error="cancelled before start",
            )

        tracker = auth_tracker if auth_tracker is not None else self._auth_tracker_factory()
        ref = device.credential_ref or "default"

        started = _now_utc()
        ticket = tracker.begin(ref, cancel_event=cancel_event)
        if not ticket.proceed:
            # The tracker refused: another device on this credential already
            # failed to log in (or its login check never finished, or the run
            # was cancelled). Nothing was sent to the device.
            finished = _now_utc()
            msg = ticket.skip_message()
            if ticket.reason is not SkipReason.CANCELLED:
                record_failed_run(
                    self._db, device,
                    started_at_utc=started, finished_at_utc=finished,
                    error=msg,
                )
            _emit(on_progress, device, ProgressPhase.FAILED, msg)
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=finished,
                error=msg,
            )

        # Everything after ``begin`` is inside this ``try`` so that no exit can
        # leave the probe held. ``backup_and_persist`` raises
        # ``DeviceLockedError`` before ``run_backup`` is entered, so
        # ``run_backup`` cannot release the ticket for that path; this
        # ``finally`` does. A second release is a no-op.
        try:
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
            # runner has nothing to do but let it through. The ``finally``
            # below releases the probe on the way out.

            profile = self._profiles.get(device.profile_id)
            try:
                result = backup_and_persist(
                    device, profile, credentials,
                    self._db, self._config_repo,
                    state_dir=self._state_dir,
                    retries=2,
                    auth_ticket=ticket,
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
        finally:
            ticket.finish(OTHER)

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]:
        """Run every enabled device in parallel; return in ``device_source()``
        order. A fresh ``AuthFailureTracker`` per invocation; a second
        ``run_all`` (a second user click) gets a fresh tracker.

        ``cancel_event`` is checked between devices; a device in progress is
        allowed to finish. Disabled devices are filtered out before dispatch
        and produce no result.

        A locked store aborts the whole run with ``CredentialStoreLocked``;
        the GUI catches it once and shows one unlock dialog. Other in-flight
        futures complete normally; their results are discarded because the
        run aborts. That is correct — the store was never unlocked, so
        nothing persisted.
        """
        devices = [d for d in self._device_source() if d.enabled]
        results: list[BackupResult | None] = [None] * len(devices)
        tracker = self._auth_tracker_factory()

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
                    auth_tracker=tracker,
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
