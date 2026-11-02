"""Migration v4 adds resolves_attempt_id and restore_attempt_acks."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from tidemark.store.db import _MIGRATIONS, Database, migrate


def test_migration_v4_adds_columns(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    conn = db.conn

    # Build a v3 DB by applying migrations 1..3 only.
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    inserted = False
    for version, statements in _MIGRATIONS:
        if version > 3:
            break
        conn.execute("BEGIN")
        for sql in statements:
            conn.execute(sql)
        if not inserted:
            conn.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (version,)
            )
            inserted = True
        else:
            conn.execute("UPDATE schema_version SET version = ?", (version,))
        conn.execute("COMMIT")

    # Insert a device + one attempt at v3.
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO devices (name, host, port, profile_id, credential_ref,"
        " created_at, updated_at) VALUES (?, ?, 22, ?, ?, ?, ?)",
        ("core", "10.0.0.1", "cisco_ios", "default", now, now),
    )
    conn.execute(
        "INSERT INTO restore_attempts (device_id, started_at_utc, outcome,"
        " operator, plan_hash) VALUES (1, ?, 'unverified', 'op', 'h')",
        (now,),
    )

    # Migrate to v4.
    version = migrate(db)
    assert version == 4

    # resolves_attempt_id exists and is NULL for existing rows.
    row = conn.execute(
        "SELECT resolves_attempt_id FROM restore_attempts WHERE id = 1"
    ).fetchone()
    assert row["resolves_attempt_id"] is None

    # restore_attempt_acks table exists.
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='restore_attempt_acks'"
    ).fetchone() is not None

    db.close()


def test_resolve_sets_resolves_attempt_id(tmp_path: Path) -> None:
    from tidemark.store.repositories import DeviceRepo
    from tidemark.store.restore_attempts import (
        AttemptOutcome,
        RestoreAttemptsRepo,
    )

    db = Database(tmp_path / "t.db")
    migrate(db)
    device = DeviceRepo(db).add(
        __import__("tidemark.core.models", fromlist=["Device"]).Device(
            name="core", host="10.0.0.1", port=22,
            profile_id="cisco_ios", credential_ref="default",
        )
    )
    repo = RestoreAttemptsRepo(db)
    unv = repo.begin(device.id or 0, None, "op", "h")
    repo.finish(unv.id, AttemptOutcome.UNVERIFIED, "test")
    resolved = repo.resolve(unv.id, "checked", "op")

    row = db.conn.execute(
        "SELECT resolves_attempt_id FROM restore_attempts WHERE id = ?",
        (resolved.id,),
    ).fetchone()
    assert row["resolves_attempt_id"] == unv.id

    # And the original is no longer unresolved.
    assert repo.unresolved_unverified_for_device(device.id or 0) == []
    db.close()


def test_acknowledge_clears_unresolved(tmp_path: Path) -> None:
    from tidemark.core.models import Device
    from tidemark.store.repositories import DeviceRepo
    from tidemark.store.restore_attempts import (
        AttemptOutcome,
        RestoreAttemptsRepo,
    )

    db = Database(tmp_path / "t.db")
    migrate(db)
    device = DeviceRepo(db).add(Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    repo = RestoreAttemptsRepo(db)
    unv = repo.begin(device.id or 0, None, "op", "h")
    repo.finish(unv.id, AttemptOutcome.UNVERIFIED, "test")
    assert repo.unresolved_unverified_for_device(device.id or 0) == [unv] or \
           len(repo.unresolved_unverified_for_device(device.id or 0)) == 1

    # A different attempt explicitly acknowledges the unverified one.
    new_attempt = repo.begin(device.id or 0, None, "op", "h2")
    repo.acknowledge(new_attempt.id or 0, unv.id or 0, "op")
    assert repo.unresolved_unverified_for_device(device.id or 0) == []
    db.close()
