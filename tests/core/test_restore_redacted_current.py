"""plan_restore refuses when current_text is redacted (4g)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.redact import REDACTED_MARKER, redact_text
from tidemark.core.restore import RestoreError, plan_restore
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo
from tidemark.store.service import backup_and_persist


def _setup(tmp_path: Path) -> tuple[Database, Paths, ConfigRepo, Device, ProfileRegistry]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)
    profiles = ProfileRegistry()
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    return db, paths, repo, dev, profiles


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


def _config(hostname: str) -> str:
    """Realistic cisco_ios config, above min_length (200)."""
    return (
        "Building configuration...\n\n"
        "Current configuration : 1234 bytes\n"
        f"hostname {hostname}\n"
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


def test_plan_restore_refuses_redacted_current_text(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    text = _config("r1")
    stub = _StubConnect(text)
    with patch.object(driver_mod, "ConnectHandler", stub):
        backup_and_persist(
            dev, profiles.get(dev.profile_id), Credentials("u", "p"),
            db, repo, state_dir=paths.state_dir, retries=0,
        )

    from tidemark.store.repositories import SnapshotRepo
    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None

    redacted_current = redact_text(text)
    # Even though the config has no secrets, prepend a fake marker so we can
    # prove the guard fires on the marker itself, not on the redaction.
    redacted_current_with_marker = REDACTED_MARKER + "\n" + redacted_current

    with pytest.raises(RestoreError, match="refreshed configuration is redacted"):
        plan_restore(
            dev, profiles.get(dev.profile_id), snap.id, db, repo,
            current_text=redacted_current_with_marker,
        )


def test_plan_restore_refuses_when_store_raw_is_false(tmp_path: Path) -> None:
    """With store_raw=false the target snapshot is redacted and refused.

    The target snapshot in this test was written while store_raw=false, so
    ``is_redacted=True``. ``plan_restore`` refuses it via the pre-existing
    ``is_redacted`` check. That check runs before the ``store_raw_now``
    check, so the message is the "was stored with redaction" one, not the
    "restore is disabled while store_raw=false" one. The new current_text
    marker guard does not fire because this config has no secrets and so
    contains no marker.

    This test pins the is_redacted message specifically, and asserts the
    new marker-guard message is absent — proving the guard we care about is
    the pre-existing one, not a side-effect of the 4g change.
    """
    from tidemark.store.repositories import SettingsRepo, SnapshotRepo
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")

    text = _config("r1")
    stub = _StubConnect(text)
    with patch.object(driver_mod, "ConnectHandler", stub):
        result = backup_and_persist(
            dev, profiles.get(dev.profile_id), Credentials("u", "p"),
            db, repo, state_dir=paths.state_dir, retries=0,
        )
    assert result.normalised_text is not None
    # Sanity: this config has no secrets, so redaction is a no-op.
    assert REDACTED_MARKER not in result.normalised_text

    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None

    with pytest.raises(RestoreError) as exc_info:
        plan_restore(
            dev, profiles.get(dev.profile_id), snap.id, db, repo,
            current_text=result.normalised_text,
        )
    msg = str(exc_info.value)
    # The pre-existing is_redacted guard fires (target snapshot is redacted):
    assert "was stored with redaction" in msg
    # The new current_text marker guard does NOT fire:
    assert "refreshed configuration is redacted" not in msg
