"""DirectBackupRunner and run_many resolve per-device via the provider."""

from __future__ import annotations

from unittest.mock import patch

from tidemark.core.credentials import (
    Credentials,
)
from tidemark.core.driver import FetchResult
from tidemark.core.engine import DirectBackupRunner, run_many
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry


def _device(name: str, ref: str | None = None) -> Device:
    return Device(
        name=name, host=f"10.0.0.{abs(hash(name)) % 200 + 1}", port=22,
        profile_id="cisco_ios", credential_ref=ref,
    )


class _MapProvider:
    """Credential provider backed by a dict, so missing refs raise."""
    def __init__(self, mapping: dict[str, Credentials]) -> None:
        self._mapping = mapping

    def get(self, ref: str) -> Credentials | None:
        return self._mapping.get(ref)


class _FailingProvider:
    """Provider that returns None for one specific ref, credentials for others."""
    def __init__(self, failing_ref: str, default: Credentials) -> None:
        self._failing_ref = failing_ref
        self._default = default

    def get(self, ref: str) -> Credentials | None:
        if ref == self._failing_ref:
            return None
        return self._default


def test_run_many_isolates_credential_not_found() -> None:
    """A device with a missing explicit ref becomes FAILED; others succeed."""
    devices = [_device("core", "r1"), _device("edge", "r2")]
    provider = _FailingProvider("r2", Credentials("u", "p"))
    profiles = ProfileRegistry()

    def _fake_fetch(self):
        return FetchResult(text="hostname x\n")

    with patch("tidemark.core.engine.Driver.fetch", _fake_fetch):
        results = run_many(devices, profiles, provider, max_workers=2)

    by_name = {r.device.name: r for r in results}
    assert by_name["core"].status is RunStatus.SUCCESS
    assert by_name["edge"].status is RunStatus.FAILED
    # The ref name is not in the message (4e-fix2); the credential is
    # identified by being missing, not by being named.
    assert "credential" in (by_name["edge"].error or "")
    assert "not in the credential store" in (by_name["edge"].error or "")


def test_run_many_no_crash_when_every_ref_missing() -> None:
    devices = [_device("a", "missing-a"), _device("b", "missing-b")]
    provider = _MapProvider({})  # nothing resolves

    with patch("tidemark.core.engine.Driver.fetch") as mock_fetch:
        results = run_many(devices, ProfileRegistry(), provider, max_workers=2)

    assert len(results) == 2
    assert all(r.status is RunStatus.FAILED for r in results)
    mock_fetch.assert_not_called()


def test_direct_backup_runner_uses_provider_per_device() -> None:
    devices = [_device("core", "r1")]
    provider = _MapProvider({"r1": Credentials("alice", "pw")})
    runner = DirectBackupRunner(devices, ProfileRegistry(), provider)

    def _fake_fetch(self):
        # The driver's credentials must have come from the provider.
        assert self._credentials.username == "alice"
        return FetchResult(text="hostname x\n")

    with patch("tidemark.core.engine.Driver.fetch", _fake_fetch):
        result = runner.run_one(devices[0])

    assert result.status is RunStatus.SUCCESS


def test_direct_backup_runner_missing_ref_is_failed() -> None:
    devices = [_device("core", "missing")]
    provider = _MapProvider({})
    runner = DirectBackupRunner(devices, ProfileRegistry(), provider)

    result = runner.run_one(devices[0])
    assert result.status is RunStatus.FAILED
    # The ref name is not in the message (4e-fix2).
    assert "credential" in (result.error or "")
    assert "not in the credential store" in (result.error or "")
