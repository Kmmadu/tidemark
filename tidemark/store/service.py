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
  redaction marker.

M3.1-5b step 2:
- The whole backup operation is wrapped in a per-device lock so a concurrent
  restore cannot read a half-applied config.

M3.1-4e:
- ``record_failed_run`` centralises the "write a FAILED BackupRun row" path.
  ``PersistingBackupRunner`` uses it when credentials cannot be resolved
  (before any fetch). ``backup_and_persist`` uses it for FAILED results, so
  there is exactly one place that writes a run row per outcome class.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

from tidemark.core.credentials import Credentials
from tidemark.core.engine import run_backup
from tidemark.core.models import (
    BackupResult,
    BackupRun,
    Device,
    RunStatus,
    Snapshot,
    VendorProfile,
)
from tidemark.core.redact import contains_redaction_marker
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
) -> BackupResult:
    """Run a backup, persist the snapshot, record the run.

    The device lock is acquired for the whole operation. A backup that
    cannot get the lock raises ``DeviceLockedError`` — the caller reports
    "device busy" rather than reading a half-applied config.
    """
    if device.id is None:
        raise ValueError("device.id is required; add the device to the repo first")

    with device_lock(state_dir, device.name):
        snapshot_repo = SnapshotRepo(db)
        run_repo = RunRepo(db)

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
            retries=retries,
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
        if result.status in (RunStatus.SUCCESS, RunStatus.UNCHANGED) and result.sha256:
            latest = snapshot_repo.latest_for_device(device.id)
            taken = result.finished_at_utc or datetime.now(UTC)

            store_raw = (
                SettingsRepo(db).get("store_raw") or "true"
            ).lower() == "true"

            if not store_raw and contains_redaction_marker(result.normalised_text):
                logger.warning(
                    "refusing to save snapshot for %s: content already contains "
                    "the redaction marker", device.name,
                )
            elif latest is not None and latest.sha256 == result.sha256:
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
                setattr(snap, "commit_sha", commit_sha)  # noqa: B010
                snapshot_repo.add(snap)
                snapshot_id = snap.id
                logger.info(
                    "snapshot for %s: sha=%s committed=%s redacted=%s",
                    device.name, result.sha256[:12], committed, not store_raw,
                )

        run = BackupRun(
            device_id=device.id,
            started_at_utc=result.started_at_utc,
            finished_at_utc=result.finished_at_utc,
            status=result.status,
            error=result.error,
            snapshot_id=snapshot_id,
        )
        run_repo.add(run)
        return result
