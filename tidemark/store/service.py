"""
tidemark.store.service
──────────────────────
Glue between the engine and the store.

Rules (M2a):
- A new snapshot row is created **whenever the current hash differs from the
  device's latest snapshot hash**. A→B→A produces three rows and three
  commits.
- ``UNCHANGED`` runs point at the *latest* snapshot (same id as the previous
  run's snapshot id).
- Normal snapshots go to ``<device>/running.cfg``; pre-restore snapshots
  (M2b) go to ``pre_restore/<device>/<YYYY>/<MM>/<sha>.cfg``.

M3.1:
- ``snapshots.is_redacted`` is set from ``store_raw`` at write time.
- Refuse to save a snapshot whose normalised content already contains the
  redaction marker. (M3.1-4g: this check moved into ``run_backup`` so it
  runs on the pre-redaction text; see below.)

M3.1-5b step 2:
- The whole backup operation is wrapped in a per-device lock so a concurrent
  restore cannot read a half-applied config.

M3.1-4e:
- ``record_failed_run`` centralises the "write a FAILED BackupRun row" path.
  ``PersistingBackupRunner`` uses it when credentials cannot be resolved
  (before any fetch). ``backup_and_persist`` uses it for FAILED results, so
  there is exactly one place that writes a run row per outcome class.

M3.1-4g:
- When ``store_raw=false``, ``backup_and_persist`` passes ``redactor=redact_text``
  to ``run_backup``. ``run_backup`` applies it after ``normalise``, before
  hashing and diffing. The hash recorded in ``BackupResult.sha256`` is the
  hash of the redacted text.
- When ``store_raw=true`` the redactor is ``None`` and behaviour is
  unchanged: raw backups are a faithful copy, never redacted, never refused
  on marker grounds.
- The marker check now lives in ``run_backup`` and runs only when a redactor
  is supplied. The local check was removed; the pre-redaction text is only
  available inside ``run_backup``.
- When a **new** snapshot is written, the ``BackupRun`` status recorded is
  ``SUCCESS`` regardless of ``result.status``. This matters when
  ``store_raw`` is toggled true→false and the redacted text equals the
  previous (unredacted) text: ``run_backup`` reports UNCHANGED, but a new
  snapshot with ``is_redacted=True`` was written, so UNCHANGED would point
  the run at the wrong snapshot. UNCHANGED-with-new-snapshot is recorded as
  SUCCESS.

M3.1-4g-2:
- Fail closed: when ``store_raw=false`` and the device's profile is not in
  ``REDACTION_COVERED_PROFILES``, ``run_backup`` refuses before any fetch.
  ``backup_and_persist`` records the run row via ``record_failed_run`` as
  usual, so the failure is visible in the runs list and the CLI.

M3.1-4j:
- ``backup_and_persist`` accepts an optional ``auth_tracker`` and passes it
  to ``run_backup``. The tracker limits per-ref failed logins within a run;
  the CLI and the persisting runner share one across all devices of a
  user-initiated action. The persisted cross-process cooldown is an M4
  prerequisite, not this patch.

M3.1-4j-fix:
- The parameter is now ``auth_ticket`` (an ``AuthTicket`` from
  ``AuthFailureTracker.begin``), not ``auth_tracker``. The caller owns the
  ticket and releases it in a ``finally``: ``DeviceLockedError`` is raised
  here, before ``run_backup`` is entered, so ``run_backup`` cannot release
  the ticket for that path.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from pathlib import Path

from tidemark.core.credentials import Credentials
from tidemark.core.engine import AuthTicket, run_backup
from tidemark.core.models import (
    BackupResult,
    BackupRun,
    Device,
    RunStatus,
    Snapshot,
    VendorProfile,
)
from tidemark.core.redact import redact_text
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import device_lock
from tidemark.store.repositories import RunRepo, SettingsRepo, SnapshotRepo

logger = logging.getLogger(__name__)


def record_failed_run(
    db: Database,
    device: Device,
    *,
    started_at_utc: datetime,
    finished_at_utc: datetime,
    error: str,
) -> None:
    """Write a FAILED ``BackupRun`` row for ``device``.

    Used by :func:`backup_and_persist` for FAILED results, and by
    :class:`~tidemark.store.runner.PersistingBackupRunner` for the
    pre-fetch ``CredentialNotFound`` case (where ``backup_and_persist`` is
    never reached). This is the single place a FAILED run row is written,
    so a future change to run bookkeeping only happens here.
    """
    if device.id is None:
        # Nothing to record against; the caller is doing something wrong.
        logger.warning(
            "record_failed_run called with device.id None for %s",
            device.display_name(),
        )
        return
    RunRepo(db).add(
        BackupRun(
            device_id=device.id,
            started_at_utc=started_at_utc,
            finished_at_utc=finished_at_utc,
            status=RunStatus.FAILED,
            error=error,
            snapshot_id=None,
        )
    )


def backup_and_persist(
    device: Device,
    profile: VendorProfile,
    credentials: Credentials,
    db: Database,
    config_repo: ConfigRepo,
    *,
    state_dir: Path,
    previous_text: str | None = None,
    retries: int = 2,
    auth_ticket: AuthTicket | None = None,
) -> BackupResult:
    """Run a backup, persist the snapshot, record the run.

    The device lock is acquired for the whole operation. A backup that
    cannot get the lock raises ``DeviceLockedError`` — the caller reports
    "device busy" rather than reading a half-applied config.

    On the ``store_raw=false`` path the result's ``sha256`` is the hash of
    the redacted text, and the diff is between two redacted texts (both the
    previous snapshot read from git and the current fetch). ``store_raw`` is
    read once, inside the lock, before ``run_backup`` is called.

    When ``auth_ticket`` is supplied, ``run_backup`` records the fetch
    outcome on it, so the caller can skip the remaining devices of a ref
    after two auth failures. A fresh tracker per user-initiated action; the
    CLI passes one across the whole ``--all`` loop, and
    ``PersistingBackupRunner.run_all`` constructs one per call. The caller
    obtained the ticket from ``begin`` and releases it in its own ``finally``
    (this function can raise ``DeviceLockedError`` before ``run_backup``).
    """
    if device.id is None:
        raise ValueError("device.id is required; add the device to the repo first")

    with device_lock(state_dir, device.name):
        snapshot_repo = SnapshotRepo(db)
        run_repo = RunRepo(db)

        # Read store_raw once inside the lock: it must be stable for the
        # whole operation.
        store_raw = (
            SettingsRepo(db).get("store_raw") or "true"
        ).lower() == "true"
        redactor = None if store_raw else redact_text

        if previous_text is None:
            latest = snapshot_repo.latest_for_device(device.id)
            if latest is not None and latest.path:
                try:
                    previous_text = config_repo.current_content(device.name)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cannot read previous snapshot: %s", exc)

        result = run_backup(
            device, profile, credentials,
            previous_text=previous_text,
            redactor=redactor,
            retries=retries,
            auth_ticket=auth_ticket,
        )

        # FAILED result: one code path writes the run row.
        if result.status is RunStatus.FAILED:
            record_failed_run(
                db,
                device,
                started_at_utc=result.started_at_utc,
                finished_at_utc=result.finished_at_utc or datetime.now(UTC),
                error=result.error or "unknown error",
            )
            return result

        snapshot_id: int | None = None
        created_new_snapshot = False
        if result.status in (RunStatus.SUCCESS, RunStatus.UNCHANGED) and result.sha256:
            latest = snapshot_repo.latest_for_device(device.id)
            taken = result.finished_at_utc or datetime.now(UTC)

            if latest is not None and latest.sha256 == result.sha256:
                snapshot_id = latest.id
            else:
                path, committed, commit_sha = config_repo.store_normal(
                    device.name, result.normalised_text or "", taken,
                )
                snap = Snapshot(
                    device_id=device.id,
                    taken_at_utc=taken,
                    sha256=result.sha256,
                    path=str(path),
                    size=len(result.normalised_text or ""),
                    kind="normal",
                    is_redacted=not store_raw,
                )
                snap.commit_sha = commit_sha
                snapshot_repo.add(snap)
                snapshot_id = snap.id
                created_new_snapshot = True
                logger.info(
                    "snapshot for %s: sha=%s committed=%s redacted=%s",
                    device.name, result.sha256[:12], committed, not store_raw,
                )

        # When a new snapshot is written, the run's recorded status is
        # SUCCESS even if run_backup returned UNCHANGED. A run that is
        # UNCHANGED must point at the latest snapshot; if we just wrote a
        # new one (the store_raw toggle case), UNCHANGED would point at the
        # wrong snapshot.
        run_status = result.status
        if created_new_snapshot:
            run_status = RunStatus.SUCCESS

        run = BackupRun(
            device_id=device.id,
            started_at_utc=result.started_at_utc,
            finished_at_utc=result.finished_at_utc,
            status=run_status,
            error=result.error,
            snapshot_id=snapshot_id,
        )
        run_repo.add(run)

        # Return the result with the (possibly upgraded) status so callers
        # that use result.status for their own bookkeeping agree with the DB.
        if run_status is not result.status:
            result = dataclasses.replace(result, status=run_status)
        return result
