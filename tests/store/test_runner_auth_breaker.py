"""``PersistingBackupRunner`` — the per-ref auth breaker on the GUI path.

M3.1-4j-fix. The 4j patch created ``AuthFailureTracker`` but only ``run_many``
(the Test-connection path) ever asked it whether to proceed; the runner the
GUI Backup buttons use never did, so one wrong shared credential still
produced one failed login per device. These tests drive the real runner:
real tmp Database, real ConfigRepo, real device rows, a real
``EncryptedFileStore`` behind ``StoreCredentialProvider``. Only
``ConnectHandler`` is patched.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

from netmiko.exceptions import NetmikoAuthenticationException

from tidemark.core import driver as driver_mod
from tidemark.core.engine import AuthFailureTracker
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.store.credentials import (
    EncryptedFileStore,
    StaticPassphraseProvider,
    StoreCredentialProvider,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.locks import device_lock
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, RunRepo, SnapshotRepo
from tidemark.store.runner import PersistingBackupRunner

# Looks like a secret on purpose: it must never appear in a skip message or
# in a stored run row.
REF = "hunter2-shaped-ref"


def _setup(
    tmp_path: Path, names: list[str], ref: str = REF,
) -> tuple[Database, Paths, ConfigRepo, list[Device]]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)
    devices = [
        DeviceRepo(db).add(Device(
            name=n, host="127.0.0.1", port=1, profile_id="cisco_ios",
            credential_ref=ref,
        ))
        for n in names
    ]
    return db, paths, repo, devices


def _provider(db: Database, tmp_path: Path, ref: str = REF):
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    store.set(ref, "u", "p")
    return StoreCredentialProvider(store)


def _empty_provider(db: Database, tmp_path: Path):
    """A store with no entries: every lookup is CredentialNotFound."""
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    return StoreCredentialProvider(store)


def _config(hostname: str) -> str:
    """Realistic cisco_ios config, above min_length (200)."""
    return (
        "Building configuration...\n\n"
        f"hostname {hostname}\n"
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


class _Connection:
    def __init__(self, text: str) -> None:
        self._text = text

    def send_command(self, command: str, **_: object) -> str:
        return self._text

    def enable(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


class _AlwaysAuthFail:
    """``ConnectHandler`` stand-in: every login is refused."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs):
        self.calls += 1
        raise NetmikoAuthenticationException("auth failed")


