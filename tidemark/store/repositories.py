"""
tidemark.store.repositories
───────────────────────────
Thin repositories over the SQLite tables. No SQL outside this module.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime

from tidemark.core.models import (
    BackupRun,
    Device,
    RunStatus,
    Snapshot,
)
from tidemark.core.profiles import DISABLED_PROFILE_MESSAGE, DISABLED_PROFILES
from tidemark.store.db import Database
from tidemark.store.git_repo import is_safe_device_name

_REF_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class InvalidDeviceNameError(ValueError):
    """Raised when a device name is not a safe directory name (see
    ``is_safe_device_name``)."""


class InvalidDeviceFieldError(ValueError):
    """Raised when a device field is invalid (host, port, credential_ref)."""


class DeviceNameTaken(ValueError):
    """Another device already uses this name (names are unique)."""


class DeviceHasRestoreHistory(RuntimeError):
    """Raised when a device cannot be deleted because of restore history.

    ``restore_attempts`` cascades from ``devices``, but the audit trail is
    the reason we keep the device: deleting the device would either fail
    on the FK (the schema does not cascade restore_attempt_acks) or silently
    erase the record that a restore happened. The operator can disable the
    device instead, or resolve the restore attempts first.
    """


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime passed to store; use datetime.now(UTC)")
    return dt.astimezone(UTC).isoformat()


def _from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _validate_name(name: str) -> None:
    if not is_safe_device_name(name):
        raise InvalidDeviceNameError(
            f"invalid device name {name!r}; must be letters, digits, '.', '_' "
            f"or '-', and must not start with '.'"
        )


def _validate_host(host: str) -> None:
    if not host:
        raise InvalidDeviceFieldError("host must be non-empty")
    if any(c.isspace() for c in host):
        raise InvalidDeviceFieldError(
            f"host {host!r} contains whitespace"
        )


def _validate_port(port: int) -> None:
    if not isinstance(port, int) or isinstance(port, bool):
        raise InvalidDeviceFieldError(
            f"port must be an int, got {type(port).__name__}"
        )
    if not 1 <= port <= 65535:
        raise InvalidDeviceFieldError(
            f"port {port} out of range; must be 1-65535"
        )


def _validate_credential_ref(ref: str | None) -> None:
    """Reject ``None``, empty and pattern-mismatched refs.

    The ``devices.credential_ref`` column is ``NOT NULL``; ``None`` fails
    at the INSERT. The validator matches the schema: a device always has a
    credential ref. ``resolve_credentials`` treats ``None`` as ``"default"``
    for callers that bypass this check, but the store does not accept it.
    """
    if ref is None or ref == "":
        raise InvalidDeviceFieldError(
            "credential_ref is required; use 'default' if the device uses "
            "the shared default credential"
        )
    # fullmatch: ``$`` would let a trailing newline through.
    if not _REF_RE.fullmatch(ref):
        raise InvalidDeviceFieldError(
            f"invalid credential_ref {ref!r}; must match [A-Za-z0-9._-]+"
        )

def _validate_profile_id(profile_id: str) -> None:
    """Refuse a profile that is disabled in this release (see
    ``DISABLED_PROFILES``). Whether the id exists is checked where it is used."""
    if profile_id in DISABLED_PROFILES:
        raise InvalidDeviceFieldError(DISABLED_PROFILE_MESSAGE)


def _validate_custom_command(command: str | None) -> None:
    """Custom commands are disabled in v0.1: nothing may store a new one."""
    if command:
        raise InvalidDeviceFieldError(
            "custom commands are disabled in v0.1; the device would run "
            "an unvalidated command"
        )


def _name_taken_message(name: str) -> str:
    return (
        f"A device named '{name}' already exists. Choose a different name, "
        "or edit the existing device."
    )


class DeviceRepo:
    """CRUD for the ``devices`` table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, device: Device) -> Device:
        _validate_name(device.name)
        _validate_host(device.host)
        _validate_port(device.port)
        _validate_credential_ref(device.credential_ref)
        _validate_profile_id(device.profile_id)
        _validate_custom_command(device.custom_command)
        now = _utc_iso(datetime.now(UTC))
        try:
            cur = self._insert_device(device, now)
        except sqlite3.IntegrityError as exc:
            if "devices.name" in str(exc):
                raise DeviceNameTaken(_name_taken_message(device.name)) from exc
            raise
        device.id = int(cur.lastrowid)
        return device

    def _insert_device(self, device: Device, now: str):  # noqa: ANN202
        return self._db.conn.execute(
            """
            INSERT INTO devices
                (name, host, port, profile_id, group_name, enabled,
                 credential_ref, custom_command, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                device.name, device.host, device.port, device.profile_id,
                device.group, int(device.enabled), device.credential_ref,
                device.custom_command, now, now,
            ),
        )

    def update(self, device: Device) -> None:
        if device.id is None:
            raise ValueError("cannot update a device with no id")
        # Validate only the fields this call changes. A row written before
        # the validators existed may hold a value that would not pass now;
        # that must not stop the operator disabling the device or editing an
        # unrelated field. Anything newly set is checked in full.
        stored = self.get_by_id(device.id)
        if stored is None or device.name != stored.name:
            _validate_name(device.name)
        if stored is None or device.host != stored.host:
            _validate_host(device.host)
        if stored is None or device.port != stored.port:
            _validate_port(device.port)
        if stored is None or device.credential_ref != stored.credential_ref:
            _validate_credential_ref(device.credential_ref)
        # A legacy row may already hold a disabled profile or a stored
        # command. Those stay editable (and can be disabled or removed); only
        # setting one is refused.
        if stored is None or device.profile_id != stored.profile_id:
            _validate_profile_id(device.profile_id)
        if stored is None or device.custom_command != stored.custom_command:
            _validate_custom_command(device.custom_command)
        now = _utc_iso(datetime.now(UTC))
        try:
            self._db.conn.execute(
                """
                UPDATE devices SET
                    name = ?, host = ?, port = ?, profile_id = ?, group_name = ?,
                    enabled = ?, credential_ref = ?, custom_command = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    device.name, device.host, device.port, device.profile_id,
                    device.group, int(device.enabled), device.credential_ref,
                    device.custom_command, now, device.id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if "devices.name" in str(exc):
                raise DeviceNameTaken(_name_taken_message(device.name)) from exc
            raise

    def get_by_name(self, name: str) -> Device | None:
        row = self._db.conn.execute(
            "SELECT * FROM devices WHERE name = ?", (name,)
        ).fetchone()
        return _row_to_device(row) if row else None

    def get_by_id(self, device_id: int) -> Device | None:
        row = self._db.conn.execute(
            "SELECT * FROM devices WHERE id = ?", (device_id,)
        ).fetchone()
        return _row_to_device(row) if row else None

    def list(self, enabled_only: bool = False) -> list[Device]:
        sql = "SELECT * FROM devices"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY name"
        return [_row_to_device(r) for r in self._db.conn.execute(sql)]

    def delete(self, device_id: int) -> None:
        """Delete a device, or raise ``DeviceHasRestoreHistory``.

        ``restore_attempts`` cascades from ``devices``, but
        ``restore_attempt_acks`` does not, so a device with acknowledged
        attempts raises ``IntegrityError`` from the raw delete. Even a device
        with attempts that have no acks should not be deleted silently: the
        attempts are the audit trail that a restore happened. Both cases
        raise ``DeviceHasRestoreHistory`` and the caller decides (disable,
        or resolve the attempts first).

        Resolving an attempt does NOT make the device deletable: the attempt
        row stays as the audit record. The only way to keep the device out of
        use is to disable it, so the messages say that and nothing else.

        The count above is a courtesy for the message. The guarantee is the
        ``devices_keep_restore_history`` trigger (migration v6), which aborts
        the DELETE itself if an attempt exists. Without it, an attempt
        inserted between the count and the delete would be erased by the
        ``ON DELETE CASCADE``. The abort surfaces as ``IntegrityError``,
        which is mapped to the same exception so callers have one failure
        mode to handle.
        """
        row = self._db.conn.execute(
            "SELECT COUNT(*) AS c FROM restore_attempts WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        n = int(row["c"]) if row else 0
        if n > 0:
            raise DeviceHasRestoreHistory(
                f"device {device_id} has {n} restore attempt(s) on record, so it "
                f"cannot be deleted; disable it instead"
            )
        try:
            self._db.conn.execute(
                "DELETE FROM devices WHERE id = ?", (device_id,)
            )
        except sqlite3.IntegrityError as exc:
            raise DeviceHasRestoreHistory(
                f"device {device_id} has restore history, so it cannot be "
                f"deleted; disable it instead"
            ) from exc


class SnapshotRepo:
    """CRUD for the ``snapshots`` table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, snapshot: Snapshot) -> Snapshot:
        cur = self._db.conn.execute(
            """
            INSERT INTO snapshots
                (device_id, taken_at_utc, sha256, path, size, kind,
                 commit_sha, is_redacted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.device_id,
                _utc_iso(snapshot.taken_at_utc),
                snapshot.sha256,
                snapshot.path,
                snapshot.size,
                snapshot.kind,
                snapshot.commit_sha,
                int(snapshot.is_redacted),
            ),
        )
        snapshot.id = int(cur.lastrowid)
        return snapshot

    def latest_for_device(self, device_id: int) -> Snapshot | None:
        """Latest snapshot = the snapshot pointed to by the latest run."""
        row = self._db.conn.execute(
            """
            SELECT s.* FROM snapshots s
            JOIN runs r ON r.snapshot_id = s.id
            WHERE s.device_id = ?
            ORDER BY r.id DESC LIMIT 1
            """,
            (device_id,),
        ).fetchone()
        if row is None:
            row = self._db.conn.execute(
                """
                SELECT * FROM snapshots
                WHERE device_id = ? AND kind = 'normal'
                ORDER BY id DESC LIMIT 1
                """,
                (device_id,),
            ).fetchone()
        return _row_to_snapshot(row) if row else None

    def get_by_id(self, snapshot_id: int) -> Snapshot | None:
        row = self._db.conn.execute(
            "SELECT * FROM snapshots WHERE id = ?", (snapshot_id,)
        ).fetchone()
        return _row_to_snapshot(row) if row else None

    def get_by_sha(self, device_id: int, sha256: str) -> Snapshot | None:
        row = self._db.conn.execute(
            """
            SELECT * FROM snapshots
            WHERE device_id = ? AND sha256 = ?
            ORDER BY id DESC LIMIT 1
            """,
            (device_id, sha256),
        ).fetchone()
        return _row_to_snapshot(row) if row else None

    def list_for_device(self, device_id: int, limit: int = 50) -> list[Snapshot]:
        rows = self._db.conn.execute(
            """
            SELECT * FROM snapshots WHERE device_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (device_id, limit),
        )
        return [_row_to_snapshot(r) for r in rows]


class RunRepo:
    """CRUD for the ``runs`` table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, run: BackupRun) -> BackupRun:
        cur = self._db.conn.execute(
            """
            INSERT INTO runs
                (device_id, started_at_utc, finished_at_utc, status, error, snapshot_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                run.device_id,
                _utc_iso(run.started_at_utc),
                _utc_iso(run.finished_at_utc),
                run.status.value,
                run.error,
                run.snapshot_id,
            ),
        )
        run.id = int(cur.lastrowid)
        return run

    def list_for_device(self, device_id: int, limit: int = 50) -> list[BackupRun]:
        rows = self._db.conn.execute(
            """
            SELECT * FROM runs WHERE device_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (device_id, limit),
        )
        return [_row_to_run(r) for r in rows]

    def latest_for_device(self, device_id: int) -> BackupRun | None:
        row = self._db.conn.execute(
            "SELECT * FROM runs WHERE device_id = ? ORDER BY id DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        return _row_to_run(row) if row else None


class SettingsRepo:
    """Key/value settings, stored in the ``settings`` table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, key: str) -> str | None:
        row = self._db.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str) -> None:
        self._db.conn.execute(
            """
            INSERT INTO settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    def delete(self, key: str) -> None:
        self._db.conn.execute("DELETE FROM settings WHERE key = ?", (key,))


class CredentialRefsRepo:
    """Read/write access to the ``credential_refs`` hint table.

    The table records which credential ref names exist and which backend
    holds them. It never holds secrets. ``list`` reads it; ``upsert`` and
    ``remove`` are for the store's own ``set``/``delete`` to call
    internally. ``backend_of`` is used by ``delete`` to decide whether the
    caller owns the row it is about to remove (migration safety).
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    def list(self) -> list[str]:
        rows = self._db.conn.execute(
            "SELECT ref FROM credential_refs ORDER BY ref"
        )
        return [r["ref"] for r in rows]

    def backend_of(self, ref: str) -> str | None:
        row = self._db.conn.execute(
            "SELECT backend FROM credential_refs WHERE ref = ?", (ref,)
        ).fetchone()
        return row["backend"] if row else None

    def upsert(self, ref: str, backend: str) -> None:
        now = _utc_iso(datetime.now(UTC))
        self._db.conn.execute(
            """
            INSERT INTO credential_refs (ref, backend, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(ref) DO UPDATE SET backend = excluded.backend
            """,
            (ref, backend, now),
        )

    def remove(self, ref: str) -> None:
        self._db.conn.execute(
            "DELETE FROM credential_refs WHERE ref = ?", (ref,)
        )


def _row_to_device(row) -> Device:  # noqa: ANN001 - sqlite3.Row
    return Device(
        id=int(row["id"]),
        name=row["name"],
        host=row["host"],
        port=int(row["port"]),
        profile_id=row["profile_id"],
        group=row["group_name"],
        enabled=bool(row["enabled"]),
        credential_ref=row["credential_ref"],
        custom_command=row["custom_command"],
    )


def _row_to_snapshot(row) -> Snapshot:  # noqa: ANN001
    return Snapshot(
        id=int(row["id"]),
        device_id=int(row["device_id"]),
        taken_at_utc=_from_iso(row["taken_at_utc"]),
        sha256=row["sha256"],
        path=row["path"],
        size=int(row["size"]),
        kind=row["kind"],
        is_redacted=bool(row["is_redacted"]),
        commit_sha=row["commit_sha"],
    )


def _row_to_run(row) -> BackupRun:  # noqa: ANN001
    return BackupRun(
        id=int(row["id"]),
        device_id=int(row["device_id"]),
        started_at_utc=_from_iso(row["started_at_utc"]),
        finished_at_utc=_from_iso(row["finished_at_utc"]),
        status=RunStatus(row["status"]),
        error=row["error"],
        snapshot_id=int(row["snapshot_id"]) if row["snapshot_id"] is not None else None,
    )
