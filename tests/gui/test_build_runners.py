"""``build_runners`` — the wiring that makes GUI Backup persist.

Regression for 4e-fix: the 4e runner existed and was tested, but
``gui/app.py`` never constructed it and never passed ``tester=`` to
``MainWindow``. So the GUI Backup buttons used the tester path and wrote
nothing. These tests assert the wiring itself.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from tidemark.core import driver as driver_mod
from tidemark.core.engine import DirectBackupRunner
from tidemark.core.models import Device, RunStatus
from tidemark.gui.app import build_runners
from tidemark.store.credentials import (
    EncryptedFileStore,
    StaticPassphraseProvider,
    StoreCredentialProvider,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, RunRepo, SnapshotRepo
from tidemark.store.runner import PersistingBackupRunner


def _setup(tmp_path: Path) -> tuple[Database, Paths, StoreCredentialProvider]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    ConfigRepo(paths.configs_git_dir)
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("pass"), db,
    )
    store.set("default", "u", "p")
    provider = StoreCredentialProvider(store)
    return db, paths, provider


def _config(hostname: str) -> str:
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

    def send_command(self, command: str, **_: object) -> str:
        return self._text

    def enable(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


class _StubConnect:
    def __init__(self, text: str) -> None:
        self._text = text

    def __call__(self, **_kwargs) -> _StubConnection:
        return _StubConnection(self._text)


# ── build_runners returns the right types ─────────────────────────────────

def test_build_runners_returns_persisting_and_tester(tmp_path: Path) -> None:
    db, paths, provider = _setup(tmp_path)
    persisting, tester = build_runners(paths, db, provider)

    assert isinstance(persisting, PersistingBackupRunner)
    assert isinstance(tester, DirectBackupRunner)
    assert persisting is not tester


# ── persisting device_source sees devices added after construction ────────

def test_build_runners_device_source_is_live(tmp_path: Path) -> None:
    db, paths, provider = _setup(tmp_path)
    DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))

    persisting, _tester = build_runners(paths, db, provider)

    # Add a second device AFTER build_runners.
    DeviceRepo(db).add(Device(
        name="r2", host="10.0.0.2", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))

    # The persisting runner must see r2 on the next run_all.
    stub = _StubConnect(_config("any"))
    with patch.object(driver_mod, "ConnectHandler", stub):
        results = persisting.run_all()

    names = sorted(r.device.name for r in results)
    assert names == ["r1", "r2"], names


# ── run_one through persisting runner writes run and snapshot rows ────────

def test_run_one_through_persisting_runner_persists(tmp_path: Path) -> None:
    db, paths, provider = _setup(tmp_path)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    persisting, _tester = build_runners(paths, db, provider)

    stub = _StubConnect(_config("r1"))
    with patch.object(driver_mod, "ConnectHandler", stub):
        result = persisting.run_one(dev)

    assert result.status is RunStatus.SUCCESS
    assert len(RunRepo(db).list_for_device(dev.id, limit=10)) == 1
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1
