"""``StoreCredentialProvider`` — the only correct store→provider bridge.

F1 (critical, 2026-11-12): passing the store itself as a provider made
``resolve_credentials`` return a ``tuple``, so every backup/restore via the
real credential store failed. These tests exercise real stores end to end
with no mocking of the store, so the class of bug cannot come back.
"""

from __future__ import annotations

import types
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from tidemark.core import driver as driver_mod
from tidemark.core import engine as engine_mod
from tidemark.core.credentials import (
    CredentialNotFound,
    Credentials,
    resolve_credentials,
)
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.store.credentials import (
    CredentialStoreLocked,
    EncryptedFileStore,
    KeyringStore,
    StaticPassphraseProvider,
    StoreCredentialProvider,
    WrongPassphrase,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import default_paths
from tidemark.store.repositories import DeviceRepo, SnapshotRepo

# ── Helpers ────────────────────────────────────────────────────────────────

def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    migrate(db)
    return db


def _file_store(
    tmp_path: Path, db: Database, passphrase: str = "correct",
) -> EncryptedFileStore:
    return EncryptedFileStore(
        tmp_path / "creds.enc",
        StaticPassphraseProvider(passphrase),
        db,
    )


def _device(ref: str | None = "default") -> Device:
    return Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref=ref,
    )


# ── EncryptedFileStore + adapter ───────────────────────────────────────────

def test_adapter_file_store_returns_credentials(tmp_path: Path) -> None:
    db = _db(tmp_path)
    store = _file_store(tmp_path, db)
    store.set("default", "alice", "s3cret")
    provider = StoreCredentialProvider(store)

    creds = provider.get("default")
    assert isinstance(creds, Credentials)
    assert creds.username == "alice"
    assert creds.password == "s3cret"
    assert creds.enable_secret is None
    db.close()


def test_adapter_file_store_missing_ref_returns_none(tmp_path: Path) -> None:
    db = _db(tmp_path)
    store = _file_store(tmp_path, db)
    provider = StoreCredentialProvider(store)

    assert provider.get("nope") is None
    db.close()


def test_adapter_propagates_wrong_passphrase(tmp_path: Path) -> None:
    """WrongPassphrase is NOT a missing ref. The adapter must not swallow it."""
    db = _db(tmp_path)
    _file_store(tmp_path, db, "correct").set("default", "alice", "s3cret")

    wrong = _file_store(tmp_path, db, "wrong")
    with pytest.raises(WrongPassphrase):
        StoreCredentialProvider(wrong).get("default")
    db.close()


# ── KeyringStore + adapter ─────────────────────────────────────────────────

def test_adapter_keyring_store_returns_credentials(
    tmp_path: Path, in_memory_keyring: None,
) -> None:
    db = _db(tmp_path)
    store = KeyringStore(db)
    store.set("default", "alice", "s3cret")
    provider = StoreCredentialProvider(store)

    creds = provider.get("default")
    assert isinstance(creds, Credentials)
    assert (creds.username, creds.password) == ("alice", "s3cret")
    db.close()


def test_adapter_keyring_store_missing_ref_returns_none(
    tmp_path: Path, in_memory_keyring: None,
) -> None:
    db = _db(tmp_path)
    provider = StoreCredentialProvider(KeyringStore(db))
    assert provider.get("nope") is None
    db.close()


# ── Chain regression test (the F1 shape) ───────────────────────────────────

def test_resolve_credentials_through_adapter_returns_credentials(
    tmp_path: Path,
) -> None:
    """Regression for F1: resolve_credentials used to return a tuple when
    handed the store. Through the adapter it must return Credentials."""
    db = _db(tmp_path)
    store = _file_store(tmp_path, db)
    store.set("default", "alice", "s3cret")

    resolved = resolve_credentials(_device("default"), StoreCredentialProvider(store))
    assert isinstance(resolved, Credentials)
    assert resolved.username == "alice"
    assert resolved.password == "s3cret"

    with pytest.raises(
        CredentialNotFound,
        match="references a credential that is not in the credential store",
    ):
        resolve_credentials(_device("r1"), StoreCredentialProvider(store))
    db.close()


# ── run_backup sees the exact strings ──────────────────────────────────────

def test_run_backup_passes_adapter_credentials_to_connect(
    tmp_path: Path, fake_connect_handler,
) -> None:
    db = _db(tmp_path)
    store = _file_store(tmp_path, db)
    store.set("default", "alice", "s3cret")
    creds = resolve_credentials(_device(), StoreCredentialProvider(store))

    seen: dict[str, object] = {}

    class Capturing(fake_connect_handler):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            seen.update(kwargs)

    profile = ProfileRegistry().get("cisco_ios")
    with patch.object(driver_mod, "ConnectHandler", Capturing):
        engine_mod.run_backup(
            _device(), profile, creds,
            previous_text=None, retries=0,
        )

    assert seen.get("username") == "alice"
    assert seen.get("password") == "s3cret"
    db.close()


