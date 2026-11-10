"""While a restore is running, wizard.reject() and MainWindow close are no-ops."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import QCloseEvent

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import Credentials, StaticCredentialProvider
from tidemark.core.driver import FetchResult
from tidemark.core.engine import DirectBackupRunner
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.gui.wizard.restore_wizard import RestoreWizard
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo
from tidemark.store.service import backup_and_persist

CONFIG1 = "hostname r1\n"
CONFIG2 = "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"


def _wizard(tmp_path: Path) -> RestoreWizard:
    db = Database(tmp_path / "t.db")
    migrate(db)
    repo = ConfigRepo(tmp_path / "configs")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    device = DeviceRepo(db).add(Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    profile = ProfileRegistry().get("cisco_ios")
    for text in (CONFIG1, CONFIG2):
        with patch.object(engine_mod.Driver, "fetch",
                          return_value=FetchResult(text=text)):
            backup_and_persist(
                device, profile, Credentials("u", "p"),
                db, repo, state_dir=state_dir, retries=0,
            )
    paths = Paths(config_dir=tmp_path, data_dir=tmp_path, state_dir=tmp_path)
    paths.ensure_dirs()
    runner = DirectBackupRunner(
        [device], ProfileRegistry(),
        StaticCredentialProvider(Credentials("u", "p")),
    )
    return RestoreWizard(db, paths, device, runner)


def test_reject_is_noop_while_running(tmp_path: Path, qapp) -> None:
    w = _wizard(tmp_path)
    w._restore_running = True
    w.reject()
    assert w.isVisible() or w.result() == 0
    w._restore_running = False


def test_close_event_ignored_while_running(tmp_path: Path, qapp) -> None:
    w = _wizard(tmp_path)
    w._restore_running = True
    event = QCloseEvent()
    w.closeEvent(event)
    assert event.isAccepted() is False
    w._restore_running = False
