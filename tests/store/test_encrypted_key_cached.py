"""Key cache: derive once per unlock; concurrent cold gets derive once."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from tidemark.store.credentials import (
    EncryptedFileStore,
    StaticPassphraseProvider,
    WrongPassphrase,
)
from tidemark.store.db import Database, migrate


def _store(tmp_path: Path, passphrase: str = "p") -> tuple[Database, EncryptedFileStore]:
    db = Database(tmp_path / "t.db")
    migrate(db)
    store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider(passphrase), db,
    )
    return db, store


class _CountingScrypt:
    """Stand-in for Scrypt that counts derive() calls."""

    calls: list[int] = []

    def __init__(self, **kwargs):
        self._kdf = Scrypt(**kwargs)

    def derive(self, key_material):
        _CountingScrypt.calls.append(1)
        return self._kdf.derive(key_material)


def test_warm_cache_derives_once(tmp_path: Path) -> None:
    db, store = _store(tmp_path)
    store.set("default", "alice", "s3cret")

    _CountingScrypt.calls.clear()
    with patch("tidemark.store.credentials.Scrypt", _CountingScrypt):
        store._invalidate_cache()
        store.get("default")
        store.get("default")
        store.get("default")
    assert len(_CountingScrypt.calls) == 1
    db.close()


def test_set_on_existing_file_does_not_rederive(tmp_path: Path) -> None:
    """A write to an existing file reuses the cached key (stable salt)."""
    db, store = _store(tmp_path)
    store.set("default", "alice", "s3cret")

    _CountingScrypt.calls.clear()
    with patch("tidemark.store.credentials.Scrypt", _CountingScrypt):
        store._invalidate_cache()
        store.get("default")  # 1 derive — cold cache
        store.set("r1", "bob", "other")  # uses cached key
        store.set("r1", "bob", "other2")  # still uses cached key
    assert len(_CountingScrypt.calls) == 1
    db.close()


def test_concurrent_cold_cache_derives_once(tmp_path: Path) -> None:
    """Five workers hitting a cold cache call Scrypt.derive exactly once."""
    db, store = _store(tmp_path)
    store.set("default", "alice", "s3cret")

    _CountingScrypt.calls.clear()
    with patch("tidemark.store.credentials.Scrypt", _CountingScrypt):
        store._invalidate_cache()

        errors: list[Exception] = []
        barrier = threading.Barrier(5)

        def _worker() -> None:
            try:
                barrier.wait()
                store.get("default")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert not errors, errors
    assert len(_CountingScrypt.calls) == 1, _CountingScrypt.calls
    db.close()


def test_wrong_passphrase_invalidates_cache(tmp_path: Path) -> None:
    db, store = _store(tmp_path, passphrase="correct")
    store.set("default", "alice", "s3cret")

    wrong = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("wrong"), db,
    )
    with pytest.raises(WrongPassphrase):
        wrong.get("default")
    # Cache is empty after the failure.
    assert wrong._derived_key is None
    db.close()


def test_rekey_changes_passphrase_and_store_remains_usable(tmp_path: Path) -> None:
    """After rekey, the new passphrase works and the old one does not."""
    db, store = _store(tmp_path, passphrase="old")
    store.set("default", "alice", "s3cret")
    store.get("default")  # populate cache

    store.rekey(
        StaticPassphraseProvider("old"),
        StaticPassphraseProvider("new"),
    )

    # New passphrase works on a fresh instance.
    reopened = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("new"), db,
    )
    assert reopened.get("default") == ("alice", "s3cret")

    # Old passphrase does not.
    stale = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("old"), db,
    )
    with pytest.raises(WrongPassphrase):
        stale.get("default")
    db.close()
