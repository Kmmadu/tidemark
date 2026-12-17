"""``AuthFailureTracker`` — per-ref auth-failure limit within a run.

The invariant: for one credential ref, at most ``limit`` failed logins are
attempted per tracker lifetime. Devices of a ref probe sequentially until
one authenticates (then the rest run in parallel) or ``limit`` failures
occur (then the rest are skipped). A transient ``DriverError`` does not
count and lets the next device probe.

The first four tests use a real ``run_many`` and a fake ``ConnectHandler`` via
``driver_mod.ConnectHandler``. No network. The auth failure is simulated by
the stub's ``send_command`` raising the same exception type that netmiko
uses for a wrong password (``NetmikoAuthenticationException``), which
``Driver._connect`` maps to ``DriverAuthError``.

M3.1-4j-fix adds tests for the ticket API (``begin`` returns an
``AuthTicket``), the idempotent release, the fail-closed deadline, and the
fail-closed early return in ``run_backup`` releasing its probe (the follow-up
the 4j patch left open: it needs only a real uncovered profile from
``ProfileRegistry``, not a hand-built ``VendorProfile``).

The GUI runner and the CLI paths are tested in
``tests/store/test_runner_auth_breaker.py`` and
``tests/cli/test_backup_auth_tracker.py``.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoTimeoutException,
)

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials, StaticCredentialProvider
from tidemark.core.engine import (
    AUTH_FAIL,
    AUTH_OK,
    OTHER,
    AuthFailureTracker,
    SkipReason,
    run_backup,
    run_many,
)
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.redact import REDACTION_COVERED_PROFILES, redact_text


def _device(name: str, ref: str = "default") -> Device:
    return Device(
        name=name, host=f"10.0.0.{abs(hash(name)) % 200 + 1}", port=22,
        profile_id="cisco_ios", credential_ref=ref,
    )


def _provider() -> StaticCredentialProvider:
    return StaticCredentialProvider(Credentials("u", "p"))


class _StubConnection:
    """Connection stub with a call counter per connection.

    ``behaviour`` is popped on each connect: ``"auth"`` raises
    ``NetmikoAuthenticationException`` (mapped to ``DriverAuthError``),
    ``"timeout"`` raises ``NetmikoTimeoutException`` (mapped to
    ``DriverError``), ``"ok"`` returns a canned config above the cisco_ios
    min_length of 200.
    """

    def __init__(self, behaviour: str) -> None:
        self._behaviour = behaviour

    def send_command(self, command: str, **_: object) -> str:
        if self._behaviour == "ok":
            return (
                "Building configuration...\n"
                "hostname r1\n"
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
        return ""

    def enable(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


class _StubConnect:
    """Patches ``ConnectHandler``. Behaviour is per-connect, in order.

    Each call to ``__call__`` pops the next behaviour. When the list is
    empty, defaults to ``"auth"`` — the test that runs out of behaviours
    was already broken.
    """

    def __init__(self, behaviours: list[str]) -> None:
        self._behaviours = list(behaviours)
        self.calls = 0

    def __call__(self, **_kwargs) -> _StubConnection:
        self.calls += 1
        behaviour = self._behaviours.pop(0) if self._behaviours else "auth"
        if behaviour == "auth":
            raise NetmikoAuthenticationException("auth failed")
        if behaviour == "timeout":
            raise NetmikoTimeoutException("timed out")
        return _StubConnection(behaviour)


def _run(
    devices: list[Device],
    stub: _StubConnect,
    tracker: AuthFailureTracker | None = None,
):
    with patch.object(driver_mod, "ConnectHandler", stub):
        return run_many(
            devices,
            ProfileRegistry(),
            _provider(),
            max_workers=5,
            auth_tracker=tracker,
        )


# ── 1. 5 devices on one wrong ref → exactly 2 connection attempts ────────

def test_wrong_ref_five_devices_two_attempts() -> None:
    """Five devices share one wrong credential. The tracker's probe-and-wait
    design means exactly 2 failed logins are attempted: the probe fails,
    one more fails, the third trips the limit, the other three are skipped
    without contacting the device.
    """
    devices = [_device(f"r{i}") for i in range(5)]
    stub = _StubConnect(["auth", "auth", "auth", "auth", "auth"])
    tracker = AuthFailureTracker(limit=2)

    results = _run(devices, stub, tracker)

    assert len(results) == 5
    # Exactly 2 connect attempts: the probe and one more. The rest are
    # skipped by the tracker before run_backup is called.
    assert stub.calls == 2, (
        f"expected exactly 2 connect attempts for one wrong ref at limit 2, "
        f"got {stub.calls}"
    )
    # At least three FAILED results carry the skip message.
    skipped = [r for r in results if "skipped:" in (r.error or "")]
    assert len(skipped) == 3, (
        f"expected 3 skipped results, got {len(skipped)}: "
        f"{[r.error for r in results]}"
    )
    # The tracker recorded exactly 2 failures for the ref.
    assert tracker.failure_count("default") == 2


def test_skip_message_does_not_name_the_ref() -> None:
    """The skip text is stored in ``runs.error``; a ref can be secret-shaped,
    so the message must not carry it."""
    devices = [_device(f"r{i}", ref="hunter2-shaped-ref") for i in range(4)]
    stub = _StubConnect(["auth", "auth", "auth", "auth"])

    results = _run(devices, stub, AuthFailureTracker(limit=2))

    skipped = [r for r in results if "skipped:" in (r.error or "")]
    assert len(skipped) == 2
    for r in skipped:
        assert "hunter2-shaped-ref" not in (r.error or "")
        assert "sharing this credential" in (r.error or "")


# ── 2. One success → the rest run in parallel → 5 attempts total ─────────

def test_one_success_then_rest_run() -> None:
    """Five devices share one ref. The probe succeeds; the other four run
    in parallel. Five connect attempts total, no skip.
    """
    devices = [_device(f"r{i}") for i in range(5)]
    stub = _StubConnect(["ok", "ok", "ok", "ok", "ok"])
    tracker = AuthFailureTracker(limit=2)

    results = _run(devices, stub, tracker)

    assert len(results) == 5
    assert stub.calls == 5
    assert all(r.status is RunStatus.SUCCESS for r in results), (
        f"expected all SUCCESS, got {[r.status for r in results]}"
    )
    assert tracker.is_proven("default")


# ── 3. Timeout in the probe → next device probes ─────────────────────────

def test_timeout_in_probe_next_probes() -> None:
    """The first device's probe gets a timeout (transient); the next device
    of the same ref probes, gets auth failure, and the next trips the
    limit. The timeout did not count as an auth failure.
    """
    devices = [_device(f"r{i}") for i in range(3)]
    stub = _StubConnect(["timeout", "auth", "auth"])
    tracker = AuthFailureTracker(limit=2)

    results = _run(devices, stub, tracker)

    assert len(results) == 3
    # Three connect attempts: probe (timeout), retry on the same device
    # (because DriverError retries), then a second probe (auth) and a third
    # probe (auth, limit reached).
    assert stub.calls == 3, f"got {stub.calls} connect attempts"
    assert tracker.failure_count("default") == 2
    # Do not assert on which result's error mentions "timeout": the ordering
    # of the probe across the pool is nondeterministic, and the device that
    # timed out is retried and ends on an auth error, so its final error
    # string is "authentication failed", not "timeout". The invariant — a
    # timeout does not count as auth failure, so the next device probes —
    # is proven by failure_count == 2 (only auth failures counted) and
    # stub.calls == 3 (probe timeout, retry, next probe), both asserted
    # above.


# ── 4. Cancel wakes waiters ──────────────────────────────────────────────

def test_cancel_wakes_waiters() -> None:
    """A ``cancel_event`` set before the run makes ``begin`` return a skip
    ticket immediately, and the caller does not enter ``run_backup``.
    """
    tracker = AuthFailureTracker()
    cancel = threading.Event()
    cancel.set()

    # begin() on a fresh tracker with cancel set is a CANCELLED skip.
    skipped = tracker.begin("default", cancel_event=cancel)
    assert not skipped.proceed
    assert skipped.reason is SkipReason.CANCELLED
    assert skipped.skip_message() == "cancelled before start"

    # begin() with no cancel is a proceed for a new ref (the probe).
    probe = tracker.begin("other")
    assert probe.proceed
    assert probe.is_probe
    probe.finish(OTHER)


def test_cancel_while_waiting_wakes_the_waiter() -> None:
    """A device already waiting behind a probe is released by a cancel, not
    left to sit out the deadline."""
    tracker = AuthFailureTracker(limit=2, max_wait_seconds=30.0)
    probe = tracker.begin("r")
    assert probe.is_probe

    cancel = threading.Event()
    out: list = []
    t = threading.Thread(target=lambda: out.append(tracker.begin("r", cancel_event=cancel)))
    t.start()
    time.sleep(0.3)
    assert t.is_alive(), "the waiter should be blocked behind the probe"
    cancel.set()
    t.join(timeout=3.0)

    assert not t.is_alive()
    assert out[0].reason is SkipReason.CANCELLED
    probe.finish(OTHER)


# ── 5. M3.1-4j-fix: tickets ───────────────────────────────────────────────

def test_releasing_an_old_ticket_twice_does_not_clear_a_later_probe() -> None:
    """The race the idempotent release exists for.

    A is the probe and fails (probe released, one failure counted). B becomes
    the next probe. If A's caller now releases A again (its ``finally`` after
    ``run_backup`` already did), that must NOT clear B's probe marker, or a
    third device C would run beside B.
    """
    tracker = AuthFailureTracker(limit=3, max_wait_seconds=10.0)

    a = tracker.begin("r")
    assert a.proceed and a.is_probe
    a.finish(AUTH_FAIL)
    assert tracker.failure_count("r") == 1

    b = tracker.begin("r")
    assert b.proceed and b.is_probe
    assert tracker.is_probing("r")

    a.finish(OTHER)  # second release of A: must be a no-op
    assert tracker.is_probing("r"), "A's second release cleared B's probe marker"
    assert tracker.failure_count("r") == 1, "A's second release changed the count"

    # C must still wait behind B.
    out: list = []
    t = threading.Thread(target=lambda: out.append(tracker.begin("r")))
    t.start()
    time.sleep(0.4)
    assert t.is_alive(), "C ran beside B; the probe marker was lost"

    b.finish(AUTH_OK)
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert out[0].proceed
    assert not out[0].is_probe  # the ref is proven now: C is an ordinary device
    assert tracker.is_proven("r")


def test_a_skipped_ticket_never_clears_the_probe_marker() -> None:
    """A cancelled (skip) ticket on a ref whose probe is in flight must leave
    the probe marker alone."""
    tracker = AuthFailureTracker(limit=2, max_wait_seconds=10.0)
    probe = tracker.begin("r")
    assert probe.is_probe

    cancel = threading.Event()
    cancel.set()
    skipped = tracker.begin("r", cancel_event=cancel)
    assert not skipped.proceed

    skipped.finish(OTHER)
    assert tracker.is_probing("r")

    probe.finish(OTHER)
    assert not tracker.is_probing("r")


def test_a_proven_ref_ticket_never_clears_a_probe_marker_on_another_ref() -> None:
    """Tickets only touch their own ref."""
    tracker = AuthFailureTracker()
    a = tracker.begin("a")
    a.finish(AUTH_OK)
    assert tracker.is_proven("a")

    probe_b = tracker.begin("b")
    assert probe_b.is_probe

    ordinary_a = tracker.begin("a")
    assert ordinary_a.proceed and not ordinary_a.is_probe
    ordinary_a.finish(OTHER)

    assert tracker.is_probing("b")
    probe_b.finish(OTHER)


# ── 6. M3.1-4j-fix: the deadline fails closed ─────────────────────────────

def test_deadline_skips_and_never_proceeds() -> None:
    """A probe that never finishes must not let a second device through."""
    tracker = AuthFailureTracker(limit=2, max_wait_seconds=0.3)
    probe = tracker.begin("r")  # never released within this test's window
    assert probe.is_probe

    started = time.monotonic()
    waiter = tracker.begin("r")
    elapsed = time.monotonic() - started

    assert not waiter.proceed
    assert waiter.reason is SkipReason.DEADLINE
    assert elapsed < 5.0
    text = waiter.skip_message()
    assert "did not finish" in text
    probe.finish(OTHER)


def test_deadline_restarts_when_the_probe_changes_hands() -> None:
    """A long queue of slow devices is not skipped merely for being long.

    Two devices wait behind probe P0 with a 1.0 s deadline. P0 is released at
    ~0.6 s, so one waiter becomes the next probe and the other keeps waiting
    with a fresh deadline. That probe is released at ~1.3 s, which is past the
    waiter's ORIGINAL deadline (1.0 s) but inside the restarted one (1.6 s).
    Both must proceed.
    """
    tracker = AuthFailureTracker(limit=5, max_wait_seconds=1.0)
    p0 = tracker.begin("r")
    assert p0.is_probe

    results: dict[str, object] = {}

    def waiter(name: str) -> None:
        results[name] = tracker.begin("r")

    threads = [threading.Thread(target=waiter, args=(n,)) for n in ("w1", "w2")]
    for t in threads:
        t.start()

    time.sleep(0.6)
    p0.finish(OTHER)

    # Wait for exactly one waiter to become the next probe.
    deadline = time.monotonic() + 2.0
    while len(results) < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(results) == 1, "one waiter should have become the next probe"
    winner = next(iter(results.values()))
    assert winner.proceed and winner.is_probe

    time.sleep(0.7)  # now ~1.3 s: past the original deadline, inside the restart
    winner.finish(OTHER)

    for t in threads:
        t.join(timeout=3.0)
    assert len(results) == 2
    assert all(r.proceed for r in results.values()), (
        f"a waiter was skipped despite the probe changing hands: "
        f"{[(k, v.reason) for k, v in results.items()]}"
    )
    for r in results.values():
        r.finish(OTHER)


# ── 7. M3.1-4j-fix: fail-closed early return releases its probe ──────────

def test_fail_closed_early_return_releases_the_probe() -> None:
    """Five devices share one ref and one uncovered profile with a redactor.
    Every one is refused before any fetch. If ``run_backup`` leaked the probe
    on that early return, the second device would wait and (fail-closed
    deadline) be skipped instead of reaching the guard.

    The tests here deliberately do not release the ticket themselves: the
    release under test is the one inside ``run_backup``.
    """
    registry = ProfileRegistry()
    uncovered = [
        pid for pid in sorted(registry.ids())
        if pid not in REDACTION_COVERED_PROFILES
    ]
    assert uncovered, "needs at least one built-in profile without redaction rules"
    profile = registry.get(uncovered[0])

    tracker = AuthFailureTracker(limit=2, max_wait_seconds=10.0)
    stub = _StubConnect(["ok"] * 5)

    def one(i: int):
        ticket = tracker.begin("default")
        assert ticket.proceed, f"device {i} was skipped: {ticket.skip_message()}"
        return run_backup(
            _device(f"r{i}"), profile, Credentials("u", "p"),
            redactor=redact_text, retries=0, backoff_seconds=0.0,
            auth_ticket=ticket,
        )

    started = time.monotonic()
    with patch.object(driver_mod, "ConnectHandler", stub), \
         ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(one, i) for i in range(5)]
        results = [f.result(timeout=15) for f in futures]
    elapsed = time.monotonic() - started

    assert all(r.status is RunStatus.FAILED for r in results)
    assert all("no redaction rules" in (r.error or "") for r in results)
    assert stub.calls == 0, "the device was contacted despite the fail-closed guard"
    assert not tracker.is_probing("default"), "the probe is still held"
    assert elapsed < 8.0
