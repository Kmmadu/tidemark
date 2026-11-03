"""apply_restore raises DeviceLockedError if the device is already locked."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import FetchResult
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import apply_restore, plan_restore
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import DeviceLockedError, device_lock
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"


def test_apply_refuses_when_device_locked(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    repo = ConfigRepo(tmp_path / "configs")
    state = tmp_path / "state"
    state.mkdir()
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
                db, repo, state_dir=state, retries=0,
            )
    snap = SnapshotRepo(db).list_for_device(device.id)[-1]
    plan = plan_restore(
        device, profile, snap.id, db, repo, current_text=CONFIG2,
    )

    with device_lock(state, "core"):
        with pytest.raises(DeviceLockedError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                Credentials("u", "p"), db, repo, state_dir=state,
            )
