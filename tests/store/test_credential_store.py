"""Credential store — file round-trip, sticky backend, no silent fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from tidemark.store.credentials import (
    CredentialNotFound,
    CredentialStoreFactory,
    CredentialStoreUnavailable,
    EncryptedFileStore,
    NullPassphraseProvider,
    StaticPassphraseProvider,
    WrongPassphrase,
)
from tidemark.store.db import Database, migrate


def _factory(tmp_path: Path) -> tuple[CredentialStoreFactory, Database]:
    db = Database(tmp_path / "t.db")
    migrate(db)
    return CredentialStoreFactory(tmp_path / "cfg", db), db


def test_file_store_roundtrip(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("passphrase"), db,
    )
    store.set("default", "alice", "s3cret")
    assert store.get("default") == ("alice", "s3cret")
    assert oct((tmp_path / "creds.enc").stat().st_mode & 0o777) == "0o600"
    db.close()


def test_file_store_wrong_passphrase(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("correct"), db,
    )
    store.set("default", "alice", "s3cret")
    wrong = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("wrong"), db,
    )
    with pytest.raises(WrongPassphrase):
        wrong.get("default")
    db.close()


def test_file_store_missing_ref(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("p"), db,
    )
    with pytest.raises(CredentialNotFound):
        store.get("nope")
    db.close()


def test_factory_raises_when_keyring_unusable_and_no_passphrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TIDEMARK_CREDENTIAL_STORE", raising=False)
    monkeypatch.delenv("TIDEMARK_PASSPHRASE_FILE", raising=False)
    monkeypatch.delenv("TIDEMARK_PASSPHRASE", raising=False)
    monkeypatch.setattr(
        "tidemark.store.credentials.probe_keyring",
        lambda *a, **k: (False, "simulated"),
    )
    factory, db = _factory(tmp_path)
    with pytest.raises(CredentialStoreUnavailable):
        factory.open()
    db.close()


def test_factory_no_silent_fallback_from_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TIDEMARK_CREDENTIAL_STORE", raising=False)
    monkeypatch.setattr(
        "tidemark.store.credentials.probe_keyring",
        lambda *a, **k: (False, "simulated"),
    )
    factory, db = _factory(tmp_path)
    factory.set_backend("keyring")

    with pytest.raises(CredentialStoreUnavailable) as excinfo:
        factory.open()
    assert "keyring" in str(excinfo.value)
    assert "migrate-keyring-to-file" in str(excinfo.value)
    assert factory.get_configured_backend() == "keyring"
    assert not (tmp_path / "cfg" / "credentials.enc").exists()
    db.close()


def test_env_override_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIDEMARK_CREDENTIAL_STORE", "file")
    factory, db = _factory(tmp_path)
    store = factory.open(passphrase_provider=StaticPassphraseProvider("p"))
    store.set("default", "u", "p")
    assert store.get("default") == ("u", "p")
    db.close()


# ── 4h: EncryptedFileStore.unlock() ────────────────────────────────────────

def test_unlock_rejects_empty_passphrase(tmp_path: Path) -> None:
    """``unlock()`` refuses empty, whether the file exists or not.

    Empty is not a wrong passphrase; it is a call-site bug. Both the
    existing-file path and the brand-new-file path must refuse it, so a
    caller that bypasses the GUI dialog cannot create an unrecoverable
    ``credentials.enc`` encrypted with an empty passphrase.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)

    seed = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("correct"), db,
    )
    seed.set("default", "u", "p")

    store = EncryptedFileStore(
        tmp_path / "creds.enc", NullPassphraseProvider(), db,
    )
    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        store.unlock("")
    assert store._derived_key is None  # noqa: SLF001
    assert store._cached_salt is None  # noqa: SLF001

    fresh_path = tmp_path / "new.enc"
    fresh = EncryptedFileStore(fresh_path, NullPassphraseProvider(), db)
    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        fresh.unlock("")
    assert not fresh_path.exists()
    db.close()


def test_unlock_then_get_roundtrip(tmp_path: Path) -> None:
    """After ``unlock()`` a null-provider store can read: the cached key is
    what makes the store usable from any thread without re-prompting.

    This is the behaviour the GUI depends on: unlock once on the GUI thread,
    then worker threads read without a passphrase provider.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)

    seed = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("correct"), db,
    )
    seed.set("default", "alice", "s3cret")

    store = EncryptedFileStore(
        tmp_path / "creds.enc", NullPassphraseProvider(), db,
    )
    from tidemark.core.credentials import CredentialStoreLocked
    with pytest.raises(CredentialStoreLocked):
        store.get("default")

    store.unlock("correct")
    assert store.get("default") == ("alice", "s3cret")

    store.set("other", "bob", "hunter2")
    assert store.get("other") == ("bob", "hunter2")
    db.close()


# ── 4h-3a: EncryptedFileStore.create() and deep empty-passphrase guard ────

def test_create_writes_file_and_unlocks(tmp_path: Path) -> None:
    """``create()`` writes an empty credentials file atomically and leaves
    the store unlocked under the new passphrase.

    Before ``create()`` the path does not exist and the store cannot read.
    After ``create()`` the path exists, is 0600, and ``set``/``get`` work
    without a passphrase provider (the key is cached). A second ``create()``
    on the same path raises ``ValueError``; the operation is not idempotent,
    because overwriting a credentials file with a fresh salt would destroy
    every stored ref.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"

    store = EncryptedFileStore(path, NullPassphraseProvider(), db)
    assert not path.exists()

    store.create("correct")

    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    # The file is an empty payload: zero credentials, no secret written.
    store.set("default", "u", "p")
    assert store.get("default") == ("u", "p")

    # A second store opened with the passphrase can read what the first
    # wrote. That is the actual guarantee: the key material is in the file,
    # not only in the first store's cache.
    second = EncryptedFileStore(
        path, StaticPassphraseProvider("correct"), db,
    )
    assert second.get("default") == ("u", "p")

    # A wrong passphrase cannot read it.
    third = EncryptedFileStore(
        path, StaticPassphraseProvider("wrong"), db,
    )
    with pytest.raises(WrongPassphrase):
        third.get("default")

    # create() is not idempotent.
    with pytest.raises(ValueError, match="already exists"):
        store.create("another")
    db.close()


def test_create_rejects_empty_passphrase(tmp_path: Path) -> None:
    """``create("")`` raises ``ValueError`` before any file is written."""
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"
    store = EncryptedFileStore(path, NullPassphraseProvider(), db)

    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        store.create("")
    assert not path.exists()
    db.close()


def test_static_provider_empty_passphrase_rejected(tmp_path: Path) -> None:
    """An empty passphrase is rejected at key derivation for ANY provider.

    Claude's 4h-2 point 5: the guard cannot live only in ``unlock()``.
    ``StaticPassphraseProvider("")`` through ``set`` or ``get`` must not
    silently derive a key from the empty string and write or read a
    ``credentials.enc`` under it.

    This test uses ``set`` on a fresh path, so it exercises the
    ``_derive_key`` path via ``_write_payload`` -> ``_derive_key``. The
    ValueError comes from the derivation guard, not from ``unlock()``.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"
    store = EncryptedFileStore(path, StaticPassphraseProvider(""), db)

    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        store.set("default", "u", "p")
    assert not path.exists()
    db.close()
