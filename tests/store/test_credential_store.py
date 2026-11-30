"""Credential store — file round-trip, sticky backend, no silent fallback."""

from __future__ import annotations

import threading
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
    """``unlock()`` refuses empty, whether the file exists or not."""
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

    # 4h-4: on a missing file, unlock() now raises FileNotFoundError.
    # The empty-passphrase check fires first, so the empty case is still
    # ValueError even on a missing file.
    fresh = EncryptedFileStore(
        tmp_path / "new.enc", NullPassphraseProvider(), db,
    )
    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        fresh.unlock("")
    assert not (tmp_path / "new.enc").exists()
    db.close()


def test_unlock_then_get_roundtrip(tmp_path: Path) -> None:
    """After ``unlock()`` a null-provider store can read."""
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
    """
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"

    store = EncryptedFileStore(path, NullPassphraseProvider(), db)
    assert not path.exists()

    store.create("correct")

    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    store.set("default", "u", "p")
    assert store.get("default") == ("u", "p")

    second = EncryptedFileStore(
        path, StaticPassphraseProvider("correct"), db,
    )
    assert second.get("default") == ("u", "p")

    third = EncryptedFileStore(
        path, StaticPassphraseProvider("wrong"), db,
    )
    with pytest.raises(WrongPassphrase):
        third.get("default")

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
    """An empty passphrase is rejected at key derivation for ANY provider."""
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"
    store = EncryptedFileStore(path, StaticPassphraseProvider(""), db)

    with pytest.raises(ValueError, match="passphrase must be non-empty"):
        store.set("default", "u", "p")
    assert not path.exists()
    db.close()


# ── 4h-4: create() race and unlock() on missing file ─────────────────────

def test_create_race_only_one_wins(tmp_path: Path) -> None:
    """Two threads calling ``create()`` simultaneously: exactly one wins,
    one raises ``ValueError("already exists")``.

    Without the in-lock re-check, both threads passed the pre-lock
    ``exists()`` check (file does not exist yet) and both proceeded. The
    second's ``os.replace`` overwrote the first's file, with a different
    salt and key. The race is real and this is the only test that catches
    it. Two threads with a barrier are the smallest test that exercises the
    window; three would catch the same bug and be no more informative.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "creds.enc"

    store_a = EncryptedFileStore(path, NullPassphraseProvider(), db)
    store_b = EncryptedFileStore(path, NullPassphraseProvider(), db)

    barrier = threading.Barrier(2, timeout=5.0)
    results: list = []

    def _attempt(store: EncryptedFileStore, passphrase: str) -> None:
        barrier.wait()
        try:
            store.create(passphrase)
            results.append(("ok", passphrase))
        except ValueError as exc:
            results.append(("err", str(exc)))

    threads = [
        threading.Thread(target=_attempt, args=(store_a, "pass-a")),
        threading.Thread(target=_attempt, args=(store_b, "pass-b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 2, f"expected 2 results, got {results}"
    kinds = sorted(r[0] for r in results)
    assert kinds == ["err", "ok"], f"expected one ok and one err, got {results}"
    err_msg = next(r[1] for r in results if r[0] == "err")
    assert "already exists" in err_msg

    # The winning passphrase is the one that can unlock the file. The file
    # is an empty store, so get("default") is CredentialNotFound for both
    # candidates; the proof that a passphrase is the winner is that
    # unlock() succeeds against the on-disk header. unlock() proves the key
    # by decrypting the payload, and the payload is the empty credentials
    # dict. Which thread won is nondeterministic, so try both.
    winners = []
    for p in ("pass-a", "pass-b"):
        candidate = EncryptedFileStore(
            path, StaticPassphraseProvider(p), db,
        )
        try:
            candidate.unlock(p)
        except WrongPassphrase:
            continue
        winners.append(p)

    assert len(winners) == 1, (
        f"expected exactly one winning passphrase, got {winners}"
    )
    db.close()


def test_unlock_on_missing_file_raises(tmp_path: Path) -> None:
    """``unlock()`` on a missing file raises ``FileNotFoundError``.

    The earlier behaviour was to accept any passphrase, derive a key against
    a fresh salt, and cache it. The first ``set`` then wrote a file that
    only that (unverified) passphrase could open. The GUI never reached
    this path because ``ensure_unlocked`` routed to ``create()``, but any
    other caller could create a file with a typo'd passphrase they never
    saw verified.
    """
    db = Database(tmp_path / "t.db")
    migrate(db)
    path = tmp_path / "does-not-exist.enc"
    store = EncryptedFileStore(path, NullPassphraseProvider(), db)

    with pytest.raises(FileNotFoundError, match="does not exist"):
        store.unlock("anything")
    assert not path.exists()
    assert store._derived_key is None  # noqa: SLF001
    assert store._cached_salt is None  # noqa: SLF001
    db.close()
