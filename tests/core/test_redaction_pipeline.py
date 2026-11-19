"""End-to-end redaction pipeline (4g, 4g-2).

Real Database, ConfigRepo, DeviceRepo, StoreCredentialProvider over an
EncryptedFileStore. Only ConnectHandler is patched. No store is mocked.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials
from tidemark.core.models import Device, RunStatus
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.redact import REDACTED_MARKER, redact_text
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, RunRepo, SettingsRepo, SnapshotRepo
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
        self.calls = 0

    def __call__(self, **_kwargs) -> _StubConnection:
        self.calls += 1
        return _StubConnection(self._text)


CISCO_WITH_SECRET = (
    "Building configuration...\n\n"
    "hostname r1\n"
    "!\n"
    "version 15.2\n"
    "username admin secret 5 abcdef1234\n"
    "enable secret 5 abc123def456\n"
    "!\n"
    "interface GigabitEthernet0/1\n"
    " ip address 10.0.0.1 255.255.255.0\n"
    " no shutdown\n"
    "!\n"
    "end\n"
)


def _backup(db, paths, repo, dev, profiles, text: str):
    stub = _StubConnect(text)
    with patch.object(driver_mod, "ConnectHandler", stub):
        return backup_and_persist(
            dev, profiles.get(dev.profile_id), Credentials("u", "p"),
            db, repo, state_dir=paths.state_dir, retries=0,
        )


def test_store_raw_false_writes_redacted_to_disk_and_git(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    result = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text is not None
    assert REDACTED_MARKER in result.normalised_text
    assert "abcdef1234" not in result.normalised_text
    assert "abc123def456" not in result.normalised_text

    file_path = repo.root / dev.name / "running.cfg"
    on_disk = file_path.read_text(encoding="utf-8")
    assert REDACTED_MARKER in on_disk
    assert "abcdef1234" not in on_disk
    assert "abc123def456" not in on_disk

    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None
    assert snap.is_redacted is True
    commit_sha = getattr(snap, "commit_sha", None)
    assert commit_sha
    blob = repo.read_at(commit_sha, f"{dev.name}/running.cfg")
    assert REDACTED_MARKER in blob
    assert "abcdef1234" not in blob
    assert "abc123def456" not in blob


def test_store_raw_false_sha256_is_of_redacted_text(tmp_path: Path) -> None:
    import hashlib
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    result = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert result.normalised_text is not None
    expected = hashlib.sha256(result.normalised_text.encode("utf-8")).hexdigest()
    assert result.sha256 == expected


def test_store_raw_false_same_secret_no_new_snapshot(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    first = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert first.status is RunStatus.SUCCESS
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1

    second = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert second.status is RunStatus.UNCHANGED
    assert second.normalised_text == first.normalised_text
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1


def test_store_raw_false_secret_value_change_no_new_snapshot(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    different_secret = CISCO_WITH_SECRET.replace("abcdef1234", "9999999999")
    second = _backup(db, paths, repo, dev, profiles, different_secret)
    assert second.status is RunStatus.UNCHANGED
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1


def test_store_raw_true_writes_raw(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    result = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text is not None
    assert REDACTED_MARKER not in result.normalised_text
    assert "abcdef1234" in result.normalised_text

    file_path = repo.root / dev.name / "running.cfg"
    on_disk = file_path.read_text(encoding="utf-8")
    assert "abcdef1234" in on_disk

    snap = SnapshotRepo(db).latest_for_device(dev.id)
    assert snap is not None
    assert snap.is_redacted is False


def test_toggle_true_to_false_no_secret_in_diff_and_run_is_success(
    tmp_path: Path,
) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    first = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert first.status is RunStatus.SUCCESS
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1

    SettingsRepo(db).set("store_raw", "false")
    second = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    diff = second.diff or ""
    assert "abcdef1234" not in diff
    assert "abc123def456" not in diff

    snaps_second = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps_second) == 2
    latest = snaps_second[0]
    assert latest.is_redacted is True

    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    latest_run = runs[0]
    assert latest_run.status is RunStatus.SUCCESS
    assert latest_run.snapshot_id == latest.id


def test_toggle_true_to_false_real_change_no_secret_in_diff(
    tmp_path: Path,
) -> None:
    """4g-2: the same toggle, but the config genuinely changes.

    Previous test proved the "no change after redaction" path. This one
    proves the "real change" path: the diff is non-empty, it reflects the
    real change, and it contains no secret from the previous (raw) snapshot.
    """
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    SettingsRepo(db).set("store_raw", "false")
    changed = CISCO_WITH_SECRET.replace(
        "interface GigabitEthernet0/1\n",
        "interface GigabitEthernet0/1\n description new\n",
    )
    second = _backup(db, paths, repo, dev, profiles, changed)

    diff = second.diff or ""
    assert "description new" in diff
    assert "abcdef1234" not in diff
    assert "abc123def456" not in diff


def test_marker_in_raw_config_saved_when_store_raw_true(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    text_with_marker = CISCO_WITH_SECRET.replace(
        "hostname r1", f"hostname r1 # {REDACTED_MARKER}",
    )
    result = _backup(db, paths, repo, dev, profiles, text_with_marker)
    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text is not None
    assert REDACTED_MARKER in result.normalised_text


def test_marker_in_raw_config_refused_when_store_raw_false(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    text_with_marker = CISCO_WITH_SECRET.replace(
        "hostname r1", f"hostname r1 # {REDACTED_MARKER}",
    )
    result = _backup(db, paths, repo, dev, profiles, text_with_marker)
    assert result.status is RunStatus.FAILED
    assert REDACTED_MARKER in (result.error or "")
    assert SnapshotRepo(db).list_for_device(dev.id) == []


def test_secret_free_config_same_sha256_with_and_without_redactor(
    tmp_path: Path,
) -> None:
    """A config with no secrets must hash identically with and without redact."""
    from tidemark.core.engine import run_backup

    plain = (
        "Building configuration...\n\n"
        "hostname r1\n"
        "!\n"
        "version 15.2\n"
        "no service password-encryption\n"
        "!\n"
        "interface GigabitEthernet0/1\n"
        " ip address 10.0.0.1 255.255.255.0\n"
        " no shutdown\n"
        "!\n"
        "end\n"
    )

    class _Conn:
        def send_command(self, cmd: str, **_: object) -> str:
            return plain
        def enable(self) -> None:
            pass
        def disconnect(self) -> None:
            pass

    class _Ch:
        def __call__(self, **_kw) -> _Conn:
            return _Conn()

    db, paths, repo, dev, profiles = _setup(tmp_path)
    profile = profiles.get(dev.profile_id)

    with patch.object(driver_mod, "ConnectHandler", _Ch()):
        no_redactor = run_backup(
            dev, profile, Credentials("u", "p"), previous_text=None,
        )
    with patch.object(driver_mod, "ConnectHandler", _Ch()):
        with_redactor = run_backup(
            dev, profile, Credentials("u", "p"), previous_text=None,
            redactor=redact_text,
        )

    assert no_redactor.sha256 == with_redactor.sha256
    assert no_redactor.normalised_text == with_redactor.normalised_text
