"""plan_restore takes current_text; refuses None/empty; hash uses the text."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import FetchResult
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import RestoreError, plan_restore
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r2\n"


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
    with patch.object(engine_mod.Driver, "fetch",
                      return_value=FetchResult(text=CONFIG1)):
        backup_and_persist(
            device, profile, Credentials("u", "p"),
            db, repo, state_dir=state_dir, retries=0,
        )
    return db, repo, device, profile


def test_refuses_empty_current_text(tmp_path: Path) -> None:
    db, repo, device, profile = _setup(tmp_path)
    snap = SnapshotRepo(db).list_for_device(device.id)[0]
    with pytest.raises(RestoreError, match="no current configuration"):
        plan_restore(device, profile, snap.id, db, repo, current_text="")
    with pytest.raises(RestoreError, match="no current configuration"):
        plan_restore(device, profile, snap.id, db, repo, current_text=None)  # type: ignore[arg-type]


def test_plan_hash_uses_supplied_text(tmp_path: Path) -> None:
    db, repo, device, profile = _setup(tmp_path)
    snap = SnapshotRepo(db).list_for_device(device.id)[0]

    plan_a = plan_restore(
        device, profile, snap.id, db, repo, current_text=CONFIG1,
    )
    plan_b = plan_restore(
        device, profile, snap.id, db, repo, current_text=CONFIG2,
    )
    # Different current_text → different current_sha256 → different plan_hash.
    assert plan_a.current_sha256 != plan_b.current_sha256
    assert plan_a.plan_hash != plan_b.plan_hash
