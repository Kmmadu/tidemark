"""End-to-end: unlock via the dialog, backup, second backup is UNCHANGED.

This is the test Claude asked for in the 4e/4f/4h review. It is the closest
thing to the manual check "Backup now, ``tidemark history --device X``,
Backup now again, expect UNCHANGED" as a single automated test.

What it exercises (the whole F5 + F2 chain):

- ``MainWindow.ensure_unlocked`` with a real ``EncryptedFileStore`` on disk,
  opened with a ``NullPassphraseProvider`` so the store is locked until the
  GUI unlocks it.
- ``DashboardPage._on_backup_all``, which creates a ``BackupWorker`` whose
  runner is a real ``PersistingBackupRunner``.
- ``PersistingBackupRunner.run_all`` → ``backup_and_persist`` → the real
  ``ConfigRepo`` git write, the real ``DeviceRepo`` run/snapshot rows, and
  the real ``runs`` and ``snapshots`` tables.
- A second ``_on_backup_all`` after the first completes: the persisting
  runner sees the same config, produces ``UNCHANGED``, and no new snapshot
  row is written. The run row for the second is ``UNCHANGED``.

The runners are given ``StoreCredentialProvider(store)`` — the adapter
production uses. Passing the store directly here would reproduce F1 inside
the test: the store's ``get`` returns a tuple, and ``Driver._connect``
would fail on ``.username``.

What it does NOT exercise: real SSH. ``ConnectHandler`` is patched to a stub
whose ``send_command`` returns a canned config.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QInputDialog, QMessageBox

from tidemark.core import driver as driver_mod
from tidemark.core.engine import DirectBackupRunner
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.gui.main_window import MainWindow
from tidemark.store.credentials import (
    EncryptedFileStore,
    NullPassphraseProvider,
    StaticPassphraseProvider,
    StoreCredentialProvider,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, RunRepo, SnapshotRepo
from tidemark.store.runner import PersistingBackupRunner


def _setup(tmp_path: Path) -> tuple[Database, Paths, Device]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    ConfigRepo(paths.configs_git_dir)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    return db, paths, dev


def _config() -> str:
    return (
        "Building configuration...\n\n"
        "Current configuration : 1234 bytes\n"
        "hostname r1\n"
        "!\n"
        "version 15.2\n"
        "service timestamps debug datetime msec\n"
        "service timestamps log datetime msec\n"
        "no service password-encryption\n"
        "!\n"
        "boot-start-marker\n"
        "boot-end-marker\n"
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


class _StubConnection:
    def __init__(self, text: str) -> None:
        self._text = text
        self.enabled = False
        self.disconnected = False

    def send_command(self, command: str, **_: object) -> str:
        return self._text

    def enable(self) -> None:
        self.enabled = True

    def disconnect(self) -> None:
        self.disconnected = True


class _StubConnect:
    def __init__(self, text: str) -> None:
        self._text = text
        self.calls = 0

    def __call__(self, **_kwargs) -> _StubConnection:
        self.calls += 1
        return _StubConnection(self._text)


def _pump_until(qtbot, predicate, timeout_ms: int = 10_000) -> None:
    """Process Qt events until ``predicate()`` is true, or time out.

    ``DashboardPage._on_backup_all`` is asynchronous: it starts a worker on
    a pool thread and returns. The test has to wait for the worker to finish
    before asserting on the DB. ``qtbot.waitUntil`` does exactly this.
    """
    qtbot.waitUntil(predicate, timeout=timeout_ms)


def test_unlock_then_backup_then_unchanged(tmp_path: Path, qtbot) -> None:
    """Full chain: locked store → unlock dialog → backup → snapshot written;
    second backup → UNCHANGED → no new snapshot.
    """
    db, paths, dev = _setup(tmp_path)

    # Seed the credential file with a known passphrase, then reopen with a
    # NullPassphraseProvider so the store is genuinely locked until the
    # dialog unlocks it.
    passphrase = "correct-horse-battery-staple"
    seed = EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        StaticPassphraseProvider(passphrase),
        db,
    )
    seed.set("default", "u", "p")

    locked_store = EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        NullPassphraseProvider(),
        db,
    )

    # The runner resolves credentials through the provider, which must be
    # the StoreCredentialProvider adapter, not the store itself. The
    # store's get() returns a tuple; only the adapter returns Credentials.
    # Passing the store directly here reproduces F1 inside the test and
    # produces "'tuple' object has no attribute 'username'" at Driver.
    provider = StoreCredentialProvider(locked_store)

    profiles = ProfileRegistry(user_profiles_dir=paths.user_profiles_dir)
    config_repo = ConfigRepo(paths.configs_git_dir)
    runner = PersistingBackupRunner(
        db, config_repo, profiles, provider, paths.state_dir,
        device_source=lambda: DeviceRepo(db).list(enabled_only=True),
        max_workers=1,
    )
    tester = DirectBackupRunner([dev], profiles, provider)

    win = MainWindow(
        db, paths, runner, tester=tester,
        provider=provider, store=locked_store, demo=False,
    )
    try:
        stub = _StubConnect(_config())

        # First backup: worker starts, emits locked, page calls
        # ensure_unlocked (patched dialog returns the passphrase),
        # ensure_unlocked calls locked_store.unlock(passphrase), page
        # retries with a new worker. Second worker finishes normally.
        with patch.object(
            QInputDialog, "getText", return_value=(passphrase, True),
        ), patch.object(driver_mod, "ConnectHandler", stub), \
             patch.object(QMessageBox, "warning"), \
             patch.object(QMessageBox, "critical"):
            win._dashboard._on_backup_all()  # noqa: SLF001
            _pump_until(qtbot, lambda: win._dashboard._worker is None)  # noqa: SLF001

        runs_1 = RunRepo(db).list_for_device(dev.id, limit=10)
        snaps_1 = SnapshotRepo(db).list_for_device(dev.id)
        assert len(snaps_1) == 1, (
            f"expected 1 snapshot after first backup, got {len(snaps_1)}"
        )
        assert runs_1, "expected at least one run row after first backup"
        assert any(r.status is RunStatus.SUCCESS for r in runs_1)
        # The retry worker contacted the stub at least once. The first
        # worker did not connect: resolve_credentials raised before Driver
        # was constructed.
        assert stub.calls >= 1

        # Second backup: the config is identical, so the persisting runner
        # reports UNCHANGED and no new snapshot row is written.
        with patch.object(
            QInputDialog, "getText", return_value=(passphrase, True),
        ), patch.object(driver_mod, "ConnectHandler", stub):
            win._dashboard._on_backup_all()  # noqa: SLF001
            _pump_until(qtbot, lambda: win._dashboard._worker is None)  # noqa: SLF001

        snaps_2 = SnapshotRepo(db).list_for_device(dev.id)
        runs_2 = RunRepo(db).list_for_device(dev.id, limit=10)
        assert len(snaps_2) == 1, (
            f"expected still 1 snapshot after second identical backup, "
            f"got {len(snaps_2)}"
        )
        assert any(r.status is RunStatus.UNCHANGED for r in runs_2), (
            f"expected an UNCHANGED run row, got statuses "
            f"{[r.status for r in runs_2]}"
        )
    finally:
        win.close()
        db.close()
