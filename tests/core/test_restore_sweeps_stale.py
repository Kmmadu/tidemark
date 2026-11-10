"""apply_restore sweeps stale pending rows before the unresolved-attempt check."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import FetchResult
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import (
    UnverifiedAttemptError,
    apply_restore,
    plan_restore,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.restore_attempts import AttemptOutcome, RestoreAttemptsRepo
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"
CONFIG3 = "hostname r3\n"


def _setup(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    migrate(db)
    repo = ConfigRepo(tmp_path / "configs")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    device = DeviceRepo(db).add(Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    profile = ProfileRegistry().get("cisco_ios")
    for text in (CONFIG1, CONFIG2, CONFIG3):
        with patch.object(engine_mod.Driver, "fetch",
                          return_value=FetchResult(text=text)):
            backup_and_persist(
                device, profile, Credentials("u", "p"),
                db, repo, state_dir=state_dir, retries=0,
            )
    return db, repo, device, profile, state_dir


def _plan(db, repo, device, profile):
    snaps = SnapshotRepo(db).list_for_device(device.id)
    target = snaps[-1]
    return plan_restore(
        device, profile, target.id or 0, db, repo, current_text=CONFIG3,
    )


def _fake_conn(expected_post: str) -> MagicMock:
    """A ConnectHandler double that returns a plausible output for each command."""
    fake = MagicMock()

    def _send(cmd: str, **_kwargs) -> str:
        if cmd == "show running-config":
            return expected_post
        return ""

    fake.send_command.side_effect = _send
    return fake


def test_stale_pending_swept_and_refused(tmp_path: Path) -> None:
    """A pending row older than 10 minutes is swept to unverified, and the
    refusal fires — even though the caller never called sweep_stale()."""
    db, repo, device, profile, state_dir = _setup(tmp_path)

    # Write a `pending` row 15 minutes old — simulating a crashed GUI.
    attempt_repo = RestoreAttemptsRepo(db)
    stale = attempt_repo.begin(device.id, None, "kmtech", "hash")
    db.conn.execute(
        "UPDATE restore_attempts SET started_at_utc = ? WHERE id = ?",
        ((datetime.now(UTC) - timedelta(minutes=15)).isoformat(), stale.id),
    )

    plan = _plan(db, repo, device, profile)
    fake = _fake_conn(plan.expected_post_text)

    with patch("tidemark.core.driver.Driver.fetch_live",
               return_value=FetchResult(text=CONFIG3)), \
         patch("tidemark.core.restore.ConnectHandler", return_value=fake):
        with pytest.raises(UnverifiedAttemptError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                Credentials("u", "p"), db, repo, state_dir=state_dir,
            )

    # The row is now `unverified`, not `pending`.
    row = db.conn.execute(
        "SELECT outcome FROM restore_attempts WHERE id = ?", (stale.id,),
    ).fetchone()
    assert row["outcome"] == AttemptOutcome.UNVERIFIED.value


def test_fresh_pending_is_not_swept(tmp_path: Path) -> None:
    """A pending row under 10 minutes old is not swept and does not refuse."""
    db, repo, device, profile, state_dir = _setup(tmp_path)

    attempt_repo = RestoreAttemptsRepo(db)
    recent = attempt_repo.begin(device.id, None, "kmtech", "hash")
    # started_at_utc is `now` — do not modify it.

    plan = _plan(db, repo, device, profile)
    fake = _fake_conn(plan.expected_post_text)

    with patch("tidemark.core.driver.Driver.fetch_live",
               return_value=FetchResult(text=CONFIG3)), \
         patch("tidemark.core.restore.ConnectHandler", return_value=fake):
        outcome = apply_restore(
            plan, plan.confirm_token, plan.high_risk_codes,
            Credentials("u", "p"), db, repo, state_dir=state_dir,
        )

    assert outcome is AttemptOutcome.SUCCESS
    # The original row is still `pending` (not swept).
    row = db.conn.execute(
        "SELECT outcome FROM restore_attempts WHERE id = ?", (recent.id,),
    ).fetchone()
    assert row["outcome"] == AttemptOutcome.PENDING.value
