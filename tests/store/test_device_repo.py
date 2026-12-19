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


# ── Name and ref: fullmatch, no path tricks ───────────────────────────────

@pytest.mark.parametrize("name", ["r1\n", ".", "..", ".hidden", ".git", "a/b", ""])
def test_add_rejects_unsafe_names(tmp_path: Path, name: str) -> None:
    """``$`` matches before a trailing newline, and ``.``/``..`` match the
    character class but are the repo root and its parent. The name is a git
    directory, so all of these must be refused."""
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceNameError):
        DeviceRepo(db).add(_device(name=name))
    assert DeviceRepo(db).list() == []
    db.close()


@pytest.mark.parametrize("name", ["r1", "core-sw.01", "a_b", "r1.", "1"])
def test_add_accepts_ordinary_names(tmp_path: Path, name: str) -> None:
    db = _db(tmp_path)
    assert DeviceRepo(db).add(_device(name=name)).id is not None
    db.close()


@pytest.mark.parametrize("ref", ["default\n", "a b", "a/b"])
def test_add_rejects_unsafe_credential_ref(tmp_path: Path, ref: str) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="invalid credential_ref"):
        DeviceRepo(db).add(_device(credential_ref=ref))
    db.close()


def test_config_repo_refuses_dot_dot(tmp_path: Path) -> None:
    """The guard that matters is where the name becomes a path."""
    from tidemark.store.git_repo import ConfigRepo
    from tidemark.store.git_repo import InvalidDeviceNameError as RepoNameError

    repo = ConfigRepo(tmp_path / "configs")
    for bad in ("..", ".", ".hidden", "r1\n"):
        with pytest.raises(RepoNameError):
            repo.store_normal(bad, "x\n", datetime.now(UTC))
    assert not (tmp_path / "running.cfg").exists()


# ── Update validates only what changed ────────────────────────────────────

def _insert_legacy_device(db: Database, *, host: str) -> int:
    """A row written before the validators existed (raw SQL, no checks)."""
    now = datetime.now(UTC).isoformat()
    cur = db.conn.execute(
        "INSERT INTO devices (name, host, port, profile_id, credential_ref,"
        " created_at, updated_at) VALUES (?, ?, 22, 'cisco_ios', 'default', ?, ?)",
        ("legacy", host, now, now),
    )
    return int(cur.lastrowid)


