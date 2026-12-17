"""
tidemark.core.engine
────────────────────
High-level operations: ``run_backup`` for one device, ``run_many`` for many.

``BackupRunner`` is the interface the GUI (M3) will call. ``DirectBackupRunner``
runs backups in worker threads and emits ``ProgressEvent``s. M4 will add a
``DaemonBackupRunner`` that enqueues commands for ``tidemarkd`` without
changing the GUI.

M3.1-4 B:
- ``run_many`` and ``DirectBackupRunner`` take a required ``CredentialProvider``
  and resolve per device via ``resolve_credentials(device, provider)``.
  ``run_backup`` still takes a ``Credentials`` — the resolver lives at the
  edge. There is no optional-parameter fallback; ``--use-env-credentials``
  wraps ``read_credentials()`` in a ``StaticCredentialProvider``.

M3.1-4g:
- ``run_backup`` accepts an optional ``redactor``. When supplied (the
  ``store_raw=false`` path), it is applied to the normalised text **before**
  hashing and diffing, and to ``previous_text`` before diffing so that
  toggling ``store_raw`` from true to false cannot leak an old raw secret
  into ``result.diff``.
- When ``redactor`` is supplied, ``run_backup`` refuses to produce a result
  if the pre-redaction text already contains ``REDACTED_MARKER`` — a device
  that has that literal string in its config is not safe to store, even
  redacted. With ``redactor=None`` (``store_raw=true``) the check is skipped:
  raw backups are a faithful copy and are never refused on marker grounds.
- Hash rule: with ``redactor is None`` the result carries ``norm.sha256``
  unchanged (bit-for-bit identical to pre-4g behaviour). With a redactor
  the result carries ``hashlib.sha256(redacted_text.encode("utf-8"))``,
  which is the same algorithm ``normalise`` uses over its own text — so a
  secret-free config produces the same hash with or without a redactor.

M3.1-3b:
- The ``custom`` profile is disabled for v0.1 (``DISABLED_PROFILES``).
  ``run_backup`` returns FAILED before constructing the ``Driver``, so the
  device is never contacted and no user-typed command can reach it.

M3.1-4g-2:
- Fail closed. When ``redactor`` is supplied and the device's profile is not
  in ``REDACTION_COVERED_PROFILES``, ``run_backup`` returns FAILED before
  constructing the ``Driver`` — the device is never contacted.

M3.1-4h:
- ``run_many`` re-raises ``CredentialStoreLocked`` (imported from
  ``tidemark.core.credentials``; **not** from store — the frozen rule is
  that core never imports store). Without this, a locked store would become
  N per-device "unexpected error: the credential store is locked" results
  instead of one typed signal. The GUI catches it once and shows one unlock
  dialog. Other in-flight futures complete normally; their results are
  discarded because the whole run aborts, which is correct — the store was
  never unlocked, so nothing persisted.

M3.1-4j:
- ``AuthFailureTracker`` limits consecutive authentication failures per
  credential ref within a run. Without it, one wrong shared credential
  produces N failed logins (one per device) and locks the account on
  TACACS/RADIUS. Per-run, not persisted; the persisted cross-process
  cooldown is an M4 prerequisite.
- The tracker uses a condition variable, not a plain counter: in a
  5-worker pool a counter would be read by all workers before the first
  failure returned. The tracker forces devices sharing a ref to probe
  sequentially until one authenticates (then the rest run in parallel) or
  the limit is hit (then the rest are skipped).
- ``run_backup`` reports the fetch outcome exactly once per invocation on
  ``DriverAuthError`` (fail), on a ``DriverError``-only failure (other),
  or on success (ok). A transient failure does not count and lets the
  next device of the same ref probe. The **fail-closed early return**
  (uncovered profile with a redactor) also reports ``OTHER`` so the probe
  is never left held by a return that skips the fetch.

M3.1-4j-fix:
- ``AuthFailureTracker.begin`` now returns an ``AuthTicket``. The 4j patch
  only called ``begin`` inside ``run_many``; the GUI runner and the CLI never
  called it, so the breaker did nothing on the paths people actually use.
  Every caller that calls ``begin`` now owns its ticket and releases it in a
  ``finally``.
- ``AuthTicket.finish`` is idempotent (the first call wins). That is what
  makes it safe to release in two places (``run_backup`` and the caller's
  ``finally``): a second release of an old ticket must not clear the probe
  marker of a *later* probe, or a third device would run beside it.
- Only the ticket that holds the probe may clear the probe marker. A ticket
  for a proven ref, a skipped device or a cancelled device never touches it.
- The deadline fails **closed**. A waiter whose probe does not finish within
  ``max_wait_seconds`` is skipped (``SkipReason.DEADLINE``), never allowed to
  proceed: a second login attempt on a ref whose probe is merely slow is the
  lockout this class exists to prevent. The wait restarts whenever the probe
  for that ref changes hands, so a queue of unreachable devices is not
  skipped just because it is long. Every exit path releases its ticket, so
  a lost probe is not expected; the deadline is a backstop.
- Skip messages never name the credential ref (a ref can be secret-shaped and
  the message is stored in ``runs.error``).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from tidemark.core.credentials import (
    CredentialNotFound,
    CredentialProvider,
    Credentials,
    CredentialStoreLocked,
    resolve_credentials,
)
from tidemark.core.diffing import unified_diff
from tidemark.core.driver import Driver, DriverAuthError, DriverError
from tidemark.core.models import (
    BackupResult,
    Device,
    RunStatus,
    VendorProfile,
)
from tidemark.core.normalise import normalise
from tidemark.core.profiles import DISABLED_PROFILE_MESSAGE, DISABLED_PROFILES, ProfileRegistry
from tidemark.core.progress import ProgressEvent, ProgressPhase
from tidemark.core.redact import (
    REDACTED_MARKER,
    REDACTION_COVERED_PROFILES,
    contains_redaction_marker,
)

logger = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _emit(
    cb: Callable[[ProgressEvent], None] | None,
    device: Device,
    phase: ProgressPhase,
    message: str = "",
) -> None:
    if cb is None:
        return
    try:
        cb(ProgressEvent(device_name=device.display_name(), phase=phase, message=message))
    except Exception:  # noqa: BLE001 - never let progress break the backup
        logger.exception("progress callback raised")


# ── Auth failure tracker ───────────────────────────────────────────────────

# Outcomes a caller reports through ``AuthTicket.finish``.
AUTH_OK = "ok"
AUTH_FAIL = "fail"
OTHER = "other"


class SkipReason(StrEnum):
    """Why ``AuthFailureTracker.begin`` refused to let a device proceed."""

    AUTH_LIMIT = "auth_limit"
    DEADLINE = "deadline"
    CANCELLED = "cancelled"


class AuthTicket:
    """The answer ``AuthFailureTracker.begin`` gives one device.

    ``proceed`` says whether the device may contact the network. If it may
    not, ``reason`` says why and ``skip_message()`` builds the text to show.
    ``failures`` is the failure count for the ref at the moment the decision
    was made (captured under the tracker's lock, so it is consistent with the
    decision).

    ``finish(outcome)`` must be called by whoever called ``begin``, in a
    ``finally``. It is idempotent: the first call wins and later calls do
    nothing, so ``run_backup`` and its caller can both release the same ticket
    without one clearing a later probe's marker.
    """

    __slots__ = ("_done", "_tracker", "failures", "is_probe", "proceed", "reason", "ref")

    def __init__(
        self,
        tracker: AuthFailureTracker,
        ref: str,
        *,
        proceed: bool,
        reason: SkipReason | None = None,
        failures: int = 0,
        is_probe: bool = False,
    ) -> None:
        self._tracker = tracker
        self.ref = ref
        self.proceed = proceed
        self.reason = reason
        self.failures = failures
        self.is_probe = is_probe
        # A skip ticket has nothing to release. ``_done`` is read and written
        # only under the tracker's condition lock.
        self._done = not proceed

    def finish(self, outcome: str) -> None:
        """Record this device's outcome (``AUTH_OK``, ``AUTH_FAIL``, ``OTHER``)."""
        self._tracker._finish_ticket(self, outcome)  # noqa: SLF001

    def skip_message(self) -> str:
        """Text for a skipped device. Never names the credential ref."""
        if self.reason is SkipReason.AUTH_LIMIT:
            return (
                f"skipped: authentication failed on {self.failures} device(s) "
                f"sharing this credential; fix the credential and retry"
            )
        if self.reason is SkipReason.DEADLINE:
            return (
                "skipped: another device sharing this credential did not "
                "finish its login check in time; retry"
            )
        if self.reason is SkipReason.CANCELLED:
            return "cancelled before start"
        return ""


