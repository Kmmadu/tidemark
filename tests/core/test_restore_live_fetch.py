"""apply_restore uses live fetch; failures are FAILED; rejections stop the loop."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import DriverError, FetchResult
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import (
    CommandRejectedError,
    FailedLiveFetchError,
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


def _attempts_count(db: Database, device_id: int) -> int:
    row = db.conn.execute(
        "SELECT COUNT(*) AS c FROM restore_attempts WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    return int(row["c"])


def test_live_fetch_failure_is_failed_not_unverified(tmp_path: Path) -> None:
    """Live fetch #1 fails before any attempt row is created.

    Nothing was sent to the device, so there should be no ``restore_attempts``
    row at all — nothing to mark ``FAILED`` and nothing to block a future
    restore.
    """
    db, repo, device, profile, state_dir = _setup(tmp_path)
    snaps = SnapshotRepo(db).list_for_device(device.id)
    # Target = oldest = CONFIG1, current = CONFIG3. plan_operations produces
    # a single hostname OverwriteLine, so the plan is 'ready'.
    target = snaps[-1]
    plan = plan_restore(
        device, profile, target.id or 0, db, repo, current_text=CONFIG3,
    )
    assert plan.status == "ready"

    with patch("tidemark.core.driver.Driver.fetch_live",
               side_effect=DriverError("timeout")), \
         patch("tidemark.core.restore.ConnectHandler"):
        with pytest.raises(FailedLiveFetchError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                Credentials("u", "p"), db, repo, state_dir=state_dir,
            )

    assert _attempts_count(db, device.id) == 0


def test_command_rejection_stops_the_loop(tmp_path: Path) -> None:
    """A rejected command stops the loop; subsequent commands are not sent.

    Target = CONFIG2 (has interface Gi0/1), current = CONFIG1. The plan
    will try to add ``interface Gi0/1`` and ``ip address ...``. The fake
    rejects ``interface Gi0/1`` with an IOS error marker. ``ip address ...``
    and ``end`` must not be sent.
    """
    db, repo, device, profile, state_dir = _setup(tmp_path)
    snaps = SnapshotRepo(db).list_for_device(device.id)
    # list_for_device is ORDER BY id DESC → snaps[1] is CONFIG2.
    target = snaps[1]
    plan = plan_restore(
        device, profile, target.id or 0, db, repo, current_text=CONFIG1,
    )
    assert plan.status == "ready"

    sent: list[str] = []

    def _send(cmd: str, **kwargs) -> str:
        sent.append(cmd)
        if cmd == "show running-config":
            return CONFIG1
        if cmd.startswith("interface"):
            return "% Invalid input detected at '^' marker."
        return ""

    fake = MagicMock()
    fake.send_command.side_effect = _send

    with patch("tidemark.core.driver.Driver.fetch_live",
               return_value=FetchResult(text=CONFIG1)), \
         patch("tidemark.core.restore.ConnectHandler", return_value=fake):
        with pytest.raises(CommandRejectedError):
            apply_restore(
                plan, plan.confirm_token, plan.high_risk_codes,
                Credentials("u", "p"), db, repo, state_dir=state_dir,
            )

    interface_idx = next(i for i, c in enumerate(sent) if c.startswith("interface"))
    after = sent[interface_idx + 1:]
    assert "ip address 10.0.0.1 255.255.255.0" not in after
    assert "end" not in after
