"""RestoreWizard resolves credentials via the provider, not read_credentials."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from tidemark.core import engine as engine_mod
from tidemark.core.credentials import (
    Credentials,
    StaticCredentialProvider,
)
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
    return db, paths, device


class _EmptyProvider:
    """A provider whose lookups always fail."""
    def get(self, ref: str) -> Credentials | None:
        return None


def test_wizard_uses_provider_for_credentials(tmp_path: Path, qapp) -> None:
    db, paths, device = _seeded(tmp_path)
    provider = StaticCredentialProvider(Credentials("alice", "pw"))
    runner = DirectBackupRunner([device], ProfileRegistry(), provider)
    wizard = RestoreWizard(db, paths, device, runner, provider=provider)

    snaps = __import__("tidemark.store.repositories", fromlist=["SnapshotRepo"]) \
        .SnapshotRepo(db).list_for_device(device.id)
    wizard._holder["_snap_id"] = snaps[-1].id  # noqa: SLF001
    with patch.object(engine_mod.Driver, "fetch",
                      return_value=FetchResult(
                          text="hostname r1\ninterface Gi0/1\n ip address 10.0.0.1 255.255.255.0\n")):
        wizard._plan_page.start_refresh()  # noqa: SLF001
        from PySide6.QtCore import QCoreApplication
        for _ in range(100):
            QCoreApplication.processEvents()
            if not wizard._plan_page._refresh_pending:  # noqa: SLF001
                break
            import time
            time.sleep(0.05)

    plan = wizard._holder.get("plan")  # noqa: SLF001
    assert plan is not None

    assert wizard._provider is provider  # noqa: SLF001

    from tidemark.core.credentials import resolve_credentials
    resolved = resolve_credentials(device, wizard._provider)  # noqa: SLF001
    assert resolved.username == "alice"


def test_wizard_with_missing_provider_ref_shows_error(
    tmp_path: Path, qapp,
) -> None:
    """If the provider can't resolve the device's ref at apply time,
    _start_restore shows the error instead of proceeding.

    The plan-page refresh needs a working provider, so the plan is built
    with a ``StaticCredentialProvider``; then ``wizard._provider`` is
    swapped for an empty one just before ``_start_restore``. The plan must
    have real operations — a "no_changes" plan would short-circuit at the
    ``plan.status == "no_changes"`` check *before* credential resolution,
    which is a different behaviour that the other tests cover.

    To produce operations: refresh the device to the older "hostname r1"
    config, but target the newest snapshot (which also has the interface
    block). ``plan_operations(current="hostname r1",
    target="hostname r1\\ninterface Gi0/1 ...",
    allow_removals=False)`` produces AddLine operations.
    """
    db, paths, device = _seeded(tmp_path)

    # Phase 1: build a plan with real operations using a working provider.
    provider = StaticCredentialProvider(Credentials("u", "p"))
    runner = DirectBackupRunner([device], ProfileRegistry(), provider)
    wizard = RestoreWizard(db, paths, device, runner, provider=provider)

    snaps = __import__("tidemark.store.repositories", fromlist=["SnapshotRepo"]) \
        .SnapshotRepo(db).list_for_device(device.id)
    # snaps[0] is the newest snapshot (with interface). Capture its id
    # before the refresh, because the refresh will create yet another
    # snapshot (the reverted config) and shift the list.
    target_id = snaps[0].id
    wizard._holder["_snap_id"] = target_id  # noqa: SLF001

    # Refresh returns the OLDER config so the plan adds the interface back.
    with patch.object(engine_mod.Driver, "fetch",
                      return_value=FetchResult(text="hostname r1\n")):
        wizard._plan_page.start_refresh()  # noqa: SLF001
        from PySide6.QtCore import QCoreApplication
        for _ in range(100):
            QCoreApplication.processEvents()
            if not wizard._plan_page._refresh_pending:  # noqa: SLF001
                break
            import time
            time.sleep(0.05)

    plan = wizard._holder.get("plan")  # noqa: SLF001
    assert plan is not None, "setup: plan must be built with a working provider"
    assert plan.status == "ready", (
        f"setup: plan must have operations, got {plan.status!r}"
    )

    # Phase 2: the credential disappears before apply.
    wizard._provider = _EmptyProvider()  # noqa: SLF001

    wizard._plan_page._rebuild_checks(plan)  # noqa: SLF001
    for cb in wizard._plan_page._ack.values():  # noqa: SLF001
        cb.setChecked(True)
    wizard._confirm_page._typed.setText(plan.confirm_token)  # noqa: SLF001

    # _start_restore must refuse: resolve_credentials raises
    # CredentialNotFound, and no RestoreWorker is created.
    wizard._start_restore()  # noqa: SLF001
    assert wizard._restore_running is False  # noqa: SLF001
    text = wizard._result_label.text().lower()  # noqa: SLF001
    assert "not found" in text or "no default" in text, text
