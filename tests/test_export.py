"""Exporting a stored snapshot to a file."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tidemark.core.models import Device, Snapshot
from tidemark.store import export as ex
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo, SnapshotRepo

TEXT = "/interface bridge add name=bridge1\n/ip address add address=10.0.0.1/24 interface=bridge1\n"
WHEN = datetime(2026, 12, 19, 22, 10, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    migrate(db)
    repo = ConfigRepo(tmp_path / "configs")
    device = DeviceRepo(db).add(Device(
        name="chr-lab", host="h", port=22, profile_id="mikrotik_routeros",
        credential_ref="default", enabled=True,
    ))
    path, _committed, sha = repo.store_normal("chr-lab", TEXT, WHEN)
    snap = SnapshotRepo(db).add(Snapshot(
        device_id=device.id, taken_at_utc=WHEN, sha256="a" * 64, path=str(path),
        size=len(TEXT), commit_sha=sha,
    ))
    return db, repo, device, snap, tmp_path


def test_suggested_name_uses_rsc_for_mikrotik_and_cfg_otherwise(env) -> None:
    _db, _repo, _device, snap, _ = env
    assert ex.suggested_filename("chr-lab", snap, "mikrotik_routeros") == "chr-lab-2026-12-19-2210.rsc"
    assert ex.suggested_filename("core", snap, "cisco_ios") == "core-2026-12-19-2210.cfg"


def test_export_writes_exactly_the_stored_text_readable_only_by_owner(env) -> None:
    db, repo, _device, snap, tmp = env
    out = ex.export_snapshot(db, repo, snap, tmp / "out.rsc")
    assert out.read_text() == TEXT
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


def test_export_reads_the_snapshot_not_the_latest_file(env) -> None:
    db, repo, device, old, tmp = env
    repo.store_normal("chr-lab", TEXT + "/system identity set name=new\n",
                      datetime(2026, 12, 20, tzinfo=UTC))
    out = ex.export_snapshot(db, repo, old, tmp / "old.rsc")
    assert "name=new" not in out.read_text()


def test_export_refuses_a_redacted_snapshot_unless_allowed(env) -> None:
    db, repo, _device, snap, tmp = env
    snap.is_redacted = True
    with pytest.raises(ex.ExportError, match="secrets removed"):
        ex.export_snapshot(db, repo, snap, tmp / "r.rsc")
    assert not (tmp / "r.rsc").exists()
    assert ex.export_snapshot(db, repo, snap, tmp / "r.rsc", allow_redacted=True).exists()


def test_export_does_not_overwrite_by_default(env) -> None:
    db, repo, _device, snap, tmp = env
    (tmp / "x.rsc").write_text("keep me")
    with pytest.raises(ex.ExportError, match="already exists"):
        ex.export_snapshot(db, repo, snap, tmp / "x.rsc")
    assert (tmp / "x.rsc").read_text() == "keep me"
    ex.export_snapshot(db, repo, snap, tmp / "x.rsc", overwrite=True)
    assert (tmp / "x.rsc").read_text() == TEXT


def test_export_to_a_missing_folder_is_a_plain_error(env) -> None:
    db, repo, _device, snap, tmp = env
    with pytest.raises(ex.ExportError, match="does not exist"):
        ex.export_snapshot(db, repo, snap, tmp / "nope" / "x.rsc")


def test_load_hint_only_for_mikrotik() -> None:
    assert "/import file-name=" in ex.load_hint("mikrotik_routeros")
    assert ex.load_hint("cisco_ios") == ""


def test_export_command_saves_the_latest_snapshot(env, monkeypatch) -> None:
    import subprocess
    import sys
    db, repo, device, snap, tmp = env
    db.close()
    # Point the command at the same folders the fixture used.
    home = tmp / "xdg"
    (home / "data" / "tidemark").mkdir(parents=True)
    from tidemark.store.paths import default_paths
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    paths = default_paths()
    paths.ensure_dirs()
    db2 = Database(paths.db_path)
    migrate(db2)
    repo2 = ConfigRepo(paths.configs_git_dir)
    dev = DeviceRepo(db2).add(Device(
        name="chr-lab", host="h", port=22, profile_id="mikrotik_routeros",
        credential_ref="default", enabled=True,
    ))
    path, _c, sha = repo2.store_normal("chr-lab", TEXT, WHEN)
    s = SnapshotRepo(db2).add(Snapshot(
        device_id=dev.id, taken_at_utc=WHEN, sha256="c" * 64, path=str(path),
        size=len(TEXT), commit_sha=sha,
    ))
    from tidemark.core.models import BackupRun, RunStatus
    from tidemark.store.repositories import RunRepo
    RunRepo(db2).add(BackupRun(device_id=dev.id, started_at_utc=WHEN, finished_at_utc=WHEN,
                               status=RunStatus.SUCCESS, snapshot_id=s.id))
    db2.close()
    out = tmp / "cli-out.rsc"

    def run(*args: str):
        return subprocess.run(
            [sys.executable, "-m", "tidemark.cli.main", *args],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )

    r = run("export", "chr-lab", "-o", str(out))
    assert r.returncode == 0, r.stderr
    assert out.read_text() == TEXT
    assert "/import file-name=cli-out.rsc" in r.stdout
    again = run("export", "chr-lab", "-o", str(out))
    assert again.returncode == 1 and "--force" in again.stderr
    assert run("export", "nope").returncode == 1