class AuthFailureTracker:
    """Limit consecutive authentication failures per credential ref in a run.

    Uses a condition variable so that, within a thread pool, devices that
    share a credential ref do not all hit the device with a failed login
    before the first failure is observed. The first device of a ref becomes
    its probe; other devices of that ref wait until the probe reports OK
    (then they all proceed in parallel) or the failure limit is reached
    (then they are skipped), or they are cancelled.

    The guarantee: at most ``limit`` failed logins per credential ref for
    the lifetime of this tracker. ``limit`` defaults to 2.

    A probe that is lost (a caller forgot to release its ticket) must not hang
    the run, but it also must not let a second login through. ``begin``
    therefore waits at most ``max_wait_seconds`` for one probe and then
    **skips** the device (``SkipReason.DEADLINE``); the user retries. The wait
    restarts each time the probe for the ref changes hands, so a long queue of
    slow or unreachable devices is not skipped merely for being long.
    ``begin`` polls ``cancel_event`` every 0.2 s, so waiting never blocks a
    cancel.

    Fresh tracker per user-initiated action. Not persisted; the persisted
    cross-process cooldown (needed by the daemon) is an M4 prerequisite.

    Known cost: devices sharing a ref whose probe cannot connect (unreachable
    hosts) are attempted one at a time, because a connection failure teaches
    nothing about the credential.
    """

    def __init__(self, limit: int = 2, max_wait_seconds: float = 120.0) -> None:
        self._limit = limit
        self._max_wait_seconds = max_wait_seconds
        self._cond = threading.Condition()
        self._probing: set[str] = set()
        self._proven: set[str] = set()
        self._failures: dict[str, int] = {}
        # Bumped each time a ticket for the ref is released; a waiter restarts
        # its deadline when it sees the number change.
        self._generation: dict[str, int] = {}

    def begin(
        self,
        ref: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> AuthTicket:
        """Decide whether a device whose credential ref is ``ref`` may proceed.

        Returns a ticket. The caller owns it and must call ``ticket.finish``
        in a ``finally``. ``cancel_event`` is checked on every poll and
        short-circuits with ``SkipReason.CANCELLED``.
        """
        with self._cond:
            seen = self._generation.get(ref, 0)
            deadline = time.monotonic() + self._max_wait_seconds
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return AuthTicket(
                        self, ref, proceed=False, reason=SkipReason.CANCELLED,
                    )
                if ref in self._proven:
                    return AuthTicket(self, ref, proceed=True)
                failures = self._failures.get(ref, 0)
                if failures >= self._limit:
                    return AuthTicket(
                        self, ref, proceed=False,
                        reason=SkipReason.AUTH_LIMIT, failures=failures,
                    )
                if ref not in self._probing:
                    self._probing.add(ref)
                    return AuthTicket(self, ref, proceed=True, is_probe=True)
                current = self._generation.get(ref, 0)
                if current != seen:
                    # The probe changed hands: this wait starts over.
                    seen = current
                    deadline = time.monotonic() + self._max_wait_seconds
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # One probe has been in flight longer than the deadline.
                    # Do NOT let this device through: a second login attempt
                    # on a slow probe is the lockout we exist to prevent.
                    return AuthTicket(
                        self, ref, proceed=False,
                        reason=SkipReason.DEADLINE, failures=failures,
                    )
                self._cond.wait(timeout=min(remaining, 0.2))

    def _finish_ticket(self, ticket: AuthTicket, outcome: str) -> None:
        """Apply a ticket's outcome once. Later calls for the same ticket
        are ignored (see ``AuthTicket``).

        ``AUTH_OK``: ref proven; other devices of this ref run in parallel.
        ``AUTH_FAIL``: one more failure; at ``limit`` the rest are skipped.
        ``OTHER``: nothing learned; the next device of this ref probes.

        Only the ticket that holds the probe clears the probe marker.
        """
        with self._cond:
            if ticket._done:  # noqa: SLF001
                return
            ticket._done = True  # noqa: SLF001
            ref = ticket.ref
            if ticket.is_probe:
                self._probing.discard(ref)
            if outcome == AUTH_OK:
                self._proven.add(ref)
            elif outcome == AUTH_FAIL:
                self._failures[ref] = self._failures.get(ref, 0) + 1
            self._generation[ref] = self._generation.get(ref, 0) + 1
            self._cond.notify_all()

    def is_proven(self, ref: str) -> bool:
        with self._cond:
            return ref in self._proven

    def is_probing(self, ref: str) -> bool:
        with self._cond:
            return ref in self._probing

    def failure_count(self, ref: str) -> int:
        with self._cond:
            return self._failures.get(ref, 0)


def skipped_result(device: Device, ticket: AuthTicket) -> BackupResult:
    """A FAILED result for a device the tracker refused to start."""
    now = _now_utc()
    return BackupResult(
        device=device,
        status=RunStatus.FAILED,
        started_at_utc=now,
        finished_at_utc=now,
        error=ticket.skip_message(),
    )


def run_backup(
    device: Device,
    profile: VendorProfile,
    credentials: Credentials,
    *,
    previous_text: str | None = None,
    redactor: Callable[[str], str] | None = None,
    retries: int = 2,
    backoff_seconds: float = 1.0,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel_event: threading.Event | None = None,
    auth_ticket: AuthTicket | None = None,
) -> BackupResult:
    """Back up one device.

    When ``redactor`` is supplied, it is applied after ``normalise`` and
    before hashing and diffing. ``previous_text`` is also redacted before
    diffing so a ``store_raw`` toggle from true to false does not leak an
    old raw secret into ``result.diff``.

    When ``redactor`` is supplied and the profile is not in
    ``REDACTION_COVERED_PROFILES``, this refuses before any fetch: a
    redacted snapshot of a profile with no audited rules is worse than no
    snapshot at all. See ``REDACTION_COVERED_PROFILES`` for the list.

    When ``auth_ticket`` is supplied (the caller got it from
    ``AuthFailureTracker.begin``), this releases it exactly once:
    ``AUTH_OK`` on success, ``AUTH_FAIL`` on ``DriverAuthError``, ``OTHER``
    if only transient ``DriverError`` failures occurred, on a fail-closed or
    cancelled early return, or on any unexpected exception. The caller still
    releases the ticket in its own ``finally``; the second release is a no-op.
    The ticket is what limits per-ref failed logins in a run.
    """
    started = _now_utc()
    tracker_outcome: str | None = None

    try:
        # Disabled profiles first: nothing about them is safe to attempt.
        # Same shape as the redaction refusal below: no Driver, no connection,
        # ticket released with OTHER by the `finally`.
        if profile.id in DISABLED_PROFILES:
            logger.warning(
                "backup refused for %s: %s", device.display_name(),
                DISABLED_PROFILE_MESSAGE,
            )
            tracker_outcome = OTHER
            _emit(on_progress, device, ProgressPhase.FAILED, DISABLED_PROFILE_MESSAGE)
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=_now_utc(),
                error=DISABLED_PROFILE_MESSAGE,
            )

        # Fail closed: no redactor means raw backup (store_raw=true), which
        # is always allowed. A redactor means store_raw=false, which requires
        # the profile to be in the covered set. Checked here, before the
        # Driver is constructed, so the device is never contacted on an
        # uncovered profile.
        #
        # The ticket must be released on this early return: a leaked probe
        # would make the next device of the same ref wait. The `finally`
        # below releases with OTHER whenever no outcome was set.
        if redactor is not None and profile.id not in REDACTION_COVERED_PROFILES:
            msg = (
                f"no redaction rules for profile {profile.id!r}; "
                f"set store_raw=true or use a covered profile"
            )
            logger.warning("backup refused for %s: %s", device.display_name(), msg)
            tracker_outcome = OTHER
            _emit(on_progress, device, ProgressPhase.FAILED, msg)
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=_now_utc(),
                error=msg,
            )

        driver = Driver(device, profile, credentials)

        last_error: str | None = None
        raw: str | None = None
        saw_auth_failure = False
        saw_transient_failure = False
        for attempt in range(1, retries + 2):
            if cancel_event is not None and cancel_event.is_set():
                tracker_outcome = OTHER
                return BackupResult(
                    device=device, status=RunStatus.FAILED,
                    started_at_utc=started, finished_at_utc=_now_utc(),
                    error="cancelled before fetch",
                )
            _emit(on_progress, device, ProgressPhase.CONNECTING if attempt == 1 else ProgressPhase.FETCHING)
            try:
                raw = driver.fetch().text
                break
            except DriverAuthError as exc:
                # Authentication failures are not transient. Retrying can
                # lock accounts on TACACS/RADIUS. Do not retry.
                last_error = str(exc)
                saw_auth_failure = True
                logger.warning(
                    "backup authentication failed for %s: %s",
                    device.display_name(), exc,
                )
                break
            except DriverError as exc:
                last_error = str(exc)
                saw_transient_failure = True
                logger.warning(
                    "backup attempt %d/%d failed for %s: %s",
                    attempt, retries + 1, device.display_name(), exc,
                )
                if attempt < retries + 1:
                    time.sleep(backoff_seconds * attempt)

        if raw is None:
            # Transient failure only: tell the tracker nothing was learned
            # about the credential. The next device of the same ref probes.
            if saw_transient_failure and not saw_auth_failure:
                tracker_outcome = OTHER
            elif saw_auth_failure:
                tracker_outcome = AUTH_FAIL
            else:
                tracker_outcome = OTHER
            _emit(on_progress, device, ProgressPhase.FAILED, last_error or "unknown error")
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=_now_utc(),
                error=last_error or "unknown error",
            )

        _emit(on_progress, device, ProgressPhase.NORMALISING)
        norm = normalise(raw, profile.volatile_patterns)

        if redactor is not None and contains_redaction_marker(norm.text):
            msg = (
                f"refusing to store backup for {device.display_name()}: "
                f"normalised config already contains {REDACTED_MARKER!r}"
            )
            logger.warning(msg)
            _emit(on_progress, device, ProgressPhase.FAILED, msg)
            # Credentials were fine; this is a config-content problem.
            tracker_outcome = AUTH_OK
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=started,
                finished_at_utc=_now_utc(),
                error=msg,
            )

        tracker_outcome = AUTH_OK

        stored_text = norm.text
        if redactor is not None:
            stored_text = redactor(norm.text)

        previous_for_diff = previous_text
        if redactor is not None and previous_text is not None:
            previous_for_diff = redactor(previous_text)

        diff_text: str | None = None
        changed = False
        if previous_for_diff is not None and previous_for_diff != stored_text:
            diff_text = unified_diff(
                previous_for_diff,
                stored_text,
                from_label=f"{device.display_name()}_previous",
                to_label=f"{device.display_name()}_current",
            )
            changed = True

        if redactor is None:
            stored_sha = norm.sha256
        else:
            stored_sha = hashlib.sha256(stored_text.encode("utf-8")).hexdigest()

        status = RunStatus.SUCCESS if changed or previous_text is None else RunStatus.UNCHANGED
        _emit(on_progress, device, ProgressPhase.DONE)
        return BackupResult(
            device=device,
            status=status,
            started_at_utc=started,
            finished_at_utc=_now_utc(),
            normalised_text=stored_text,
            sha256=stored_sha,
            diff=diff_text,
            changed=changed,
        )
    finally:
        # No outcome set means we left through an exception or a path that
        # learned nothing about the credential: release the probe with OTHER.
        if auth_ticket is not None:
            auth_ticket.finish(tracker_outcome if tracker_outcome is not None else OTHER)


