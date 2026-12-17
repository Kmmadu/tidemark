"""Migration v5 adds the credential_refs table; v4 DB migrates cleanly."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from tidemark.store.db import _MIGRATIONS, Database, migrate


def test_migration_v5_creates_credential_refs(tmp_path: Path) -> None:
    """A fresh DB goes all the way to v5 and has credential_refs."""
    db = Database(tmp_path / "t.db")
    version = migrate(db)
    assert version == _MIGRATIONS[-1][0]
    row = db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='credential_refs'"
    ).fetchone()
    assert row is not None

    # Schema shape: ref is the primary key, backend and created_at exist.
    cols = {
        r["name"] for r in db.conn.execute("PRAGMA table_info(credential_refs)")
    }
    assert cols == {"ref", "backend", "created_at"}
    db.close()


def test_migration_v4_to_v5_preserves_existing_rows(tmp_path: Path) -> None:
    """A v4 DB with rows in restore_attempts migrates to v5 without losing them."""
    db = Database(tmp_path / "t.db")
    conn = db.conn

    # Build a v4 DB by applying migrations 1..4 only.
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    inserted = False
    for version, statements in _MIGRATIONS:
        if version > 4:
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

    # Insert a device and one attempt row at v4.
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

    # Migrate to v5.
    version = migrate(db)
    assert version == _MIGRATIONS[-1][0]

    # Existing rows are untouched.
    row = conn.execute(
        "SELECT outcome FROM restore_attempts WHERE id = 1"
    ).fetchone()
    assert row["outcome"] == "unverified"

    # New table exists.
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='credential_refs'"
    ).fetchone() is not None
    db.close()


def test_credential_refs_starts_empty(tmp_path: Path) -> None:
    """A fresh v5 DB has an empty credential_refs table."""
    db = Database(tmp_path / "t.db")
    migrate(db)
    row = db.conn.execute(
        "SELECT COUNT(*) AS c FROM credential_refs"
    ).fetchone()
    assert int(row["c"]) == 0
    db.close()