class _AlwaysOk:
    """``ConnectHandler`` stand-in: every login works."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **kwargs):
        self.calls += 1
        return _Connection(_config("r"))


def _runner(db, repo, paths, provider, devices, *, max_workers=5, max_wait=30.0):
    return PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: list(devices),
        max_workers=max_workers,
        auth_tracker_factory=lambda: AuthFailureTracker(max_wait_seconds=max_wait),
    )


# ── run_all: one wrong credential, five devices → two logins ──────────────

def test_run_all_wrong_credential_two_logins_three_skips_with_run_rows(
    tmp_path: Path,
) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3", "r4", "r5"])
    runner = _runner(db, repo, paths, _provider(db, tmp_path), devices)

    stub = _AlwaysAuthFail()
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all()

    assert len(results) == 5
    assert all(r.status is RunStatus.FAILED for r in results)
    # The breaker, not luck: exactly two failed logins reached the "device".
    assert stub.calls == 2, f"expected 2 login attempts, got {stub.calls}"

    skipped = [r for r in results if "skipped:" in (r.error or "")]
    assert len(skipped) == 3, [r.error for r in results]
    for r in skipped:
        assert "sharing this credential" in (r.error or "")
        assert REF not in (r.error or "")

    # Every device has exactly one FAILED run row, skipped ones included, and
    # no row names the credential ref.
    for d in devices:
        rows = RunRepo(db).list_for_device(d.id, limit=10)
        assert len(rows) == 1, (d.name, rows)
        assert rows[0].status is RunStatus.FAILED
        assert REF not in (rows[0].error or "")
    skipped_rows = [
        RunRepo(db).list_for_device(d.id, limit=10)[0]
        for d in devices
        if "skipped:" in (RunRepo(db).list_for_device(d.id, limit=10)[0].error or "")
    ]
    assert len(skipped_rows) == 3
    # Nothing was written to the store of snapshots.
    assert all(SnapshotRepo(db).list_for_device(d.id) == [] for d in devices)


def test_run_all_good_credential_is_not_blocked(tmp_path: Path) -> None:
    """The breaker must not get in the way of a working credential."""
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3"])
    runner = _runner(db, repo, paths, _provider(db, tmp_path), devices)

    stub = _AlwaysOk()
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all()

    assert [r.status for r in results] == [RunStatus.SUCCESS] * 3
    assert stub.calls == 3


# ── run_one in a loop with a shared tracker (a page that loops) ───────────

def test_run_one_loop_with_shared_tracker_trips_the_breaker(tmp_path: Path) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3"])
    runner = _runner(db, repo, paths, _provider(db, tmp_path), devices)
    tracker = AuthFailureTracker(max_wait_seconds=5.0)

    stub = _AlwaysAuthFail()
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = [runner.run_one(d, auth_tracker=tracker) for d in devices]

    assert stub.calls == 2
    assert "skipped:" not in (results[0].error or "")
    assert "skipped:" not in (results[1].error or "")
    assert "skipped:" in (results[2].error or "")
    rows = RunRepo(db).list_for_device(devices[2].id, limit=10)
    assert len(rows) == 1 and "skipped:" in (rows[0].error or "")


# ── probe release on paths that skip run_backup ───────────────────────────

def test_busy_device_releases_the_probe(tmp_path: Path) -> None:
    """``DeviceLockedError`` is raised inside ``backup_and_persist``, before
    ``run_backup`` is entered, so ``run_backup`` cannot release the probe for
    it. The runner's own ``finally`` must. Without that, the next device on
    the same credential waits for the probe that never reports, and (fail
    closed) is skipped when the deadline passes.
    """
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2"])
    runner = _runner(db, repo, paths, _provider(db, tmp_path), devices)
    tracker = AuthFailureTracker(max_wait_seconds=5.0)

    stub = _AlwaysOk()
    with patch.object(driver_mod, "ConnectHandler", stub):
        with device_lock(paths.state_dir, "r1"):
            first = runner.run_one(devices[0], auth_tracker=tracker)
        assert "busy" in (first.error or "").lower()
        assert not tracker.is_probing(REF), "the busy device left the probe held"

        started = time.monotonic()
        second = runner.run_one(devices[1], auth_tracker=tracker)
        elapsed = time.monotonic() - started

    assert second.status is RunStatus.SUCCESS
    assert elapsed < 3.0, f"r2 waited {elapsed:.1f}s behind a probe that never reported"


def test_missing_credential_releases_the_probe_and_is_not_an_auth_failure(
    tmp_path: Path,
) -> None:
    """A credential that is not in the store was never tried on a device, so
    it teaches the tracker nothing: the next device must not wait, and nothing
    is skipped for "authentication"."""
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3"])
    runner = _runner(db, repo, paths, _empty_provider(db, tmp_path), devices)
    tracker = AuthFailureTracker(max_wait_seconds=5.0)

    stub = _AlwaysOk()
    started = time.monotonic()
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = [runner.run_one(d, auth_tracker=tracker) for d in devices]
    elapsed = time.monotonic() - started

    assert all(r.status is RunStatus.FAILED for r in results)
    assert all("skipped:" not in (r.error or "") for r in results)
    assert all(
        "references a credential that is not in the credential store" in (r.error or "")
        for r in results
    )
    assert stub.calls == 0
    assert tracker.failure_count(REF) == 0
    assert elapsed < 3.0
