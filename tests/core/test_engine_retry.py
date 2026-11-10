"""run_backup retry behaviour: no retry on DriverAuthError, retry on timeout."""

from __future__ import annotations

from unittest.mock import patch

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import DriverAuthError, DriverError, FetchResult
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry


def _device() -> Device:
    return Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    )


def test_run_backup_does_not_retry_auth_failure() -> None:
    """Authentication failure returns FAILED after exactly one attempt."""
    profile = ProfileRegistry().get("cisco_ios")
    calls = {"count": 0}

    def _fetch():
        calls["count"] += 1
        raise DriverAuthError("authentication failed for 10.0.0.1")

    with patch.object(engine_mod.Driver, "fetch", side_effect=_fetch):
        result = engine_mod.run_backup(
            _device(), profile, Credentials("u", "p"),
            retries=3, backoff_seconds=0,
        )

    assert result.status is RunStatus.FAILED
    assert calls["count"] == 1
    assert "authentication failed" in (result.error or "")


def test_run_backup_retries_on_timeout() -> None:
    """A non-auth DriverError is retried up to `retries` times."""
    profile = ProfileRegistry().get("cisco_ios")
    calls = {"count": 0}

    def _fetch():
        calls["count"] += 1
        raise DriverError("timeout connecting to 10.0.0.1")

    with patch.object(engine_mod.Driver, "fetch", side_effect=_fetch):
        result = engine_mod.run_backup(
            _device(), profile, Credentials("u", "p"),
            retries=2, backoff_seconds=0,
        )

    assert result.status is RunStatus.FAILED
    assert calls["count"] == 3  # 1 initial + 2 retries
    assert "timeout" in (result.error or "")


def test_run_backup_succeeds_on_second_attempt() -> None:
    """Retries that eventually succeed return SUCCESS."""
    profile = ProfileRegistry().get("cisco_ios")
    calls = {"count": 0}

    def _fetch():
        calls["count"] += 1
        if calls["count"] < 2:
            raise DriverError("transient")
        return FetchResult(text="hostname r1\n")

    with patch.object(engine_mod.Driver, "fetch", side_effect=_fetch):
        result = engine_mod.run_backup(
            _device(), profile, Credentials("u", "p"),
            retries=2, backoff_seconds=0,
        )

    assert result.status is RunStatus.SUCCESS
    assert calls["count"] == 2
