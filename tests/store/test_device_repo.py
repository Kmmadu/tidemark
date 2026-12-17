"""``DeviceRepo`` validation, delete refusal, and ``Snapshot.commit_sha``.

Ten tests. Each assertion is traced against the code in the message body
that introduced it; none is a guess about behaviour.

The delete tests use the pre-check, not the raw IntegrityError, so they do
not depend on whether ``restore_attempts`` cascades and ``restore_attempt_acks``
does not. The pre-check catches both a cascading schema and a
non-cascading one; the ``IntegrityError -> DeviceHasRestoreHistory`` mapping
is a belt-and-braces guard for a race and is not the invariant these tests
pin.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tidemark.core.models import Device, Snapshot
from tidemark.store.db import Database, migrate
from tidemark.store.repositories import (
    DeviceHasRestoreHistory,
    DeviceRepo,
    InvalidDeviceFieldError,
    InvalidDeviceNameError,
    SnapshotRepo,
)
from tidemark.store.restore_attempts import RestoreAttemptsRepo


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    migrate(db)
    return db


def _device(
    *,
    name: str = "r1",
    host: str = "10.0.0.1",
    port: int = 22,
    profile_id: str = "cisco_ios",
    credential_ref: str | None = "default",
) -> Device:
    return Device(
        name=name, host=host, port=port, profile_id=profile_id,
        credential_ref=credential_ref,
    )


# ── Validation on add ─────────────────────────────────────────────────────

def test_add_rejects_bad_name(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceNameError):
        DeviceRepo(db).add(_device(name="bad name"))
    db.close()


def test_add_rejects_empty_host(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="host must be non-empty"):
        DeviceRepo(db).add(_device(host=""))
    db.close()


def test_add_rejects_host_with_whitespace(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="whitespace"):
        DeviceRepo(db).add(_device(host="10.0.0.1 bad"))
    db.close()


def test_add_rejects_bad_port(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="out of range"):
        DeviceRepo(db).add(_device(port=0))
    with pytest.raises(InvalidDeviceFieldError, match="out of range"):
        DeviceRepo(db).add(_device(port=70000))
    db.close()


def test_add_rejects_bad_credential_ref(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="credential_ref"):
        DeviceRepo(db).add(_device(credential_ref="bad ref!"))
    db.close()


def test_add_rejects_none_and_empty_credential_ref(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for ref in (None, ""):
        with pytest.raises(InvalidDeviceFieldError, match="credential_ref is required"):
            DeviceRepo(db).add(_device(credential_ref=ref))
    db.close()

# ── Validation on update ──────────────────────────────────────────────────

def test_update_rejects_bad_port(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    d.port = 0
    with pytest.raises(InvalidDeviceFieldError, match="out of range"):
        repo.update(d)
    db.close()


# ── Delete refusal ────────────────────────────────────────────────────────

def test_delete_with_no_history_removes_device(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    assert d.id is not None
    repo.delete(d.id)
    assert repo.get_by_id(d.id) is None
    db.close()


def test_delete_with_restore_attempt_refused(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    assert d.id is not None
    RestoreAttemptsRepo(db).begin(d.id, None, "operator", "plan-hash")
    with pytest.raises(DeviceHasRestoreHistory, match="restore attempt"):
        repo.delete(d.id)
    # The device is still there.
    assert repo.get_by_id(d.id) is not None
    db.close()


# ── Snapshot.commit_sha round-trip ────────────────────────────────────────

def test_snapshot_commit_sha_round_trip(tmp_path: Path) -> None:
    """The field is real on the dataclass; SnapshotRepo.add writes it and
    _row_to_snapshot reads it back. The previous getattr/setattr hack is
    gone; this test fails if either is reintroduced.
    """
    db = _db(tmp_path)
    dev = DeviceRepo(db).add(_device())
    now = datetime.now(UTC)
    snap = Snapshot(
        device_id=dev.id or 0,
        taken_at_utc=now,
        sha256="0" * 64,
        path="/tmp/running.cfg",
        size=42,
        commit_sha="deadbeef" * 5,  # 40 hex chars
    )
    saved = SnapshotRepo(db).add(snap)
    fetched = SnapshotRepo(db).get_by_id(saved.id or 0)
    assert fetched is not None
    assert fetched.commit_sha == "deadbeef" * 5
    # And the default is None for a snapshot that never had one.
    now2 = datetime.now(UTC)
    snap2 = Snapshot(
        device_id=dev.id or 0, taken_at_utc=now2, sha256="1" * 64,
        path="/tmp/x.cfg", size=1,
    )
    saved2 = SnapshotRepo(db).add(snap2)
    fetched2 = SnapshotRepo(db).get_by_id(saved2.id or 0)
    assert fetched2 is not None
    assert fetched2.commit_sha is None
    db.close()
