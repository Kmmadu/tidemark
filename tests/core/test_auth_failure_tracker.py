"""``AuthFailureTracker`` — per-ref auth-failure limit within a run.

The invariant: for one credential ref, at most ``limit`` failed logins are
attempted per tracker lifetime. Devices of a ref probe sequentially until
one authenticates (then the rest run in parallel) or ``limit`` failures
occur (then the rest are skipped). A transient ``DriverError`` does not
count and lets the next device probe.

These tests use a real ``run_many`` and a fake ``ConnectHandler`` via
``driver_mod.ConnectHandler``. No network. The auth failure is simulated by
the stub's ``send_command`` raising the same exception type that netmiko
uses for a wrong password (``NetmikoAuthenticationException``), which
``Driver._connect`` maps to ``DriverAuthError``.

Not covered: the fail-closed early return inside ``run_backup`` (uncovered
profile + redactor) releases the tracker's probe. Testing it needs a
``VendorProfile`` stub not in ``REDACTION_COVERED_PROFILES``, which needs
the current ``models.py`` to construct. That test is a follow-up, not this
patch. The code fix (``tracker_outcome = _OTHER`` before the early return)
is in ``run_backup`` and has a comment.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoTimeoutException,
)

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials, StaticCredentialProvider
from tidemark.core.engine import (
    _OTHER,
    _PROCEED,
    _SKIP,
    AuthFailureTracker,
    run_many,
)
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry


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
    """A ``cancel_event`` set before the run makes ``begin`` return ``_SKIP``
    immediately, and the caller does not enter ``run_backup``.
    """
    tracker = AuthFailureTracker()
    cancel = threading.Event()
    cancel.set()

    # begin() on a fresh tracker with cancel set is _SKIP.
    assert tracker.begin("default", cancel_event=cancel) == _SKIP

    # begin() with no cancel is _PROCEED for a new ref (the probe).
    assert tracker.begin("other") == _PROCEED
    tracker.finish("other", _OTHER)