def run_many(
    devices: Iterable[Device],
    profiles: ProfileRegistry,
    credential_provider: CredentialProvider,
    *,
    max_workers: int = 5,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel_event: threading.Event | None = None,
    auth_tracker: AuthFailureTracker | None = None,
) -> list[BackupResult]:
    """Run ``run_backup`` for many devices in parallel.

    This is the "tester" path: no redaction, no persistence. Credentials
    resolve per device; a missing ref produces a FAILED result for that
    device only.

    A locked store (``CredentialStoreLocked``) aborts the whole run rather
    than becoming N per-device "unexpected error" results. The GUI catches
    it once and shows one unlock dialog.

    A per-ref ``AuthFailureTracker`` limits consecutive authentication
    failures per credential ref: after ``limit`` failures (default 2) the
    rest of a ref is skipped with a FAILED result carrying the skip message.
    A fresh tracker is created per call; a caller who wants to share one
    across multiple ``run_many`` invocations passes it in.
    """
    device_list = list(devices)
    results: list[BackupResult] = []
    tracker = auth_tracker if auth_tracker is not None else AuthFailureTracker()

    def _one(device: Device) -> BackupResult:
        ref = device.credential_ref or "default"
        ticket = tracker.begin(ref, cancel_event=cancel_event)
        if not ticket.proceed:
            return skipped_result(device, ticket)

        # Everything after ``begin`` is inside this ``try`` so that no exit
        # (an unknown profile, a credential error, a locked store, an
        # unexpected exception) can leave the probe held. ``run_backup``
        # releases the ticket itself on every path it controls; this
        # ``finally`` covers the rest, and a second release is a no-op.
        try:
            profile = profiles.get(device.profile_id)
            try:
                credentials = resolve_credentials(device, credential_provider)
            except CredentialNotFound as exc:
                # CredentialNotFound is not an authentication failure — the
                # credential was never tried against the device. The
                # ``finally`` below tells the tracker nothing was learned so
                # the next device of this ref probes.
                logger.warning(
                    "backup skipped for %s: %s", device.display_name(), exc,
                )
                return BackupResult(
                    device=device,
                    status=RunStatus.FAILED,
                    started_at_utc=_now_utc(),
                    finished_at_utc=_now_utc(),
                    error=str(exc),
                )
            # A ``CredentialStoreLocked`` from the resolver propagates: a
            # locked store aborts the whole run, and the ``finally`` below
            # releases the probe on the way out.
            return run_backup(
                device, profile, credentials,
                on_progress=on_progress, cancel_event=cancel_event,
                auth_ticket=ticket,
            )
        finally:
            ticket.finish(OTHER)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_one, d): d for d in device_list}
        for fut in as_completed(futures):
            device = futures[fut]
            try:
                results.append(fut.result())
            except CredentialStoreLocked:
                # Propagate to the caller. Any other in-flight futures
                # complete normally; their results are discarded because the
                # run aborts. That is correct — the store was never unlocked,
                # so nothing persisted.
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("unexpected error backing up %s", device.display_name())
                results.append(
                    BackupResult(
                        device=device,
                        status=RunStatus.FAILED,
                        started_at_utc=_now_utc(),
                        finished_at_utc=_now_utc(),
                        error=f"unexpected error: {exc}",
                    )
                )
    return results


