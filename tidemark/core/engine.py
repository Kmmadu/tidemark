"""
tidemark.core.engine
────────────────────
High-level operations: ``run_backup`` for one device, ``run_many`` for many.

``BackupRunner`` is the interface the GUI (M3) will call. ``DirectBackupRunner``
runs backups in worker threads and emits ``ProgressEvent``s. M4 will add a
``DaemonBackupRunner`` that enqueues commands for ``tidemarkd`` without
changing the GUI.

M3.1-4 B:
- ``run_many`` and ``DirectBackupRunner`` take a required ``CredentialProvider``
  and resolve per device via ``resolve_credentials(device, provider)``.
  ``run_backup`` still takes a ``Credentials`` — the resolver lives at the
  edge. There is no optional-parameter fallback; ``--use-env-credentials``
  wraps ``read_credentials()`` in a ``StaticCredentialProvider``.

M3.1-4g:
- ``run_backup`` accepts an optional ``redactor``. When supplied (the
  ``store_raw=false`` path), it is applied to the normalised text **before**
  hashing and diffing, and to ``previous_text`` before diffing so that
  toggling ``store_raw`` from true to false cannot leak an old raw secret
  into ``result.diff``.
- When ``redactor`` is supplied, ``run_backup`` refuses to produce a result
  if the pre-redaction text already contains ``REDACTED_MARKER`` — a device
  that has that literal string in its config is not safe to store, even
  redacted. With ``redactor=None`` (``store_raw=true``) the check is skipped:
  raw backups are a faithful copy and are never refused on marker grounds.
- Hash rule: with ``redactor is None`` the result carries ``norm.sha256``
  unchanged (bit-for-bit identical to pre-4g behaviour). With a redactor
  the result carries ``hashlib.sha256(redacted_text.encode("utf-8"))``,
  which is the same algorithm ``normalise`` uses over its own text — so a
  secret-free config produces the same hash with or without a redactor.

M3.1-4g-2:
- Fail closed. When ``redactor`` is supplied and the device's profile is not
  in ``REDACTION_COVERED_PROFILES``, ``run_backup`` returns FAILED before
  constructing the ``Driver`` — the device is never contacted.

M3.1-4h:
- ``run_many`` re-raises ``CredentialStoreLocked`` (imported from
  ``tidemark.core.credentials``; **not** from store — the frozen rule is
  that core never imports store). Without this, a locked store would become
  N per-device "unexpected error: the credential store is locked" results
  instead of one typed signal. The GUI catches it once and shows one unlock
  dialog. Other in-flight futures complete normally; their results are
  discarded because the whole run aborts, which is correct — the store was
  never unlocked, so nothing persisted.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Protocol

from tidemark.core.credentials import (
    CredentialNotFound,
    CredentialProvider,
    Credentials,
    CredentialStoreLocked,
    resolve_credentials,
)
from tidemark.core.diffing import unified_diff
from tidemark.core.driver import Driver, DriverAuthError, DriverError
from tidemark.core.models import (
    BackupResult,
    Device,
    RunStatus,
    VendorProfile,
)
from tidemark.core.normalise import normalise
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.progress import ProgressEvent, ProgressPhase
from tidemark.core.redact import (
    REDACTED_MARKER,
    REDACTION_COVERED_PROFILES,
    contains_redaction_marker,
)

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
    except Exception:  # noqa: BLE001 - never let progress break the backup
        logger.exception("progress callback raised")


def run_backup(
    device: Device,
    profile: VendorProfile,
    credentials: Credentials,
    *,
    previous_text: str | None = None,
    redactor: Callable[[str], str] | None = None,
    retries: int = 2,
    backoff_seconds: float = 1.0,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> BackupResult:
    """Back up one device.

    When ``redactor`` is supplied, it is applied after ``normalise`` and
    before hashing and diffing. ``previous_text`` is also redacted before
    diffing so a ``store_raw`` toggle from true to false does not leak an
    old raw secret into ``result.diff``.

    When ``redactor`` is supplied and the profile is not in
    ``REDACTION_COVERED_PROFILES``, this refuses before any fetch: a
    redacted snapshot of a profile with no audited rules is worse than no
    snapshot at all. See ``REDACTION_COVERED_PROFILES`` for the list.
    """
    started = _now_utc()

    # Fail closed: no redactor means raw backup (store_raw=true), which is
    # always allowed. A redactor means store_raw=false, which requires the
    # profile to be in the covered set. Checked here, before the Driver is
    # constructed, so the device is never contacted on an uncovered profile.
    if redactor is not None and profile.id not in REDACTION_COVERED_PROFILES:
        msg = (
            f"no redaction rules for profile {profile.id!r}; "
            f"set store_raw=true or use a covered profile"
        )
        logger.warning("backup refused for %s: %s", device.display_name(), msg)
        _emit(on_progress, device, ProgressPhase.FAILED, msg)
        return BackupResult(
            device=device,
            status=RunStatus.FAILED,
            started_at_utc=started,
            finished_at_utc=_now_utc(),
            error=msg,
        )

    driver = Driver(device, profile, credentials)

    last_error: str | None = None
    raw: str | None = None
    for attempt in range(1, retries + 2):
        if cancel_event is not None and cancel_event.is_set():
            return BackupResult(
                device=device, status=RunStatus.FAILED,
                started_at_utc=started, finished_at_utc=_now_utc(),
                error="cancelled before fetch",
            )
        _emit(on_progress, device, ProgressPhase.CONNECTING if attempt == 1 else ProgressPhase.FETCHING)
        try:
            raw = driver.fetch().text
            break
        except DriverAuthError as exc:
            last_error = str(exc)
            logger.warning(
                "backup authentication failed for %s: %s",
                device.display_name(), exc,
            )
            break
        except DriverError as exc:
            last_error = str(exc)
            logger.warning(
                "backup attempt %d/%d failed for %s: %s",
                attempt, retries + 1, device.display_name(), exc,
            )
            if attempt < retries + 1:
                time.sleep(backoff_seconds * attempt)

    if raw is None:
        _emit(on_progress, device, ProgressPhase.FAILED, last_error or "unknown error")
        return BackupResult(
            device=device,
            status=RunStatus.FAILED,
            started_at_utc=started,
            finished_at_utc=_now_utc(),
            error=last_error or "unknown error",
        )

    _emit(on_progress, device, ProgressPhase.NORMALISING)
    norm = normalise(raw, profile.volatile_patterns)

    if redactor is not None and contains_redaction_marker(norm.text):
        msg = (
            f"refusing to store backup for {device.display_name()}: "
            f"normalised config already contains {REDACTED_MARKER!r}"
        )
        logger.warning(msg)
        _emit(on_progress, device, ProgressPhase.FAILED, msg)
        return BackupResult(
            device=device,
            status=RunStatus.FAILED,
            started_at_utc=started,
            finished_at_utc=_now_utc(),
            error=msg,
        )

    stored_text = norm.text
    if redactor is not None:
        stored_text = redactor(norm.text)

    previous_for_diff = previous_text
    if redactor is not None and previous_text is not None:
        previous_for_diff = redactor(previous_text)

    diff_text: str | None = None
    changed = False
    if previous_for_diff is not None and previous_for_diff != stored_text:
        diff_text = unified_diff(
            previous_for_diff,
            stored_text,
            from_label=f"{device.display_name()}_previous",
            to_label=f"{device.display_name()}_current",
        )
        changed = True

    if redactor is None:
        stored_sha = norm.sha256
    else:
        stored_sha = hashlib.sha256(stored_text.encode("utf-8")).hexdigest()

    status = RunStatus.SUCCESS if changed or previous_text is None else RunStatus.UNCHANGED
    _emit(on_progress, device, ProgressPhase.DONE)
    return BackupResult(
        device=device,
        status=status,
        started_at_utc=started,
        finished_at_utc=_now_utc(),
        normalised_text=stored_text,
        sha256=stored_sha,
        diff=diff_text,
        changed=changed,
    )


def run_many(
    devices: Iterable[Device],
    profiles: ProfileRegistry,
    credential_provider: CredentialProvider,
    *,
    max_workers: int = 5,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[BackupResult]:
    """Run ``run_backup`` for many devices in parallel.

    This is the "tester" path: no redaction, no persistence. Credentials
    resolve per device; a missing ref produces a FAILED result for that
    device only.

    A locked store (``CredentialStoreLocked``) aborts the whole run rather
    than becoming N per-device "unexpected error" results. The GUI catches
    it once and shows one unlock dialog.
    """
    device_list = list(devices)
    results: list[BackupResult] = []

    def _one(device: Device) -> BackupResult:
        profile = profiles.get(device.profile_id)
        try:
            credentials = resolve_credentials(device, credential_provider)
        except CredentialNotFound as exc:
            logger.warning(
                "backup skipped for %s: %s", device.display_name(), exc,
            )
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=_now_utc(),
                finished_at_utc=_now_utc(),
                error=str(exc),
            )
        except CredentialStoreLocked:
            # A locked store aborts the whole run. The GUI shows one unlock
            # dialog, not N failures.
            raise
        return run_backup(
            device, profile, credentials,
            on_progress=on_progress, cancel_event=cancel_event,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_one, d): d for d in device_list}
        for fut in as_completed(futures):
            device = futures[fut]
            try:
                results.append(fut.result())
            except CredentialStoreLocked:
                # Propagate to the caller. Any other in-flight futures
                # complete normally; their results are discarded because the
                # run aborts. That is correct — the store was never unlocked,
                # so nothing persisted.
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("unexpected error backing up %s", device.display_name())
                results.append(
                    BackupResult(
                        device=device,
                        status=RunStatus.FAILED,
                        started_at_utc=_now_utc(),
                        finished_at_utc=_now_utc(),
                        error=f"unexpected error: {exc}",
                    )
                )
    return results


class BackupRunner(Protocol):
    """Interface used by the GUI (M3) and CLI (M1c) to run backups.

    M1 ships ``DirectBackupRunner``. M4 will add a ``DaemonBackupRunner``
    that enqueues a command for the daemon without changing the GUI.
    """

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BackupResult: ...

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]: ...


class DirectBackupRunner:
    """A ``BackupRunner`` that runs backups in worker threads.

    The "tester" path: no redaction, no persistence. Used by Test
    connection. ``PersistingBackupRunner`` in ``tidemark.store.runner`` is
    what the GUI Backup buttons use.
    """

    def __init__(
        self,
        devices: list[Device],
        profiles: ProfileRegistry,
        credential_provider: CredentialProvider,
        *,
        max_workers: int = 5,
    ) -> None:
        self._devices = devices
        self._profiles = profiles
        self._credential_provider = credential_provider
        self._max_workers = max_workers

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BackupResult:
        try:
            credentials = resolve_credentials(device, self._credential_provider)
        except CredentialNotFound as exc:
            logger.warning(
                "backup skipped for %s: %s", device.display_name(), exc,
            )
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=_now_utc(),
                finished_at_utc=_now_utc(),
                error=str(exc),
            )
        # CredentialStoreLocked propagates from resolve_credentials to the
        # caller (BackupWorker catches it and emits ``locked``).
        return run_backup(
            device, self._profiles.get(device.profile_id), credentials,
            on_progress=on_progress, cancel_event=cancel_event,
        )

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]:
        return run_many(
            self._devices,
            self._profiles,
            self._credential_provider,
            max_workers=self._max_workers,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
