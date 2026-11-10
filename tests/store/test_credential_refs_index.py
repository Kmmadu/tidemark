"""credential_refs index: set/delete rules, backend matching, list_refs."""

from __future__ import annotations

from pathlib import Path

import pytest

from tidemark.store.credentials import (
    EncryptedFileStore,
    KeyringStore,
    StaticPassphraseProvider,
)
from tidemark.store.db import Database, migrate


def _stores(tmp_path: Path) -> tuple[Database, EncryptedFileStore, KeyringStore, KeyringStore]:
    db = Database(tmp_path / "t.db")
    migrate(db)
    file_store = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("p"), db,
    )
    keyring_store = KeyringStore(db)
    # A second KeyringStore on the same db, to exercise the "delete only if
    # backend matches" rule with a fresh instance.
    keyring_store2 = KeyringStore(db)
    return db, file_store, keyring_store, keyring_store2


def _keyring_available() -> bool:
    from tidemark.store.credentials import probe_keyring
    ok, _ = probe_keyring()
    return ok


pytestmark = pytest.mark.skipif(
    not _keyring_available(), reason="no usable keyring in this environment",
)


def test_set_adds_to_index(tmp_path: Path) -> None:
    db, file_store, _, _ = _stores(tmp_path)
    file_store.set("r1", "alice", "s3cret")
    assert "r1" in file_store.list_refs()
    db.close()


def test_delete_removes_row_same_backend(tmp_path: Path) -> None:
    db, file_store, _, _ = _stores(tmp_path)
    file_store.set("r1", "alice", "s3cret")
    file_store.delete("r1")
    assert "r1" not in file_store.list_refs()
    db.close()


def test_delete_does_not_remove_row_different_backend(tmp_path: Path) -> None:
    """migrate-keyring-to-file does set(file) then delete(keyring); the
    set must not be erased by the delete."""
    db, file_store, keyring_store, _ = _stores(tmp_path)
    keyring_store.set("r1", "alice", "s3cret")
    # Simulate migration: set on file, then delete on keyring.
    file_store.set("r1", "alice", "s3cret")
    keyring_store.delete("r1")
    # The file backend's row survives.
    assert "r1" in file_store.list_refs()
    db.close()


def test_list_refs_reads_index_only(tmp_path: Path) -> None:
    """A locked file store must still list its refs from the index."""
    from tidemark.store.credentials import NullPassphraseProvider
    db = Database(tmp_path / "t.db")
    migrate(db)
    # Populate the index via a working store.
    seed = EncryptedFileStore(
        tmp_path / "creds.enc", StaticPassphraseProvider("p"), db,
    )
    seed.set("r1", "alice", "s3cret")
    # A locked store, using NullPassphraseProvider, still lists refs.
    locked = EncryptedFileStore(
        tmp_path / "creds.enc", NullPassphraseProvider(), db,
    )
    assert "r1" in locked.list_refs()
    db.close()


def test_invalid_ref_name_rejected(tmp_path: Path) -> None:
    db, file_store, _, _ = _stores(tmp_path)
    with pytest.raises(Exception, match="invalid credential ref"):
        file_store.set("bad/name", "u", "p")
    db.close()