class BackupRunner(Protocol):
    """Interface used by the GUI (M3) and CLI (M1c) to run backups.

    M1 ships ``DirectBackupRunner``. M4 will add a ``DaemonBackupRunner``
    that enqueues a command for the daemon without changing the GUI.
    """

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BackupResult: ...

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]: ...


class DirectBackupRunner:
    """A ``BackupRunner`` that runs backups in worker threads.

    The "tester" path: no redaction, no persistence. Used by Test
    connection. ``PersistingBackupRunner`` in ``tidemark.store.runner`` is
    what the GUI Backup buttons use. The auth-failure tracker is not used
    on this path: a single device is a single probe, and the tester does
    not retry across refs.
    """

    def __init__(
        self,
        devices: list[Device],
        profiles: ProfileRegistry,
        credential_provider: CredentialProvider,
        *,
        max_workers: int = 5,
    ) -> None:
        self._devices = devices
        self._profiles = profiles
        self._credential_provider = credential_provider
        self._max_workers = max_workers

    def run_one(
        self,
        device: Device,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BackupResult:
        try:
            credentials = resolve_credentials(device, self._credential_provider)
        except CredentialNotFound as exc:
            logger.warning(
                "backup skipped for %s: %s", device.display_name(), exc,
            )
            return BackupResult(
                device=device,
                status=RunStatus.FAILED,
                started_at_utc=_now_utc(),
                finished_at_utc=_now_utc(),
                error=str(exc),
            )
        # CredentialStoreLocked propagates from resolve_credentials to the
        # caller (BackupWorker catches it and emits ``locked``).
        return run_backup(
            device, self._profiles.get(device.profile_id), credentials,
            on_progress=on_progress, cancel_event=cancel_event,
        )

    def run_all(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[BackupResult]:
        return run_many(
            self._devices,
            self._profiles,
            self._credential_provider,
            max_workers=self._max_workers,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
