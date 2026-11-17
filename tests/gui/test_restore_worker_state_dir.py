"""4f regression: ``RestoreWorker`` must pass ``state_dir`` to
``apply_restore``, and must report a busy device as "device busy" rather
than "unexpected error".

These tests do **not** mock ``apply_restore``. Mocking it is what hid F3:
the worker was calling the real signature with a missing required keyword,
which raised ``TypeError`` before any device access. Here ``apply_restore``
runs for real; the device lock and the ConnectHandler are the only seams.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import plan_restore
from tidemark.gui.workers.restore_worker import RestoreWorker
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import device_lock
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, SnapshotRepo
from tidemark.store.restore_attempts import AttemptOutcome, RestoreAttemptsRepo
from tidemark.store.service import backup_and_persist


def _config(hostname: str) -> str:
    return (
        "Building configuration...\n\n"
        f"hostname {hostname}\n"
        "!\n"
        "version 15.2\n"
        "service timestamps debug datetime msec\n"
        "no service password-encryption\n"
        "!\n"
        "no aaa new-model\n"
        "!\n"
        "interface GigabitEthernet0/1\n"
        " ip address 10.0.0.1 255.255.255.0\n"
        " no shutdown\n"
        "!\n"
        "line con 0\n"
        "line vty 0 4\n"
        " login local\n"
        " transport input ssh\n"
        "!\n"
        "end\n"
    )


class _StubConnection:
    def __init__(self, outputs: dict[str, str]) -> None:
        self._outputs = outputs
        self.enabled = False
        self.disconnected = False

    def send_command(self, command: str, **_: object) -> str:
        return self._outputs.get(command, "")

    def enable(self) -> None:
        self.enabled = True

    def disconnect(self) -> None:
        self.disconnected = True


class _StubConnect:
    def __init__(self, outputs: dict[str, str]) -> None:
        self._outputs = outputs
        self.calls = 0

    def __call__(self, **_kwargs) -> _StubConnection:
        self.calls += 1
        return _StubConnection(self._outputs)


def _setup(tmp_path: Path) -> tuple[Database, Paths, ConfigRepo, Device, ProfileRegistry]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)
    profiles = ProfileRegistry()
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    return db, paths, repo, dev, profiles


def _seed_snapshot(
    db: Database, repo: ConfigRepo, paths: Paths, dev: Device,
    profiles: ProfileRegistry, text: str,
) -> None:
    """Seed a snapshot via the real backup_and_persist, patching ConnectHandler."""
    stub = _StubConnect({"show running-config": text})
    with patch.object(driver_mod, "ConnectHandler", stub):
        backup_and_persist(
            dev, profiles.get(dev.profile_id), Credentials("u", "p"),
            db, repo, state_dir=paths.state_dir, retries=0,
        )


# ── 1. The actual F3 regression: state_dir reaches apply_restore ───────────

def test_worker_passes_state_dir_to_apply_restore(tmp_path: Path, qtbot) -> None:
    """If state_dir is not passed, ``apply_restore`` raises TypeError before
    reaching the device lock. With the fix it reaches the lock and returns
    SUCCESS on a trivial plan. This test fails on the pre-4f worker with
    ``TypeError: apply_restore() missing 1 required keyword-only argument``,
    surfaced as "unexpected error: apply_restore() ...".
    """
    db, paths, repo, dev, profiles = _setup(tmp_path)
    text = _config("r1")
    _seed_snapshot(db, repo, paths, dev, profiles, text)

    # Plan a no-op restore (target == current). Reaches the lock, sweeps
    # stale, hits no_changes, returns SUCCESS — no SSH is sent.
    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None
    plan = plan_restore(
        dev, profiles.get(dev.profile_id), snap.id, db, repo,
        current_text=text,
    )
    assert plan.status == "no_changes"

    worker = RestoreWorker(
        plan, plan.confirm_token, [], Credentials("u", "p"),
        db, repo,
        state_dir=paths.state_dir,
        acknowledge_unverified_ids=[],
    )

    with qtbot.waitSignal(worker.finished, timeout=10_000) as finished_blk:
        worker.start()
    outcome = finished_blk.args[0]
    assert outcome is AttemptOutcome.SUCCESS


# ── 2. Busy device: "device busy", no attempt row, no connect ─────────────

def test_worker_reports_device_busy_not_unexpected_error(
    tmp_path: Path, qtbot,
) -> None:
    """A device already locked by the test makes ``apply_restore`` raise
    ``DeviceLockedError`` before any fetch or attempt row. The worker must
    surface "device busy", not "unexpected error". No attempt row exists
    because ``begin()`` runs after live fetch #1 in the current code
    (F15a); when F15a lands, this test will need to assert an attempt row
    instead.
    """
    db, paths, repo, dev, profiles = _setup(tmp_path)
    text = _config("r1")
    _seed_snapshot(db, repo, paths, dev, profiles, text)

    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None
    plan = plan_restore(
        dev, profiles.get(dev.profile_id), snap.id, db, repo,
        current_text=text,
    )

    worker = RestoreWorker(
        plan, plan.confirm_token, [], Credentials("u", "p"),
        db, repo,
        state_dir=paths.state_dir,
        acknowledge_unverified_ids=[],
    )

    # Hold the device lock in the same process. DeviceLockedError fires
    # inside apply_restore at the `with device_lock(...)` line, before
    # any fetch or attempt row.
    with device_lock(paths.state_dir, dev.name):
        with qtbot.waitSignal(worker.failed, timeout=10_000) as failed_blk:
            worker.start()
    msg = failed_blk.args[0]
    assert "busy" in msg.lower(), msg
    assert "unexpected error" not in msg.lower(), msg

    # No attempt row was written: begin() is after live fetch #1.
    attempts = RestoreAttemptsRepo(db).unresolved_unverified_for_device(dev.id)
    assert attempts == []
    row = db.conn.execute(
        "SELECT COUNT(*) AS c FROM restore_attempts WHERE device_id = ?",
        (dev.id,),
    ).fetchone()
    assert int(row["c"]) == 0


# ── 3. Sanity: with the lock free, apply_restore is reached (SUCCESS path)

def test_worker_finishes_success_when_lock_is_free(tmp_path: Path, qtbot) -> None:
    """The complement of #2: with the lock free, the same plan that returns
    SUCCESS on no-changes reaches the lock, doesn't hit DeviceLockedError,
    and emits ``finished`` with SUCCESS.

    This is deliberately redundant with #1 in coverage but frames the
    contrast: the only difference between #2 and #3 is whether the lock is
    held. That isolates the DeviceLockedError catch as the reason for the
    "busy" message.
    """
    db, paths, repo, dev, profiles = _setup(tmp_path)
    text = _config("r1")
    _seed_snapshot(db, repo, paths, dev, profiles, text)

    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None
    plan = plan_restore(
        dev, profiles.get(dev.profile_id), snap.id, db, repo,
        current_text=text,
    )
    assert plan.status == "no_changes"

    worker = RestoreWorker(
        plan, plan.confirm_token, [], Credentials("u", "p"),
        db, repo,
        state_dir=paths.state_dir,
        acknowledge_unverified_ids=[],
    )

    with qtbot.waitSignal(worker.finished, timeout=10_000) as finished_blk:
        worker.start()
    assert finished_blk.args[0] is AttemptOutcome.SUCCESS
