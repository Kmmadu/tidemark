"""
tidemark.store.restore_attempts
───────────────────────────────
Audit log of restore attempts.

M3.1-5b:
- ``resolves_attempt_id`` FK column replaces the ``notes LIKE`` match.
- ``restore_attempt_acks`` records explicit "I saw this" acknowledgements
  from ``--acknowledge-unverified``.
- ``unresolved_unverified_for_device`` checks both columns: an unverified
  attempt is considered unresolved until it is either resolved or
  acknowledged. Existing ``resolved`` rows from before v4 fall back to a
  ``LIKE`` match on ``notes`` — this is the only place the marker text is
  read, and only for rows where ``resolves_attempt_id`` is NULL.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from tidemark.store.db import Database


class AttemptOutcome(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    UNVERIFIED = "unverified"
    RESOLVED = "resolved"


STALE_PENDING_AFTER = timedelta(minutes=10)


@dataclass
class RestoreAttempt:
    id: int | None
    device_id: int
    snapshot_id: int | None
    started_at_utc: datetime
    finished_at_utc: datetime | None
    outcome: AttemptOutcome
    operator: str
    plan_hash: str
    notes: str | None


class RestoreAttemptsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def begin(
        self,
        device_id: int,
        snapshot_id: int | None,
        operator: str,
        plan_hash: str,
    ) -> RestoreAttempt:
        now = datetime.now(UTC)
        cur = self._db.conn.execute(
            """
            INSERT INTO restore_attempts
                (device_id, snapshot_id, started_at_utc, finished_at_utc,
                 outcome, operator, plan_hash, notes)
            VALUES (?, ?, ?, NULL, ?, ?, ?, NULL)
            """,
            (
                device_id, snapshot_id, now.isoformat(),
                AttemptOutcome.PENDING.value, operator, plan_hash,
            ),
        )
        return RestoreAttempt(
            id=int(cur.lastrowid),
            device_id=device_id,
            snapshot_id=snapshot_id,
            started_at_utc=now,
            finished_at_utc=None,
            outcome=AttemptOutcome.PENDING,
            operator=operator,
            plan_hash=plan_hash,
            notes=None,
        )

    def finish(
        self,
        attempt_id: int,
        outcome: AttemptOutcome,
        notes: str | None = None,
    ) -> None:
        self._db.conn.execute(
            """
            UPDATE restore_attempts
            SET finished_at_utc = ?, outcome = ?, notes = ?
            WHERE id = ?
            """,
            (datetime.now(UTC).isoformat(), outcome.value, notes, attempt_id),
        )

    def resolve(
        self,
        attempt_id: int,
        note: str,
        operator: str,
    ) -> RestoreAttempt:
        """Record that a human has inspected the device after an unverified
        attempt. Writes a new row whose ``resolves_attempt_id`` points at
        the original; the original row is untouched."""
        original = self.get_by_id(attempt_id)
        if original is None:
            raise ValueError(f"restore attempt {attempt_id} not found")
        if original.outcome is not AttemptOutcome.UNVERIFIED:
            raise ValueError(
                f"restore attempt {attempt_id} has outcome "
                f"{original.outcome.value!r}; only 'unverified' can be resolved"
            )
        now = datetime.now(UTC)
        cur = self._db.conn.execute(
            """
            INSERT INTO restore_attempts
                (device_id, snapshot_id, started_at_utc, finished_at_utc,
                 outcome, operator, plan_hash, notes, resolves_attempt_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                original.device_id,
                original.snapshot_id,
                now.isoformat(),
                now.isoformat(),
                AttemptOutcome.RESOLVED.value,
                operator,
                original.plan_hash,
                f"resolves attempt {attempt_id}: {note}",
                attempt_id,
            ),
        )
        return RestoreAttempt(
            id=int(cur.lastrowid),
            device_id=original.device_id,
            snapshot_id=original.snapshot_id,
            started_at_utc=now,
            finished_at_utc=now,
            outcome=AttemptOutcome.RESOLVED,
            operator=operator,
            plan_hash=original.plan_hash,
            notes=f"resolves attempt {attempt_id}: {note}",
        )

    def acknowledge(
        self,
        attempt_id: int,
        acked_attempt_id: int,
        operator: str,
    ) -> None:
        """Record that attempt ``attempt_id`` explicitly acknowledged
        ``acked_attempt_id`` via ``--acknowledge-unverified``. Idempotent."""
        self._db.conn.execute(
            """
            INSERT OR IGNORE INTO restore_attempt_acks
                (attempt_id, acked_attempt_id, acked_at_utc, operator)
            VALUES (?, ?, ?, ?)
            """,
            (
                attempt_id, acked_attempt_id,
                datetime.now(UTC).isoformat(), operator,
            ),
        )

    def attempt_acks(self, attempt_id: int) -> list[int]:
        rows = self._db.conn.execute(
            "SELECT acked_attempt_id FROM restore_attempt_acks "
            "WHERE attempt_id = ? ORDER BY acked_attempt_id",
            (attempt_id,),
        )
        return [int(r["acked_attempt_id"]) for r in rows]

    def get_by_id(self, attempt_id: int) -> RestoreAttempt | None:
        row = self._db.conn.execute(
            "SELECT * FROM restore_attempts WHERE id = ?", (attempt_id,)
        ).fetchone()
        return _row_to_attempt(row) if row else None

    def unresolved_unverified_for_device(self, device_id: int) -> list[RestoreAttempt]:
        """Return every ``unverified`` attempt that has not been resolved or
        acknowledged, directly or transitively."""
        rows = self._db.conn.execute(
            """
            SELECT a.* FROM restore_attempts a
            WHERE a.device_id = ?
              AND a.outcome = ?
              AND NOT EXISTS (
                  SELECT 1 FROM restore_attempts r
                  WHERE r.device_id = a.device_id
                    AND r.outcome = ?
                    AND (
                      r.resolves_attempt_id = a.id
                      OR (r.resolves_attempt_id IS NULL
                          AND r.notes LIKE '%resolves attempt ' || a.id || ':%')
                    )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM restore_attempt_acks c
                  WHERE c.acked_attempt_id = a.id
              )
            ORDER BY a.id
            """,
            (
                device_id,
                AttemptOutcome.UNVERIFIED.value,
                AttemptOutcome.RESOLVED.value,
            ),
        )
        return [_row_to_attempt(r) for r in rows]

    def last_unverified_for_device(self, device_id: int) -> RestoreAttempt | None:
        """Most recent ``unverified`` attempt, resolved or not. Used by the
        wizard's informational warning on the snapshot page."""
        row = self._db.conn.execute(
            """
            SELECT * FROM restore_attempts
            WHERE device_id = ? AND outcome = ?
            ORDER BY id DESC LIMIT 1
            """,
            (device_id, AttemptOutcome.UNVERIFIED.value),
        ).fetchone()
        return _row_to_attempt(row) if row else None

    def sweep_stale(self) -> int:
        """Mark pending attempts older than 10 minutes as unverified."""
        cutoff = (datetime.now(UTC) - STALE_PENDING_AFTER).isoformat()
        cur = self._db.conn.execute(
            """
            UPDATE restore_attempts
            SET outcome = ?, finished_at_utc = ?, notes = 'stale pending swept'
            WHERE outcome = ? AND started_at_utc < ?
            """,
            (
                AttemptOutcome.UNVERIFIED.value,
                datetime.now(UTC).isoformat(),
                AttemptOutcome.PENDING.value,
                cutoff,
            ),
        )
        return cur.rowcount or 0


def _row_to_attempt(row) -> RestoreAttempt:  # noqa: ANN001
    return RestoreAttempt(
        id=int(row["id"]),
        device_id=int(row["device_id"]),
        snapshot_id=int(row["snapshot_id"]) if row["snapshot_id"] is not None else None,
        started_at_utc=datetime.fromisoformat(row["started_at_utc"]),
        finished_at_utc=(
            datetime.fromisoformat(row["finished_at_utc"])
            if row["finished_at_utc"] else None
        ),
        outcome=AttemptOutcome(row["outcome"]),
        operator=row["operator"],
        plan_hash=row["plan_hash"],
        notes=row["notes"],
    )
