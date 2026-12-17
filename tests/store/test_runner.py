"""``PersistingBackupRunner`` — F2 and F10 regression tests.

Real store layer (tmp Database, real ConfigRepo, real DeviceRepo, real
EncryptedFileStore behind a StoreCredentialProvider). Only ``ConnectHandler``
is patched, exactly as ``tests/store/test_encrypted_key_cached.py`` does.
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

from tidemark.core import driver as driver_mod
from tidemark.core.engine import AUTH_OK, AuthFailureTracker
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


def _setup(tmp_path: Path, names: list[str]) -> tuple[Database, Paths, ConfigRepo, list[Device]]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)
    devices = []
    for n in names:
        devices.append(DeviceRepo(db).add(Device(
            name=n, host="127.0.0.1", port=1, profile_id="cisco_ios",
            credential_ref="default",
        )))
    return db, paths, repo, devices


def _set_enabled(db: Database, name: str, enabled: bool) -> None:
    """Set a device's ``enabled`` flag via the repo, without assuming the
    ``Device`` shape. Works whether ``Device`` is a dataclass, a plain class,
    or something else attribute-mutable."""
    d = DeviceRepo(db).get_by_name(name)
    assert d is not None
    d.enabled = enabled
    DeviceRepo(db).update(d)


def _set_host(db: Database, name: str, host: str) -> None:
    d = DeviceRepo(db).get_by_name(name)
    assert d is not None
    d.host = host
    DeviceRepo(db).update(d)


def _provider(db: Database, tmp_path: Path, user: str = "u", pw: str = "p"):
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    store.set("default", user, pw)
    return StoreCredentialProvider(store)


def _config(text_hostname: str) -> str:
    """Realistic cisco_ios config, above min_length (200)."""
    return (
        "Building configuration...\n\n"
        f"hostname {text_hostname}\n"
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
        "interface GigabitEthernet0/2\n"
        " no ip address\n"
        " shutdown\n"
        "!\n"
        "line con 0\n"
        "line vty 0 4\n"
        " login local\n"
        " transport input ssh\n"
        "!\n"
        "end\n"
    )


class _StubConnect:
    """Patches ``ConnectHandler``; returns a canned command output.

    Exposes ``calls`` so tests can assert "no connection was attempted"
    without relying on ``unittest.mock`` wrapping a callable object (which
    does not expose ``call_count`` for ``_StubConnect.__call__``).

    The optional ``barrier`` is used by the 3-concurrent-devices test so
    the three worker threads actually overlap inside the stub. Without it
    the stub returns instantly and the threads never share a window;
    the "concurrency" test then proves nothing about the lock.
    """
    def __init__(
        self,
        by_host: dict[str, str],
        barrier=None,
    ) -> None:
        self._by_host = by_host
        self.calls = 0
        self._instances: list = []
        self._barrier = barrier

    def __call__(self, **kwargs):
        self.calls += 1
        host = kwargs.get("host", "")
        text = self._by_host.get(host, "")
        inst = _StubConnection(text, barrier=self._barrier)
        self._instances.append((kwargs, inst))
        return inst

class _StubConnection:
    def __init__(self, text: str, barrier=None) -> None:
        self._text = text
        self.enabled = False
        self.disconnected = False
        self._barrier = barrier

    def send_command(self, command: str, **_: object) -> str:
        # If a barrier was supplied, wait for the other worker threads to
        # reach this point before returning. That forces the three
        # concurrent devices to overlap inside the stub, which is what makes
        # the commit race in test_run_all_three_concurrent_commits_no_git_race
        # a real test rather than a coincidence of fast code.
        if self._barrier is not None:
            self._barrier.wait(timeout=5.0)
        return self._text

    def enable(self) -> None:
        self.enabled = True

    def disconnect(self) -> None:
        self.disconnected = True


# ── run_one: SUCCESS writes run row + snapshot + commit ────────────────────

def test_run_one_writes_run_row_and_snapshot(tmp_path: Path) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    stub = _StubConnect({"127.0.0.1": _config("r1")})
    with patch.object(driver_mod, "ConnectHandler", stub):
        result = runner.run_one(dev)

    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text  # wizard refresh parity (Addition 3)
    assert result.sha256

    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    assert len(runs) == 1
    assert runs[0].status is RunStatus.SUCCESS

    snaps = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps) == 1
    assert snaps[0].sha256 == result.sha256

    log = repo._repo.git.log("--oneline")  # noqa: SLF001 - test only
    assert "r1:" in log


# ── UNCHANGED: no new snapshot, no new commit, normalised_text present ─────

def test_run_one_second_identical_run_is_unchanged_and_still_has_text(
    tmp_path: Path,
) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    text = _config("r1")
    stub = _StubConnect({"127.0.0.1": text})
    with patch.object(driver_mod, "ConnectHandler", stub):
        first = runner.run_one(dev)
        second = runner.run_one(dev)

    assert first.status is RunStatus.SUCCESS
    assert second.status is RunStatus.UNCHANGED
    # Addition 3: wizard refresh path uses normalised_text on both.
    assert first.normalised_text
    assert second.normalised_text
    assert first.normalised_text == second.normalised_text

    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1
    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    assert len(runs) == 2
    assert {r.status for r in runs} == {RunStatus.SUCCESS, RunStatus.UNCHANGED}
    assert {r.snapshot_id for r in runs} == {SnapshotRepo(db).list_for_device(dev.id)[0].id}


# ── CredentialNotFound: FAILED run row, no retry, exact message ────────────

def test_run_one_missing_ref_writes_failed_run_and_does_not_retry(
    tmp_path: Path,
) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    # Provider with a store that has NO "default" entry.
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    provider = StoreCredentialProvider(store)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    stub = _StubConnect({"127.0.0.1": _config("r1")})
    with patch.object(driver_mod, "ConnectHandler", stub):
        result = runner.run_one(dev)

    assert result.status is RunStatus.FAILED
    assert "no default credential configured" in (result.error or "")
    # No network attempt.
    assert stub.calls == 0
    # Exactly one FAILED run row.
    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    assert len(runs) == 1
    assert runs[0].status is RunStatus.FAILED
    assert "no default credential configured" in (runs[0].error or "")
    # No snapshot was written.
    assert SnapshotRepo(db).list_for_device(dev.id) == []


# ── Busy: FAILED, no retry, no run row ────────────────────────────────────

def test_run_one_busy_returns_failed_without_run_row(tmp_path: Path) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    stub = _StubConnect({"127.0.0.1": _config("r1")})
    with patch.object(driver_mod, "ConnectHandler", stub), \
         device_lock(paths.state_dir, "r1"):
        result = runner.run_one(dev)

    assert result.status is RunStatus.FAILED
    assert "busy" in (result.error or "").lower()
    assert stub.calls == 0
    assert RunRepo(db).list_for_device(dev.id, limit=10) == []


# ── run_all: skips disabled, stable order, includes late-added device ─────

def test_run_all_skips_disabled_and_returns_enabled_only(tmp_path: Path) -> None:
    """Disabled devices are filtered out before dispatch and produce no
    result. Returned order matches ``device_source`` order minus disabled.
    """
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3"])
    _set_enabled(db, "r2", False)
    _set_host(db, "r1", "10.0.0.1")
    _set_host(db, "r2", "10.0.0.2")
    _set_host(db, "r3", "10.0.0.3")

    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: DeviceRepo(db).list(),  # unfiltered on purpose; run_all filters
    )

    stub = _StubConnect({
        "10.0.0.1": _config("r1"),
        "10.0.0.3": _config("r3"),
    })

    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all()

    # r2 is disabled and produces no entry. r1, r3 are in order.
    assert [r.device.name for r in results] == ["r1", "r3"]
    by_name = {r.device.name: r for r in results}
    assert by_name["r1"].status is RunStatus.SUCCESS
    assert by_name["r3"].status is RunStatus.SUCCESS
    # r2 was never connected to: only r1 and r3 dialled in.
    assert stub.calls == 2
    # No run row for r2 either — it never entered the runner.
    r2 = DeviceRepo(db).get_by_name("r2")
    assert r2 is not None
    assert RunRepo(db).list_for_device(r2.id, limit=10) == []


def test_run_all_includes_device_added_after_construction(tmp_path: Path) -> None:
    """F10: device_source is a live callable, so devices added after the
    runner was constructed are seen on the next run_all.
    """
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    _set_host(db, "r1", "10.0.0.1")

    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: DeviceRepo(db).list(),  # live callable
    )

    # Add a second device AFTER the runner is constructed.
    DeviceRepo(db).add(Device(
        name="r2", host="10.0.0.2", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))

    stub = _StubConnect({
        "10.0.0.1": _config("r1"),
        "10.0.0.2": _config("r2"),
    })
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all()

    assert sorted(r.device.name for r in results) == ["r1", "r2"]
    r2 = DeviceRepo(db).get_by_name("r2")
    assert r2 is not None
    assert len(SnapshotRepo(db).list_for_device(r2.id)) == 1


# ── Git concurrency: 3 devices concurrently, all commit, no index race ────

def test_run_all_three_concurrent_commits_no_git_race(tmp_path: Path) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2", "r3"])
    _set_host(db, "r1", "10.0.0.1")
    _set_host(db, "r2", "10.0.0.2")
    _set_host(db, "r3", "10.0.0.3")

    provider = _provider(db, tmp_path)
    # Fresh device list from the repo so host edits are picked up.
    devices = DeviceRepo(db).list()
    # All three devices share the "default" credential. An unproven ref is
    # probed by ONE device first (the anti-lockout breaker), so the three
    # threads would never meet at the barrier. Start with the ref already
    # proven, exactly as it is once any device on it has logged in, so the
    # test keeps exercising what it is for: three overlapping git commits.
    def _proven_tracker() -> AuthFailureTracker:
        tracker = AuthFailureTracker()
        tracker.begin("default").finish(AUTH_OK)
        return tracker

    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [d for d in devices],
        max_workers=3,
        auth_tracker_factory=_proven_tracker,
    )

    import threading
    barrier = threading.Barrier(3, timeout=5.0)
    stub = _StubConnect({
        "10.0.0.1": _config("r1"),
        "10.0.0.2": _config("r2"),
        "10.0.0.3": _config("r3"),
    }, barrier=barrier)
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all()

    assert all(r.status is RunStatus.SUCCESS for r in results), results
    log = repo._repo.git.log("--oneline").splitlines()  # noqa: SLF001
    assert sum(1 for line in log if any(f"{n}:" in line for n in ("r1", "r2", "r3"))) >= 3


# ── Cancel between devices ────────────────────────────────────────────────

def test_run_all_honours_cancel_between_devices(tmp_path: Path) -> None:
    db, paths, repo, devices = _setup(tmp_path, ["r1", "r2"])
    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [d for d in devices],
        max_workers=1,
    )

    cancel = threading.Event()
    cancel.set()  # already cancelled before start

    stub = _StubConnect({"127.0.0.1": _config("r1")})
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = runner.run_all(cancel_event=cancel)

    assert len(results) == 2
    assert all(r.status is RunStatus.FAILED for r in results)
    assert all("cancel" in (r.error or "").lower() for r in results)
    assert stub.calls == 0


# ── Wizard refresh parity: normalised_text present on SUCCESS and UNCHANGED

def test_normalised_text_present_for_refresh_parity(tmp_path: Path) -> None:
    """Addition 3: the wizard uses ``result.normalised_text`` after a refresh
    via ``backup_and_persist``. The persisting runner must surface it for
    both SUCCESS and UNCHANGED, because the wizard calls this on both."""
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    provider = _provider(db, tmp_path)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    stub = _StubConnect({"127.0.0.1": _config("r1")})
    with patch.object(driver_mod, "ConnectHandler", stub):
        success = runner.run_one(dev)
        unchanged = runner.run_one(dev)

    assert success.status is RunStatus.SUCCESS
    assert unchanged.status is RunStatus.UNCHANGED
    assert success.normalised_text, "SUCCESS must carry normalised_text"
    assert unchanged.normalised_text, "UNCHANGED must carry normalised_text"
    assert success.normalised_text == unchanged.normalised_text


# ── 4e-fix2: credential ref names never enter runs.error ──────────────────

def test_failed_run_error_does_not_carry_ref_name(tmp_path: Path) -> None:
    """A ``CredentialNotFound`` error does not carry the raw ref name.

    The frozen rule is "secrets never appear in error messages, alerts, or
    logs". ``runs.error`` is displayed by the History page and may be
    carried into alerts. A ref can be secret-shaped; the message must not
    name it. The device name (hostname) is not a secret and is included for
    context.

    This is a source-level fix, not a redact-at-storage fix: ``redact`` does
    not catch bare ref names because a hostname would look like a ref. The
    fix is to not put the ref in the message.
    """
    db, paths, repo, devices = _setup(tmp_path, ["r1"])
    dev = devices[0]
    dev.credential_ref = "hunter2-shaped-ref-name"
    DeviceRepo(db).update(dev)

    # An empty store: every lookup raises CredentialNotFound.
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    provider = StoreCredentialProvider(store)
    runner = PersistingBackupRunner(
        db, repo, ProfileRegistry(), provider, paths.state_dir,
        lambda: [dev],
    )

    result = runner.run_one(dev)
    assert result.status is RunStatus.FAILED

    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    assert len(runs) == 1
    stored_error = runs[0].error or ""
    # The ref name is absent from both the result and the stored row.
    assert "hunter2-shaped-ref-name" not in stored_error
    assert "hunter2-shaped-ref-name" not in (result.error or "")
    # The message is the new one, without the ref.
    assert "references a credential that is not in the credential store" in stored_error
    # The device name is still there, for operator context.
    assert "r1" in stored_error
