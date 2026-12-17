"""Minimal 4k: restore is IOS-only, and the two live fetches must agree.

Real store layer (tmp Database, real ConfigRepo, real RestoreAttemptsRepo).
Only the device is faked: ``Driver.fetch_live`` and ``ConnectHandler``.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import FetchResult
from tidemark.core.models import Device, RestoreMode
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import (
    RESTORE_SUPPORTED_PROFILES,
    RestoreModeError,
    RestorePlanStaleError,
    apply_restore,
    plan_restore,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"
CONFIG3 = "hostname r3\n"
CREDS = Credentials("u", "p")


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
        with patch.object(engine_mod.Driver, "fetch", return_value=FetchResult(text=text)):
            backup_and_persist(
                device, profile, CREDS, db, repo, state_dir=state_dir, retries=0,
            )
    target = SnapshotRepo(db).list_for_device(device.id)[-1]
    plan = plan_restore(device, profile, target.id or 0, db, repo, current_text=CONFIG3)
    assert plan.status == "ready"
    return db, repo, device, profile, state_dir, plan


def _attempts(db: Database) -> list[tuple[str, str | None]]:
    rows = db.conn.execute("SELECT outcome, notes FROM restore_attempts ORDER BY id")
    return [(r["outcome"], r["notes"]) for r in rows]


# ── The allowlist ─────────────────────────────────────────────────────────

def test_only_cisco_ios_is_supported_for_restore() -> None:
    assert frozenset({"cisco_ios"}) == RESTORE_SUPPORTED_PROFILES
    # and the YAML agrees today: no other bundled profile claims cli_delta
    claimed = {
        p.id for p in ProfileRegistry().all() if p.restore is RestoreMode.CLI_DELTA
    }
    assert claimed <= RESTORE_SUPPORTED_PROFILES


def _mikrotik_claiming_cli_delta():
    """What a user profile could do: another vendor, ``restore: cli_delta``."""
    mik = ProfileRegistry().get("mikrotik_routeros")
    return dataclasses.replace(mik, restore=RestoreMode.CLI_DELTA)


def test_plan_refuses_a_non_ios_profile_even_if_its_yaml_says_cli_delta(
    tmp_path: Path,
) -> None:
    db, repo, device, _profile, _state, _plan = _setup(tmp_path)
    mik_device = DeviceRepo(db).add(Device(
        name="mik", host="10.0.0.2", port=22,
        profile_id="mikrotik_routeros", credential_ref="default",
    ))
    with pytest.raises(RestoreModeError, match="only supported"):
        plan_restore(
            mik_device, _mikrotik_claiming_cli_delta(), 1, db, repo,
            current_text="/ip address\nadd address=10.0.0.2/24\n",
        )
    db.close()


def test_apply_refuses_a_hand_built_plan_for_a_non_ios_profile(tmp_path: Path) -> None:
    """``apply_restore`` must not trust that the plan came from
    ``plan_restore``: it would send IOS commands to whatever the plan names."""
    db, repo, device, _profile, state_dir, plan = _setup(tmp_path)
    forged = dataclasses.replace(plan, profile=_mikrotik_claiming_cli_delta())
    with patch("tidemark.core.restore.ConnectHandler") as connect, \
         patch("tidemark.core.driver.Driver.fetch_live") as fetch:
        with pytest.raises(RestoreModeError, match="only supported"):
            apply_restore(
                forged, forged.confirm_token, forged.high_risk_codes,
                CREDS, db, repo, state_dir=state_dir,
            )
        connect.assert_not_called()
        fetch.assert_not_called()
    assert _attempts(db) == []  # nothing was claimed or recorded
    db.close()


# ── Fetch #1 vs fetch #2 ──────────────────────────────────────────────────

def test_fetches_that_differ_stop_the_restore_before_anything_is_sent(
    tmp_path: Path,
) -> None:
    db, repo, device, _profile, state_dir, plan = _setup(tmp_path)
    changed = CONFIG3 + "ntp server 192.0.2.1\n"  # someone edited the router
    with patch(
        "tidemark.core.driver.Driver.fetch_live",
        side_effect=[FetchResult(text=CONFIG3), FetchResult(text=changed)],
    ), patch("tidemark.core.restore.ConnectHandler") as connect, \
         patch.object(ConfigRepo, "store_pre_restore") as store_pre:
        with pytest.raises(RestorePlanStaleError, match="nothing was sent"):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                CREDS, db, repo, state_dir=state_dir,
            )
        connect.assert_not_called()        # no config session was opened
        store_pre.assert_not_called()      # no misleading rollback snapshot

    outcomes = _attempts(db)
    assert len(outcomes) == 1
    outcome, notes = outcomes[0]
    assert outcome == "failed"             # not 'unverified': the device is untouched
    assert notes is not None and "changed" in notes
    db.close()


def test_a_failed_attempt_from_a_mismatch_does_not_block_the_next_restore(
    tmp_path: Path,
) -> None:
    """Only ``unverified`` attempts block. A mismatch is ``failed``."""
    db, repo, device, _profile, state_dir, plan = _setup(tmp_path)
    changed = CONFIG3 + "ntp server 192.0.2.1\n"
    with patch(
        "tidemark.core.driver.Driver.fetch_live",
        side_effect=[FetchResult(text=CONFIG3), FetchResult(text=changed)],
    ), patch("tidemark.core.restore.ConnectHandler"):
        with pytest.raises(RestorePlanStaleError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                CREDS, db, repo, state_dir=state_dir,
            )

    fake = MagicMock()
    fake.send_command.side_effect = (
        lambda cmd, **_k: plan.expected_post_text if cmd == "show running-config" else ""
    )
    with patch(
        "tidemark.core.driver.Driver.fetch_live",
        return_value=FetchResult(text=CONFIG3),
    ), patch("tidemark.core.restore.ConnectHandler", return_value=fake):
        apply_restore(
            plan, plan.confirm_token, plan.high_risk_codes,
            CREDS, db, repo, state_dir=state_dir,
        )
    assert [o for o, _ in _attempts(db)] == ["failed", "success"]
    db.close()
