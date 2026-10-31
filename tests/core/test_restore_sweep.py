"""A stale pending row is reported as unverified by sweep_stale."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from tidemark.core.models import Device
from tidemark.store.db import Database, migrate
from tidemark.store.repositories import DeviceRepo
from tidemark.store.restore_attempts import (
    AttemptOutcome,
    RestoreAttemptsRepo,
)


def test_stale_pending_becomes_unverified(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    device = DeviceRepo(db).add(Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    repo = RestoreAttemptsRepo(db)
    attempt = repo.begin(device.id or 0, None, "kmtech", "hash")

    # Simulate a process that died 15 minutes ago.
    db.conn.execute(
        "UPDATE restore_attempts SET started_at_utc = ? WHERE id = ?",
        ((datetime.now(UTC) - timedelta(minutes=15)).isoformat(), attempt.id),
    )

    swept = repo.sweep_stale()
    assert swept == 1
    unv = repo.last_unverified_for_device(device.id or 0)
    assert unv is not None
    assert unv.outcome is AttemptOutcome.UNVERIFIED
    db.close()
