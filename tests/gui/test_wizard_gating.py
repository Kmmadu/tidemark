"""Restore wizard gating: Finish enabled only for matching token; ack required."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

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


def _seeded(tmp_path: Path):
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
    for text in ("hostname r1\n",
                 "hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n"):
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
    return db, paths, device, runner


def test_confirm_page_requires_exact_token(tmp_path: Path, qapp) -> None:
    db, paths, device, runner = _seeded(tmp_path)
    wizard = RestoreWizard(db, paths, device, runner)

    wizard._holder["_snap_id"] = (  # noqa: SLF001 - test introspection
        __import__("tidemark.store.repositories", fromlist=["SnapshotRepo"])
        .SnapshotRepo(db).list_for_device(device.id)[-1].id
    )
    with patch.object(engine_mod.Driver, "fetch",
                      return_value=FetchResult(
                          text="hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n")):
        wizard._plan_page.start_refresh()  # noqa: SLF001
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.processEvents()
        # Wait for the worker: poll for _refresh_pending going False.
        for _ in range(100):
            QCoreApplication.processEvents()
            if not wizard._plan_page._refresh_pending:  # noqa: SLF001
                break
            import time
            time.sleep(0.05)

    plan = wizard._holder.get("plan")  # noqa: SLF001
    assert plan is not None, "plan should be computed from refreshed state"

    wizard._plan_page._rebuild_checks(plan)  # noqa: SLF001
    for cb in wizard._plan_page._ack.values():  # noqa: SLF001
        cb.setChecked(True)

    wizard._confirm_page._typed.setText("wrong")  # noqa: SLF001
    assert not wizard._confirm_page.isComplete()  # noqa: SLF001
    wizard._confirm_page._typed.setText(plan.confirm_token)  # noqa: SLF001
    assert wizard._confirm_page.isComplete()  # noqa: SLF001
