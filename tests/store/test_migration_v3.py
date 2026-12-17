"""Migration v3 adds is_redacted=0 to pre-existing rows."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from tidemark.store.db import _MIGRATIONS, Database, migrate


def test_migration_v3_defaults_existing_rows(tmp_path: Path) -> None:
    """Build a v3 DB (is_redacted column exists), insert a pre-v4 row, then
    migrate to the current schema version. Confirms that the v3 default (0)
    is preserved through the later migrations.
    """

    # Build a v3 DB by applying only migrations 1..3.
    db = Database(tmp_path / "t.db")
    conn = db.conn
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    row = False
    for version, statements in _MIGRATIONS:
        if version > 3:
            break
        conn.execute("BEGIN")
        for sql in statements:
            conn.execute(sql)
        if not row:
            conn.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (version,)
            )
            row = True
        else:
            conn.execute("UPDATE schema_version SET version = ?", (version,))
        conn.execute("COMMIT")

    # Insert a device and a snapshot at v3. is_redacted exists (added by v3)
    # and defaults to 0.
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO devices (name, host, port, profile_id, credential_ref,"
        " created_at, updated_at) VALUES (?, ?, 22, ?, ?, ?, ?)",
        ("core", "10.0.0.1", "cisco_ios", "default", now, now),
    )
    conn.execute(
        "INSERT INTO snapshots (device_id, taken_at_utc, sha256, path, size, kind)"
        " VALUES (1, ?, ?, '/tmp/x', 10, 'normal')",
        (now, "a" * 64),
    )

    # Migrate to the current schema version.
    version = migrate(db)
    assert version == _MIGRATIONS[-1][0]

    # The v3 default survived the later migrations.
    snap = conn.execute(
        "SELECT is_redacted FROM snapshots WHERE id = 1"
    ).fetchone()
    assert int(snap["is_redacted"]) == 0
    db.close()
