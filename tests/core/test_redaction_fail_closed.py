"""Fail-closed behaviour for ``run_backup`` when ``store_raw=false``.

Two invariants:

1. Every built-in profile NOT in ``REDACTION_COVERED_PROFILES`` is refused
   with ``redactor=redact_text`` and the device is never contacted.
2. Every built-in profile IN ``REDACTION_COVERED_PROFILES`` is NOT refused
   on the same grounds (may still fail for other reasons — this test only
   asserts the refusal message is absent).

The list of built-in profiles is read from the shipped ``tidemark/profiles``
directory via ``ProfileRegistry``, not hard-coded here. Adding a profile
YAML without adding it to ``REDACTION_COVERED_PROFILES`` and to the corpus
will fail this test on the next run.

Two of the three tests pass ``retries=0, backoff_seconds=0.0`` to
``run_backup``. Their purpose is the redaction guard, not the fetch. Without
it, every profile whose stub output is shorter than ``min_length`` retries
three times with ``sleep(1)`` and ``sleep(2)`` — about 54 seconds for the
full profile set, and the tests were the slowest in the suite. ``retries=0``
exercises the guard identically; the extra attempts add no information.
"""

from __future__ import annotations

from unittest.mock import patch

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials
from tidemark.core.engine import run_backup
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import DISABLED_PROFILES, ProfileRegistry
from tidemark.core.redact import REDACTION_COVERED_PROFILES, redact_text


class _StubConnection:
    def send_command(self, command: str, **_: object) -> str:
        return ""

    def enable(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


class _StubConnect:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs) -> _StubConnection:
        self.calls += 1
        return _StubConnection()


def _device(profile_id: str) -> Device:
    return Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id=profile_id, credential_ref="default",
    )


def _builtin_profile_ids() -> list[str]:
    return sorted(ProfileRegistry().ids())


def test_uncovered_profiles_fail_closed_without_connect() -> None:
    """Every built-in profile not in REDACTION_COVERED_PROFILES returns
    FAILED before any fetch, and ConnectHandler is never called."""
    registry = ProfileRegistry()
    # Disabled profiles (custom) are refused by an earlier guard, with a
    # different message; tests/core/test_driver_custom_command.py covers it.
    uncovered = [
        pid for pid in _builtin_profile_ids()
        if pid not in REDACTION_COVERED_PROFILES and pid not in DISABLED_PROFILES
    ]
    assert uncovered, (
        "This test is meaningless if every built-in profile is covered. "
        "It expects at least one uncovered profile today."
    )

    for profile_id in uncovered:
        profile = registry.get(profile_id)
        stub = _StubConnect()
        with patch.object(driver_mod, "ConnectHandler", stub):
            result = run_backup(
                _device(profile_id), profile, Credentials("u", "p"),
                redactor=redact_text,
            )

        assert result.status is RunStatus.FAILED, profile_id
        assert "no redaction rules" in (result.error or ""), profile_id
        assert profile_id in (result.error or ""), profile_id
        assert "set store_raw=true" in (result.error or ""), profile_id
        assert stub.calls == 0, (
            f"profile {profile_id!r}: ConnectHandler was called despite the "
            f"fail-closed guard. The guard must run before Driver(...) is "
            f"constructed."
        )


def test_covered_profiles_do_not_fail_on_redaction_grounds() -> None:
    """Every profile in REDACTION_COVERED_PROFILES passes the fail-closed
    guard. The call may still fail for other reasons — this test only
    asserts the redaction refusal message is absent.
    """
    registry = ProfileRegistry()
    for profile_id in sorted(REDACTION_COVERED_PROFILES):
        profile = registry.get(profile_id)
        stub = _StubConnect()
        with patch.object(driver_mod, "ConnectHandler", stub):
            result = run_backup(
                _device(profile_id), profile, Credentials("u", "p"),
                redactor=redact_text,
                retries=0,
                backoff_seconds=0.0,
            )

        assert "no redaction rules" not in (result.error or ""), profile_id


def test_raw_mode_is_not_blocked_on_any_profile() -> None:
    """With redactor=None (store_raw=true), no profile is refused on
    redaction grounds regardless of coverage.
    """
    registry = ProfileRegistry()
    for profile_id in _builtin_profile_ids():
        profile = registry.get(profile_id)
        stub = _StubConnect()
        with patch.object(driver_mod, "ConnectHandler", stub):
            result = run_backup(
                _device(profile_id), profile, Credentials("u", "p"),
                redactor=None,
                retries=0,
                backoff_seconds=0.0,
            )

        assert "no redaction rules" not in (result.error or ""), profile_id
