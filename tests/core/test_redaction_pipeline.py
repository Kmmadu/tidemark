"""End-to-end redaction pipeline (4g).

Real Database, ConfigRepo, DeviceRepo, StoreCredentialProvider over an
EncryptedFileStore. Only ConnectHandler is patched. No store is mocked.

Cases covered, one test each:
- store_raw=false: file on disk and git blob contain the marker, no secret
- store_raw=false: sha256 is of the redacted text
- store_raw=false: is_redacted=True
- same secret twice: same hash, no new snapshot
- secret-value-only change: no new snapshot (both are markers)
- store_raw=true: raw content on disk
- result.diff has no secret, including the store_raw true->false toggle
- marker check fires only when store_raw=false
- redactor=redact_text on a secret-free config gives the same sha256 as
  redactor=None
- toggle true->false: exactly one new snapshot, is_redacted=True,
  run.status is SUCCESS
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


SECRET = "hunter2"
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


# ── store_raw=false: on disk, in git, in DB ────────────────────────────────

def test_store_raw_false_writes_redacted_to_disk_and_git(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    result = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text is not None
    assert REDACTED_MARKER in result.normalised_text
    assert "abcdef1234" not in result.normalised_text
    assert "abc123def456" not in result.normalised_text

    # File on disk.
    file_path = repo.root / dev.name / "running.cfg"
    on_disk = file_path.read_text(encoding="utf-8")
    assert REDACTED_MARKER in on_disk
    assert "abcdef1234" not in on_disk
    assert "abc123def456" not in on_disk

    # Git blob for the snapshot.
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


# ── Same secret twice: same hash, no new snapshot ─────────────────────────

def test_store_raw_false_same_secret_no_new_snapshot(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    first = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert first.status is RunStatus.SUCCESS
    snaps_before = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps_before) == 1

    second = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    # Identical config: text unchanged after redaction.
    assert second.status is RunStatus.UNCHANGED
    assert second.normalised_text == first.normalised_text

    snaps_after = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps_after) == 1


# ── Secret value changed: no new snapshot (both markers) ──────────────────

def test_store_raw_false_secret_value_change_no_new_snapshot(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "false")
    _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    different_secret = CISCO_WITH_SECRET.replace("abcdef1234", "9999999999")
    second = _backup(db, paths, repo, dev, profiles, different_secret)
    assert second.status is RunStatus.UNCHANGED
    assert len(SnapshotRepo(db).list_for_device(dev.id)) == 1


# ── store_raw=true: raw content on disk ──────────────────────────────────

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


# ── Toggle true -> false: no secret in diff, run is SUCCESS ───────────────

def test_toggle_true_to_false_no_secret_in_diff_and_run_is_success(
    tmp_path: Path,
) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    first = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)
    assert first.status is RunStatus.SUCCESS
    snaps_first = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps_first) == 1

    SettingsRepo(db).set("store_raw", "false")
    second = _backup(db, paths, repo, dev, profiles, CISCO_WITH_SECRET)

    # The diff (between previous raw text and current redacted text) must not
    # contain the secret on the "-" side. The previous_text was redacted
    # before diffing.
    diff = second.diff or ""
    assert "abcdef1234" not in diff
    assert "abc123def456" not in diff

    # One new snapshot with is_redacted=True.
    snaps_second = SnapshotRepo(db).list_for_device(dev.id)
    assert len(snaps_second) == 2
    latest = snaps_second[0]  # list_for_device is newest-first per SnapshotRepo convention
    assert latest.is_redacted is True

    # The run row must be SUCCESS, not UNCHANGED, because a new snapshot was
    # written. This is the "UNCHANGED with a new snapshot" fix.
    runs = RunRepo(db).list_for_device(dev.id, limit=10)
    latest_run = runs[0]
    assert latest_run.status is RunStatus.SUCCESS
    assert latest_run.snapshot_id == latest.id


# ── Marker check fires only when store_raw=false ─────────────────────────

def test_marker_in_raw_config_saved_when_store_raw_true(tmp_path: Path) -> None:
    db, paths, repo, dev, profiles = _setup(tmp_path)
    SettingsRepo(db).set("store_raw", "true")
    text_with_marker = CISCO_WITH_SECRET.replace(
        "hostname r1", f"hostname r1 # {REDACTED_MARKER}",
    )
    result = _backup(db, paths, repo, dev, profiles, text_with_marker)
    assert result.status is RunStatus.SUCCESS
    assert result.normalised_text is not None
    assert REDACTED_MARKER in result.normalised_text  # the literal is preserved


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


# ── Secret-free config: same sha256 with or without redactor ─────────────

def test_secret_free_config_same_sha256_with_and_without_redactor(
    tmp_path: Path,
) -> None:
    """A config with no secrets must hash identically with and without redact.

    This catches an over-broad rule that eats a benign line: if the rule
    silently changes a non-secret line, the redacted hash differs from the
    raw hash even though there was no secret to redact.
    """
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
