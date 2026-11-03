"""apply_restore refuses while a device has an unresolved unverified attempt."""

from __future__ import annotations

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
from tidemark.store.restore_attempts import (
    AttemptOutcome,
    RestoreAttemptsRepo,
)
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"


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
    for text in (CONFIG1, CONFIG2):
        with patch.object(engine_mod.Driver, "fetch",
                          return_value=FetchResult(text=text)):
            backup_and_persist(
                device, profile, Credentials("u", "p"),
                db, repo, state_dir=state_dir, retries=0,
            )
    return db, repo, device, profile, state_dir


def _fake_conn(expected: str) -> MagicMock:
    fake = MagicMock()

    def _send(cmd: str, **_kwargs) -> str:
        if cmd == "show running-config":
            return expected
        return ""

    fake.send_command.side_effect = _send
    return fake


def test_refuses_with_unverified_present(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    attempt_repo = RestoreAttemptsRepo(db)
    unv = attempt_repo.begin(device.id, None, "kmtech", "hash")
    attempt_repo.finish(unv.id, AttemptOutcome.UNVERIFIED, "test")

    snap = SnapshotRepo(db).list_for_device(device.id)[-1]
    plan = plan_restore(
        device, profile, snap.id, db, repo, current_text=CONFIG2,
    )

    with pytest.raises(UnverifiedAttemptError):
        apply_restore(
            plan, plan.confirm_token, plan.high_risk_codes,
            Credentials("u", "p"), db, repo, state_dir=state_dir,
        )


def test_acknowledge_allows_apply(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    attempt_repo = RestoreAttemptsRepo(db)
    unv = attempt_repo.begin(device.id, None, "kmtech", "hash")
    attempt_repo.finish(unv.id, AttemptOutcome.UNVERIFIED, "test")

    snap = SnapshotRepo(db).list_for_device(device.id)[-1]
    plan = plan_restore(
        device, profile, snap.id, db, repo, current_text=CONFIG2,
    )

    with patch("tidemark.core.restore.ConnectHandler",
               return_value=_fake_conn(plan.expected_post_text)):
        outcome = apply_restore(
            plan, plan.confirm_token, plan.high_risk_codes,
            Credentials("u", "p"), db, repo,
            state_dir=state_dir,
            acknowledge_unverified_ids=[unv.id],
        )
    assert outcome is AttemptOutcome.SUCCESS


def test_resolve_makes_attempt_acknowledged(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    attempt_repo = RestoreAttemptsRepo(db)
    unv = attempt_repo.begin(device.id, None, "kmtech", "hash")
    attempt_repo.finish(unv.id, AttemptOutcome.UNVERIFIED, "test")

    resolved = attempt_repo.resolve(unv.id, "device inspected", "kmtech")
    assert resolved.outcome is AttemptOutcome.RESOLVED
    assert attempt_repo.unresolved_unverified_for_device(device.id) == []