# ── CLI end to end against a real file store ───────────────────────────────

def test_cli_backup_writes_snapshot_with_real_file_store(
    tmp_path: Path, tmp_xdg: Path, monkeypatch: pytest.MonkeyPatch,
    fake_connect_handler,
) -> None:
    # `cmd_backup` calls `default_paths()` itself; `tmp_xdg` redirects XDG_*
    # so we never touch the real config. Do NOT construct Paths here.
    paths = default_paths()
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    ConfigRepo(paths.configs_git_dir)

    monkeypatch.setenv("TIDEMARK_CREDENTIAL_STORE", "file")
    passfile = tmp_path / "pass"
    passfile.write_text("passphrase\n", encoding="utf-8")
    passfile.chmod(0o600)
    monkeypatch.setenv("TIDEMARK_PASSPHRASE_FILE", str(passfile))
    monkeypatch.delenv("TIDEMARK_USER", raising=False)
    monkeypatch.delenv("TIDEMARK_PASS", raising=False)

    store = EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        StaticPassphraseProvider("passphrase"),
        db,
    )
    store.set("default", "alice", "s3cret")
    DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    db.close()

    # Realistic cisco_ios running-config, comfortably above the profile's
    # min_length (200). Contents don't matter for this test; length does.
    text = (
        "Building configuration...\n\n"
        "Current configuration : 1234 bytes\n"
        "!\n"
        "version 15.2\n"
        "service timestamps debug datetime msec\n"
        "service timestamps log datetime msec\n"
        "no service password-encryption\n"
        "!\n"
        "hostname r1\n"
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

    class Stub(fake_connect_handler):
        outputs = {"show running-config": text}

    from tidemark.cli.main import main as cli_main
    with patch.object(driver_mod, "ConnectHandler", Stub):
        rc = cli_main(["backup", "--device", "r1"])
    assert rc == 0

    db2 = Database(paths.db_path)
    try:
        dev = DeviceRepo(db2).get_by_name("r1")
        assert dev is not None and dev.id is not None
        snaps = SnapshotRepo(db2).list_for_device(dev.id)
        assert len(snaps) == 1
        assert snaps[0].sha256
    finally:
        db2.close()


# ── Wizard: adapter resolves; locked store shows error, no worker ─────────

def test_wizard_with_adapter_resolves_credentials(
    tmp_path: Path, tmp_xdg: Path, qapp,
) -> None:
    """The wizard, given a StoreCredentialProvider over a real store,
    resolves to a Credentials instance — not a tuple."""
    from tidemark.core.engine import DirectBackupRunner
    from tidemark.gui.wizard.restore_wizard import RestoreWizard

    paths = default_paths()
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    ConfigRepo(paths.configs_git_dir)

    store = EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        StaticPassphraseProvider("passphrase"), db,
    )
    store.set("default", "alice", "s3cret")

    device = DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    provider = StoreCredentialProvider(store)
    runner = DirectBackupRunner([device], ProfileRegistry(), provider)
    wizard = RestoreWizard(db, paths, device, runner, provider=provider)

    resolved = resolve_credentials(wizard._device, wizard._provider)  # noqa: SLF001
    assert isinstance(resolved, Credentials)
    assert resolved.username == "alice"
    db.close()


def test_wizard_locked_store_shows_error_and_creates_no_worker(
    tmp_path: Path, tmp_xdg: Path, qapp,
) -> None:
    """A provider whose store raises CredentialStoreLocked must surface the
    message in the wizard's result label, with no RestoreWorker started."""
    from tidemark.core.engine import DirectBackupRunner
    from tidemark.gui.wizard.restore_wizard import RestoreWizard

    paths = default_paths()
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    ConfigRepo(paths.configs_git_dir)

    device = DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))

    class LockedStore:
        kind = "file"
        def get(self, ref: str) -> tuple[str, str]:  # noqa: ARG002
            raise CredentialStoreLocked("the credential store is locked")

    provider = StoreCredentialProvider(LockedStore())
    runner = DirectBackupRunner([device], ProfileRegistry(), provider)
    wizard = RestoreWizard(db, paths, device, runner, provider=provider)

    wizard._holder["plan"] = types.SimpleNamespace(  # noqa: SLF001
        status="ready", confirm_token="r1@1", device=device,
    )
    wizard._confirm_page._typed.setText("r1@1")  # noqa: SLF001

    wizard._start_restore()  # noqa: SLF001
    assert wizard._restore_running is False  # noqa: SLF001
    assert wizard._restore_worker is None  # noqa: SLF001
    assert "locked" in wizard._result_label.text().lower()  # noqa: SLF001
    db.close()