def test_update_can_disable_a_legacy_row_with_a_bad_host(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    dev_id = _insert_legacy_device(db, host="10.0.0.1 extra")
    d = repo.get_by_id(dev_id)
    assert d is not None
    d.enabled = False
    repo.update(d)  # must not raise: host is unchanged
    again = repo.get_by_id(dev_id)
    assert again is not None and again.enabled is False
    db.close()


def test_update_still_rejects_a_newly_set_bad_value(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    dev_id = _insert_legacy_device(db, host="10.0.0.1 extra")
    d = repo.get_by_id(dev_id)
    assert d is not None
    d.host = "still bad"
    with pytest.raises(InvalidDeviceFieldError, match="whitespace"):
        repo.update(d)
    d.host = "10.0.0.9"
    d.credential_ref = "bad ref"
    with pytest.raises(InvalidDeviceFieldError, match="invalid credential_ref"):
        repo.update(d)
    d.credential_ref = "default"
    d.name = ".."
    with pytest.raises(InvalidDeviceNameError):
        repo.update(d)
    db.close()


# ── Delete: the guarantee is in the database ──────────────────────────────

def test_delete_message_says_disable_and_does_not_promise_resolve(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    assert d.id is not None
    RestoreAttemptsRepo(db).begin(d.id, None, "operator", "plan-hash")
    with pytest.raises(DeviceHasRestoreHistory) as info:
        repo.delete(d.id)
    msg = str(info.value)
    assert "disable it instead" in msg
    assert "resolve" not in msg  # resolving an attempt does not unblock delete
    db.close()


def test_delete_with_ack_row_refused(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    assert d.id is not None
    attempts = RestoreAttemptsRepo(db)
    first = attempts.begin(d.id, None, "operator", "h1")
    second = attempts.begin(d.id, None, "operator", "h2")
    attempts.acknowledge(second.id, first.id, "operator")
    with pytest.raises(DeviceHasRestoreHistory):
        repo.delete(d.id)
    assert repo.get_by_id(d.id) is not None
    assert attempts.attempt_acks(second.id) == [first.id]
    db.close()


def test_raw_delete_is_aborted_by_the_trigger_and_keeps_the_audit_row(
    tmp_path: Path,
) -> None:
    """The race: an attempt appears after ``delete()``'s count. Simulate the
    losing side by bypassing the Python check entirely. Without the v6
    trigger, ON DELETE CASCADE would erase the attempt silently."""
    import sqlite3

    db = _db(tmp_path)
    d = DeviceRepo(db).add(_device())
    assert d.id is not None
    RestoreAttemptsRepo(db).begin(d.id, None, "operator", "plan-hash")
    with pytest.raises(sqlite3.IntegrityError, match="restore history"):
        db.conn.execute("DELETE FROM devices WHERE id = ?", (d.id,))
    n = db.conn.execute(
        "SELECT COUNT(*) AS c FROM restore_attempts WHERE device_id = ?", (d.id,)
    ).fetchone()["c"]
    assert n == 1
    assert DeviceRepo(db).get_by_id(d.id) is not None
    db.close()


def test_delete_race_maps_to_device_has_restore_history(tmp_path: Path) -> None:
    """``delete()`` sees zero attempts, then one is inserted before its
    DELETE runs. The trigger aborts and the caller still gets the one
    exception type."""
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    assert d.id is not None
    device_id = d.id
    real_conn = db.conn

    class _RacyConn:
        """Runs the attempt insert right after the COUNT, before the DELETE."""

        def __init__(self) -> None:
            self.raced = False

        def execute(self, sql, params=()):
            result = real_conn.execute(sql, params)
            if "COUNT(*)" in sql and not self.raced:
                self.raced = True
                RestoreAttemptsRepo(db).begin(device_id, None, "other", "plan-hash")
            return result

    racy = _RacyConn()
    db._local.conn = racy  # noqa: SLF001 - simulate a concurrent writer
    try:
        with pytest.raises(DeviceHasRestoreHistory):
            repo.delete(device_id)
    finally:
        db._local.conn = real_conn  # noqa: SLF001
    assert racy.raced
    assert repo.get_by_id(device_id) is not None
    db.close()


def test_trigger_exists_after_upgrade_from_v5(tmp_path: Path) -> None:
    """Forward-only: a v5 database gains the trigger on migrate()."""
    from tidemark.store.db import _MIGRATIONS

    db = Database(tmp_path / "old.db")
    conn = db.conn
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    first = True
    for version, statements in _MIGRATIONS:
        if version > 5:
            break
        conn.execute("BEGIN")
        for sql in statements:
            conn.execute(sql)
        if first:
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
            first = False
        else:
            conn.execute("UPDATE schema_version SET version = ?", (version,))
        conn.execute("COMMIT")
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='devices_keep_restore_history'"
    ).fetchone() is None
    assert migrate(db) == _MIGRATIONS[-1][0]
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger'"
        " AND name='devices_keep_restore_history'"
    ).fetchone() is not None
    db.close()


# ── The custom profile and custom commands are disabled (3b) ──────────────

def test_add_rejects_the_custom_profile(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(InvalidDeviceFieldError, match="disabled in v0.1"):
        DeviceRepo(db).add(_device(profile_id="custom"))
    assert DeviceRepo(db).list() == []
    db.close()


def test_add_rejects_a_custom_command_on_any_profile(tmp_path: Path) -> None:
    db = _db(tmp_path)
    d = _device()
    d.custom_command = "reload"
    with pytest.raises(InvalidDeviceFieldError, match="custom commands are disabled"):
        DeviceRepo(db).add(d)
    db.close()


def _insert_legacy_custom(db: Database) -> int:
    now = datetime.now(UTC).isoformat()
    cur = db.conn.execute(
        "INSERT INTO devices (name, host, port, profile_id, credential_ref,"
        " custom_command, created_at, updated_at)"
        " VALUES ('old', '10.0.0.1', 22, 'custom', 'default', 'show run', ?, ?)",
        (now, now),
    )
    return int(cur.lastrowid)


def test_a_legacy_custom_device_can_still_be_disabled_and_removed(tmp_path: Path) -> None:
    """Rows saved before 3b keep their profile and command. They must not be
    stuck: the operator can disable or remove them; nothing can run them."""
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    dev_id = _insert_legacy_custom(db)
    d = repo.get_by_id(dev_id)
    assert d is not None and d.profile_id == "custom"
    d.enabled = False
    repo.update(d)  # unchanged profile and command: not re-validated
    again = repo.get_by_id(dev_id)
    assert again is not None and again.enabled is False
    repo.delete(dev_id)
    assert repo.get_by_id(dev_id) is None
    db.close()


def test_update_cannot_move_a_device_onto_custom_or_set_a_command(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = DeviceRepo(db)
    d = repo.add(_device())
    d.profile_id = "custom"
    with pytest.raises(InvalidDeviceFieldError, match="disabled in v0.1"):
        repo.update(d)
    d.profile_id = "cisco_ios"
    d.custom_command = "reload"
    with pytest.raises(InvalidDeviceFieldError, match="custom commands are disabled"):
        repo.update(d)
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


def test_duplicate_name_gives_a_plain_message_not_a_sqlite_error(tmp_path) -> None:
    from tidemark.store.repositories import DeviceNameTaken

    db = Database(tmp_path / "t.db")
    migrate(db)
    repo = DeviceRepo(db)
    make = lambda n, h: Device(  # noqa: E731
        name=n, host=h, port=22, profile_id="cisco_ios", credential_ref="default")
    repo.add(make("chr-lab", "10.0.0.1"))
    with pytest.raises(DeviceNameTaken) as err:
        repo.add(make("chr-lab", "10.0.0.2"))
    assert "already exists" in str(err.value)
    assert "UNIQUE" not in str(err.value)
    other = repo.add(make("other", "10.0.0.3"))
    other.name = "chr-lab"
    with pytest.raises(DeviceNameTaken):
        repo.update(other)
