"""``tidemark backup --all`` — the per-ref auth breaker on the CLI path.

M3.1-4j-fix. The 4j patch passed a tracker into ``backup_and_persist`` from
``cmd_backup`` but nothing ever asked it whether to proceed, so one wrong
shared credential still produced one failed login per device. These tests run
``cmd_backup`` in-process against a real database under a temporary XDG tree,
with ``--use-env-credentials`` so no credential file or passphrase is needed.
Only ``ConnectHandler`` is patched.

``cmd_backup`` is called directly rather than through a subprocess because the
patch has to be in this process.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from unittest.mock import patch

import pytest
from netmiko.exceptions import NetmikoAuthenticationException

from tidemark.cli.main import cmd_backup
from tidemark.core import driver as driver_mod
from tidemark.core.models import Device, RunStatus
from tidemark.store.db import Database, migrate
from tidemark.store.paths import default_paths
from tidemark.store.repositories import DeviceRepo, RunRepo

# Looks like a secret on purpose: it must never appear in CLI output or in a
# stored run row.
REF = "hunter2-shaped-ref"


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
        "line con 0\n"
        "line vty 0 4\n"
        " login local\n"
        " transport input ssh\n"
        "!\n"
        "end\n"
    )


class _Connection:
    def send_command(self, command: str, **_: object) -> str:
        return _config("r")

    def enable(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


class _AlwaysAuthFail:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs):
        self.calls += 1
        raise NetmikoAuthenticationException("auth failed")


class _AlwaysOk:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs):
        self.calls += 1
        return _Connection()


@pytest.fixture
def env(tmp_xdg: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """XDG dirs under tmp_path (from conftest) plus env credentials."""
    monkeypatch.setenv("TIDEMARK_USER", "envuser")
    monkeypatch.setenv("TIDEMARK_PASS", "envpass")
    return tmp_xdg


def _add_devices(names: list[str]) -> list[Device]:
    paths = default_paths()
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    devices = [
        DeviceRepo(db).add(Device(
            name=n, host="127.0.0.1", port=1, profile_id="cisco_ios",
            credential_ref=REF,
        ))
        for n in names
    ]
    db.close()
    return devices


def _rows(device_id: int):
    paths = default_paths()
    db = Database(paths.db_path)
    try:
        return RunRepo(db).list_for_device(device_id, limit=10)
    finally:
        db.close()


def _args() -> argparse.Namespace:
    return argparse.Namespace(all=True, device=None, use_env_credentials=True)


def test_backup_all_wrong_credential_two_logins_three_skips(
    env: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    devices = _add_devices(["r1", "r2", "r3", "r4", "r5"])

    stub = _AlwaysAuthFail()
    with patch.object(driver_mod, "ConnectHandler", stub):
        rc = cmd_backup(_args())

    out = capsys.readouterr().out
    assert rc == 1
    assert stub.calls == 2, f"expected 2 login attempts, got {stub.calls}\n{out}"
    assert out.count("[SKIPPED]") == 3, out
    assert out.count("[FAILED]") == 2, out
    assert "5 FAILED" in out
    assert REF not in out

    skipped_rows = 0
    for d in devices:
        rows = _rows(d.id)
        assert len(rows) == 1, (d.name, rows)
        assert rows[0].status is RunStatus.FAILED
        assert REF not in (rows[0].error or "")
        if "skipped:" in (rows[0].error or ""):
            skipped_rows += 1
    assert skipped_rows == 3


def test_backup_all_good_credential_is_not_blocked(
    env: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    devices = _add_devices(["r1", "r2", "r3"])

    stub = _AlwaysOk()
    with patch.object(driver_mod, "ConnectHandler", stub):
        rc = cmd_backup(_args())

    out = capsys.readouterr().out
    assert rc == 0, out
    assert stub.calls == 3
    assert out.count("[OK]") == 3, out
    assert "[SKIPPED]" not in out
    for d in devices:
        rows = _rows(d.id)
        assert len(rows) == 1 and rows[0].status is RunStatus.SUCCESS
