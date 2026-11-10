"""apply_restore: verify-before-save, ack list, no auto-retry."""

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
    RestoreConfirmationError,
    RestorePlanStaleError,
    apply_restore,
    plan_restore,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.restore_attempts import AttemptOutcome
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

    def run(text: str) -> None:
        with patch.object(engine_mod.Driver, "fetch",
                          return_value=FetchResult(text=text)):
            backup_and_persist(
                device, profile, Credentials("u", "p"),
                db, repo, state_dir=state_dir, retries=0,
            )

    for text in (CONFIG1, CONFIG2, CONFIG3):
        run(text)
    return db, repo, device, profile, state_dir


def _plan_with_operations(db, repo, device, profile):
    snaps = SnapshotRepo(db).list_for_device(device.id)
    target = snaps[-1]
    plan = plan_restore(
        device, profile, target.id or 0, db, repo, current_text=CONFIG3,
    )
    assert plan.status == "ready", "test setup must produce a non-empty plan"
    return plan


def test_apply_refuses_wrong_token(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    plan = _plan_with_operations(db, repo, device, profile)
    with pytest.raises(RestoreConfirmationError):
        apply_restore(
            plan, "wrong-token", plan.high_risk_codes, Credentials("u", "p"),
            db, repo, state_dir=state_dir,
        )


def test_apply_refuses_incomplete_ack(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    plan = _plan_with_operations(db, repo, device, profile)
    with pytest.raises(RestoreConfirmationError):
        apply_restore(
            plan, plan.confirm_token, ["wrong"], Credentials("u", "p"),
            db, repo, state_dir=state_dir,
        )


def test_apply_refuses_on_stale(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    plan = _plan_with_operations(db, repo, device, profile)

    # Live fetch returns a different config from what the plan was built
    # against → recomputed plan_hash won't match → RestorePlanStaleError.
    with patch("tidemark.core.driver.Driver.fetch_live",
               return_value=FetchResult(text="hostname totally-different\n")), \
         patch("tidemark.core.restore.ConnectHandler"):
        with pytest.raises(RestorePlanStaleError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                Credentials("u", "p"), db, repo, state_dir=state_dir,
            )


def test_apply_verify_before_save(tmp_path: Path) -> None:
    db, repo, device, profile, state_dir = _setup(tmp_path)
    plan = _plan_with_operations(db, repo, device, profile)

    fake = MagicMock()

    def _send(cmd: str, **kwargs) -> str:
        if cmd == "show running-config":
            return plan.expected_post_text
        return ""

    fake.send_command.side_effect = _send

    # Patch both: fetch_live for the two live reads at the top of
    # apply_restore, and ConnectHandler for the command loop.
    with patch("tidemark.core.driver.Driver.fetch_live",
               return_value=FetchResult(text=CONFIG3)), \
         patch("tidemark.core.restore.ConnectHandler", return_value=fake):
        outcome = apply_restore(
            plan, plan.confirm_token, plan.high_risk_codes,
            Credentials("u", "p"), db, repo, state_dir=state_dir,
        )

    assert outcome is AttemptOutcome.SUCCESS
    commands = [call.args[0] for call in fake.send_command.call_args_list
                if call.args]
    assert "write memory" in commands, f"commands sent: {commands}"
