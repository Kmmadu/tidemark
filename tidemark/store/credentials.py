"""
tidemark.store.credentials
──────────────────────────
Credential storage.

Two backends:

- ``KeyringStore`` — uses ``keyring`` (Secret Service on Linux, Keychain on
  macOS, Credential Manager on Windows).
- ``EncryptedFileStore`` — Fernet-encrypted JSON at
  ``<config_dir>/credentials.enc`` (mode 0600), key derived via scrypt.

Both backends maintain a hint table ``credential_refs(ref, backend,
created_at)`` in the same SQLite database as the rest of Tidemark. The table
tracks **which refs exist** and **which backend holds them** — never the
secrets. ``list_refs()`` reads this table. ``check`` is the authority: it
calls ``get`` per device to confirm the secret actually resolves.

Backend selection is **sticky**: the backend chosen on first successful open
is recorded in ``settings["credential_store.backend"]`` and reused. An
explicit ``TIDEMARK_CREDENTIAL_STORE=file|keyring`` env var overrides the
setting for the current process only.

**Do not silently fall back** from keyring to file: the file store would be
empty (credentials are in the keyring), and the daemon would later fail with
a confusing "no credentials" error. ``CredentialStoreUnavailable`` is raised
with exact remedies.

Index drift rules:

- ``set(ref)``: write the secret first, then upsert the index row. If a crash
  happens between the two, the secret exists but is not listed. Recoverable
  via ``reconcile()``.
- ``delete(ref)``: remove the secret first, then the index row **only if the
  row's backend matches this store's backend**.
- A crash between "secret removed" and "index removed" leaves an index row
  without a secret. ``check`` reports it; ``reconcile`` removes it.

M3.1-4 A2:
- ``list_refs()`` added on both backends and the protocol.
- ``credential_refs`` index maintained by ``set``/``delete``.
- ``reconcile()`` backfills the index from ``{"default"} ∪
  {device.credential_ref}``.
- ``EncryptedFileStore`` caches the derived key under a lock with a
  double-check; ``rekey()`` and ``change-passphrase`` invalidate the cache.
  The salt is stable across writes so ``set()`` on an existing file reuses
  the cached key rather than deriving afresh.
- ``CredentialStoreLocked`` raised when a locked store is read.

M3.1-4h:
- ``EncryptedFileStore.unlock(passphrase)`` derives the key from the
  supplied passphrase, decrypts the payload once to prove correctness, and
  caches the derived key. After a successful ``unlock()``, ``get``/``set``/
  ``delete`` work from any thread without prompting.
- ``CredentialStoreLocked`` is imported from ``tidemark.core.credentials``
  and re-exported. It moved to core so ``core.engine`` can raise it from
  ``run_many`` without importing store.

M3.1-4h-3a:
- ``EncryptedFileStore.create(passphrase)`` writes a new empty credential
  file atomically (tmp+rename+fsync) and leaves the store unlocked under
  the new passphrase. Rejects empty and rejects an existing file. This is
  the create flow's actual write; before this, ``_create_passphrase`` in
  the dialog called ``unlock()`` on a throwaway instance and produced no
  file.
- ``_derive_key`` rejects an empty passphrase from any provider. The
  guard that lived only in ``unlock()`` was not enough: a
  ``StaticPassphraseProvider("")`` reached ``set``/``get`` and derived a
  key from the empty string. Now the guard is at derivation, which every
  code path passes through.

M3.1-4h-4:
- ``create()`` re-checks ``path.exists()`` **inside** the flock, before
  ``os.replace``. Two processes creating at once both passed the pre-lock
  check; without the re-check the second would overwrite the first's file
  with its own salt and key.
- ``unlock()`` on a missing file raises ``FileNotFoundError``. It used to
  accept any passphrase against a fresh salt, which let a caller with a
  typo'd passphrase create a file they never verified. The GUI routes to
  ``create()`` for the first-time case; every other caller must do the
  same.
- ``EncryptedFileStore.path`` property exposes the on-disk path so
  ``MainWindow.ensure_unlocked`` does not have to guess it.
- Comments restored: ``KeyringStore.set`` "Secret first, then index.",
  ``KeyringStore.delete`` "Index only if it points at *this* backend.",
  the ``TIDEMARK_CREDENTIAL_STORE`` override sentence in
  ``CredentialStoreFactory``, and the ``reconcile`` docstring explanation.
"""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import struct
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import keyring
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from tidemark.core.credentials import (
    CredentialError,
    CredentialNotFound,
    Credentials,
    CredentialStoreLocked,
)
from tidemark.store.db import Database

__all__ = [
    "CredentialError",
    "CredentialNotFound",
    "CredentialStore",
    "CredentialStoreError",
    "CredentialStoreFactory",
    "CredentialStoreLocked",
    "CredentialStoreUnavailable",
    "Credentials",
    "EncryptedFileStore",
    "FilePassphraseProvider",
    "InteractivePassphraseProvider",
    "KeyringStore",
    "NullPassphraseProvider",
    "PassphraseProvider",
    "StaticPassphraseProvider",
    "StoreCredentialProvider",
    "WrongPassphrase",
    "passphrase_provider_from_env",
    "probe_keyring",
    "reconcile",
]

logger = logging.getLogger(__name__)


# ── Public exceptions (subclasses of CredentialError) ──────────────────────

class CredentialStoreError(CredentialError):
    """Base class for store-side credential errors.

    Inherits from ``CredentialError`` (core) so a single
    ``except CredentialError`` in the GUI catches ``CredentialStoreLocked``,
    ``CredentialStoreError``, ``WrongPassphrase``, ``CredentialStoreUnavailable``
    and ``CredentialNotFound`` in one place.
    """


class CredentialStoreUnavailable(CredentialStoreError):
    """Raised when the configured store cannot be used."""


class WrongPassphrase(CredentialStoreError):
    """Raised when the file store cannot decrypt with the supplied passphrase."""


_REF_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_ref(ref: str) -> None:
    if not ref or not _REF_RE.match(ref):
        raise CredentialStoreError(
            f"invalid credential ref {ref!r}; must match ^[A-Za-z0-9._-]+$"
        )


# ── Protocol and payloads ──────────────────────────────────────────────────

class CredentialStore(Protocol):
    """Storage interface. Returns ``(username, password)`` tuples.

    This is NOT a ``CredentialProvider``. ``CredentialProvider.get`` returns
    ``Credentials | None``; this Protocol's ``get`` returns a tuple. To use
    a store where a provider is expected, wrap it in
    :class:`StoreCredentialProvider`.
    """

    kind: str

    def get(self, ref: str) -> tuple[str, str]:
        """Return ``(username, password)`` for ``ref``."""

    def set(self, ref: str, username: str, password: str) -> None: ...

    def delete(self, ref: str) -> None: ...

    def list_refs(self) -> list[str]:
        """Return ref names known to this store (from the SQLite index)."""


# ── Passphrase providers ───────────────────────────────────────────────────

class PassphraseProvider(Protocol):
    def __call__(self) -> str: ...


class InteractivePassphraseProvider:
    """Prompt on the terminal. Use only from the CLI, never from a GUI."""

    def __init__(self, prompt: str = "Tidemark credential passphrase: ") -> None:
        self._prompt = prompt

    def __call__(self) -> str:
        import getpass
        return getpass.getpass(self._prompt)


class FilePassphraseProvider:
    """Read the passphrase from a mode-0600 file."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def __call__(self) -> str:
        stat = self._path.stat()
        if stat.st_mode & 0o077:
            raise CredentialStoreError(
                f"passphrase file {self._path} has permissions "
                f"{oct(stat.st_mode & 0o777)}; must be 0600"
            )
        return self._path.read_text(encoding="utf-8").rstrip("\n")


class StaticPassphraseProvider:
    """Fixed passphrase. For tests."""

    def __init__(self, value: str) -> None:
        self._value = value

    def __call__(self) -> str:
        return self._value


class NullPassphraseProvider:
    """A passphrase provider that always raises ``CredentialStoreLocked``.

    Used when a worker needs to read the store but cannot prompt. The worker
    catches the exception and asks the GUI to unlock on the main thread.
    """

    def __call__(self) -> str:
        raise CredentialStoreLocked("the credential store is locked")


# ── Index helpers ──────────────────────────────────────────────────────────

_INDEX_TABLE = "credential_refs"


def _index_upsert(db: Database, ref: str, backend: str) -> None:
    now = datetime.now(UTC).isoformat()
    db.conn.execute(
        f"""
        INSERT INTO {_INDEX_TABLE} (ref, backend, created_at) VALUES (?, ?, ?)
        ON CONFLICT(ref) DO UPDATE SET backend = excluded.backend
        """,
        (ref, backend, now),
    )


def _index_remove_if_backend(db: Database, ref: str, backend: str) -> None:
    db.conn.execute(
        f"DELETE FROM {_INDEX_TABLE} WHERE ref = ? AND backend = ?",
        (ref, backend),
    )


def _index_list(db: Database) -> list[str]:
    rows = db.conn.execute(
        f"SELECT ref FROM {_INDEX_TABLE} ORDER BY ref"
    )
    return [r["ref"] for r in rows]


# ── Keyring backend ────────────────────────────────────────────────────────

_KEYRING_SERVICE = "tidemark"


class KeyringStore:
    kind = "keyring"

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, ref: str) -> tuple[str, str]:
        blob = keyring.get_password(_KEYRING_SERVICE, ref)
        if not blob:
            raise CredentialNotFound(f"credential ref {ref!r} not found in keyring")
        data = json.loads(blob)
        return data["username"], data["password"]

    def set(self, ref: str, username: str, password: str) -> None:
        _validate_ref(ref)
        # Secret first, then index.
        keyring.set_password(
            _KEYRING_SERVICE, ref,
            json.dumps({"username": username, "password": password}),
        )
        _index_upsert(self._db, ref, self.kind)

    def delete(self, ref: str) -> None:
        try:
            keyring.delete_password(_KEYRING_SERVICE, ref)
        except keyring.errors.PasswordDeleteError:
            pass
        # Index only if it points at *this* backend.
        _index_remove_if_backend(self._db, ref, self.kind)

    def list_refs(self) -> list[str]:
        return _index_list(self._db)


def probe_keyring(timeout: float = 5.0) -> tuple[bool, str]:
    """Return ``(usable, reason)``. Runs the probe in a worker thread with a
    timeout so a hanging keyring cannot hang CLI startup."""
    result: dict[str, object] = {}

    def _run() -> None:
        try:
            backend = keyring.get_keyring()
            name = f"{type(backend).__module__}.{type(backend).__name__}"
            if "fail" in name.lower() or "null" in name.lower():
                result["ok"] = False
                result["reason"] = f"keyring backend is {name}"
                return
            probe_ref = f"probe-{uuid.uuid4()}"
            payload = "1"
            try:
                keyring.set_password(_KEYRING_SERVICE, probe_ref, payload)
                got = keyring.get_password(_KEYRING_SERVICE, probe_ref)
                if got != payload:
                    result["ok"] = False
                    result["reason"] = "keyring round-trip returned wrong value"
                    return
                result["ok"] = True
                result["reason"] = f"keyring backend is {name}"
            finally:
                try:
                    keyring.delete_password(_KEYRING_SERVICE, probe_ref)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["reason"] = f"keyring error: {exc}"

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, f"keyring probe timed out after {timeout}s"
    return bool(result.get("ok", False)), str(result.get("reason", "unknown"))


# ── File backend ───────────────────────────────────────────────────────────

_MAGIC = b"TIDEMARK2"
_VERSION = 2
_KDF = b"scrypt"
_N_LOG2 = 17
_R = 8
_P = 1
_SALT_LEN = 16


class EncryptedFileStore:
    kind = "file"

    def __init__(
        self,
        path: Path,
        passphrase_provider: PassphraseProvider,
        db: Database,
    ) -> None:
        self._path = Path(path)
        self._passphrase_provider = passphrase_provider
        self._db = db
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._derived_key: bytes | None = None
        self._cached_salt: bytes | None = None
        self._key_lock = threading.Lock()

    @property
    def path(self) -> Path:
        """The on-disk path of this store's credential file.

        Used by ``MainWindow.ensure_unlocked`` to check existence without
        guessing ``paths.config_dir / FILE_NAME``. A store whose path
        differs from the convention would otherwise be treated as
        non-existent and ``create()`` would raise "already exists".
        """
        return self._path

    def _derive_key(self, salt: bytes) -> bytes:
        """Derive the Fernet key, caching by salt.

        The passphrase returned by ``self._passphrase_provider()`` must be
        non-empty. Empty passphrases are rejected here, not only in
        ``unlock()``, because every read and write path goes through this
        method: a ``StaticPassphraseProvider("")`` used to reach ``set``
        and ``get`` and derive a key from the empty string. The frozen rule
        "no empty passphrase" has to hold for every provider, or it holds
        for none.
        """
        with self._key_lock:
            if self._cached_salt == salt and self._derived_key is not None:
                return self._derived_key
            passphrase = self._passphrase_provider()
            if not passphrase:
                raise ValueError("passphrase must be non-empty")
            kdf = Scrypt(salt=salt, length=32, n=2 ** _N_LOG2, r=_R, p=_P)
            raw = kdf.derive(passphrase.encode("utf-8"))
            self._derived_key = base64.urlsafe_b64encode(raw)
            self._cached_salt = salt
            return self._derived_key

    def _invalidate_cache(self) -> None:
        with self._key_lock:
            self._derived_key = None
            self._cached_salt = None

    def create(self, passphrase: str) -> None:
        """Write a new, empty ``credentials.enc`` and unlock under it.

        Rejects an empty passphrase and rejects an existing file. Not
        idempotent: overwriting a credentials file with a fresh salt would
        destroy every stored ref, so a second ``create()`` is a bug, not a
        reset.

        The write is atomic (tmp+rename+fsync) and holds the same file lock
        as ``set``/``delete``. On success the derived key and salt are
        cached, so the caller can immediately call ``set()`` without a
        second prompt. If the write fails midway the temporary file is
        removed and the path is unchanged.

        The existence check is performed twice: once before the lock (a
        fast fail), and again **inside** the lock. Two processes creating
        at once both pass the pre-lock check; without the in-lock check
        the second would overwrite the first's file with its own salt and
        key, which is the race the second check exists to close.
        """
        if not passphrase:
            raise ValueError("passphrase must be non-empty")
        if self._path.exists():
            raise ValueError(
                f"{self._path} already exists; refusing to overwrite a "
                f"credential file. Delete it explicitly if that is the "
                f"intent."
            )

        salt = os.urandom(_SALT_LEN)
        kdf = Scrypt(salt=salt, length=32, n=2 ** _N_LOG2, r=_R, p=_P)
        raw = kdf.derive(passphrase.encode("utf-8"))
        key = base64.urlsafe_b64encode(raw)

        payload = {"version": _VERSION, "credentials": {}}
        token = Fernet(key).encrypt(json.dumps(payload).encode("utf-8"))
        header = (
            _MAGIC
            + bytes([_VERSION])
            + _KDF.ljust(6, b"\x00")
            + bytes([_N_LOG2, _R, _P])
            + salt
            + struct.pack(">I", len(token))
        )

        lock = self._path.with_suffix(self._path.suffix + ".lock")
        lock.touch(exist_ok=True)
        with lock.open("rb") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                # Re-check inside the lock: two processes creating at once
                # both passed the pre-lock check, and without this the
                # second would overwrite the first's file with its own
                # tmp. os.replace below overwrites unconditionally, so the
                # existence check must be authoritative, and this is the
                # only place it can be.
                if self._path.exists():
                    raise ValueError(
                        f"{self._path} already exists; refusing to overwrite "
                        f"a credential file. Delete it explicitly if that is "
                        f"the intent."
                    )
                tmp = self._path.with_name(
                    f".{self._path.name}.{uuid.uuid4().hex}.tmp"
                )
                try:
                    fd = os.open(
                        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                    )
                    try:
                        os.write(fd, header + token)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    os.replace(tmp, self._path)
                    dfd = os.open(self._path.parent, os.O_RDONLY)
                    try:
                        os.fsync(dfd)
                    finally:
                        os.close(dfd)
                finally:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

        with self._key_lock:
            self._derived_key = key
            self._cached_salt = salt

    def unlock(self, passphrase: str) -> None:
        """Derive the key from ``passphrase``, prove it decrypts, cache it.

        Called from the GUI thread when the user supplies a passphrase in a
        masked dialog. Raises ``WrongPassphrase`` if the passphrase does not
        decrypt the existing payload. On success the key is installed in
        ``_derived_key`` / ``_cached_salt`` so ``get``, ``set`` and ``delete``
        work from any thread without further prompting.

        Raises ``ValueError`` for an empty passphrase. This is not the
        dialog's job: a caller that bypasses the dialog (tests, future code)
        must not be able to create or unlock a store with an empty
        passphrase. ``credentials.enc`` encrypted under an empty passphrase
        is unrecoverable if the machine is compromised, and there is no
        legitimate reason to allow it.

        If the file does not exist, this raises ``FileNotFoundError``.
        ``create()`` is the only way to make a new credential file; using
        ``unlock()`` on a missing file would let any passphrase through,
        because there is no ciphertext to verify against. The GUI's
        ``ensure_unlocked`` calls ``create_passphrase`` in that case; every
        other caller must do the same.
        """
        if not passphrase:
            raise ValueError("passphrase must be non-empty")
        if not self._path.exists():
            raise FileNotFoundError(
                f"{self._path} does not exist; call create() to create it"
            )

        _, salt, token = self._read_header()
        kdf = Scrypt(salt=salt, length=32, n=2 ** _N_LOG2, r=_R, p=_P)
        raw = kdf.derive(passphrase.encode("utf-8"))
        candidate_key = base64.urlsafe_b64encode(raw)
        try:
            Fernet(candidate_key).decrypt(token)
        except InvalidToken as exc:
            with self._key_lock:
                self._derived_key = None
                self._cached_salt = None
            raise WrongPassphrase(
                "cannot decrypt credential file with supplied passphrase"
            ) from exc
        with self._key_lock:
            self._derived_key = candidate_key
            self._cached_salt = salt

    def _read_header(self) -> tuple[bytes, bytes, bytes]:
        if not self._path.exists():
            return b"", b"", b""
        with self._path.open("rb") as fh:
            magic = fh.read(len(_MAGIC))
            if magic != _MAGIC:
                raise CredentialStoreError(
                    f"{self._path} has unknown magic {magic!r}; "
                    f"refusing to read (may be a different version)"
                )
            version = fh.read(1)[0]
            if version != _VERSION:
                raise CredentialStoreError(
                    f"{self._path} has unknown version {version}; expected {_VERSION}"
                )
            kdf = fh.read(6).rstrip(b"\x00")
            if kdf != _KDF:
                raise CredentialStoreError(f"unsupported KDF {kdf!r}")
            n_log2 = fh.read(1)[0]
            r = fh.read(1)[0]
            p = fh.read(1)[0]
            if (n_log2, r, p) != (_N_LOG2, _R, _P):
                raise CredentialStoreError(
                    f"unsupported KDF params n_log2={n_log2} r={r} p={p}"
                )
            salt = fh.read(_SALT_LEN)
            token_len = struct.unpack(">I", fh.read(4))[0]
            token = fh.read(token_len)
        return magic, salt, token

    def _read_payload(self) -> dict:
        if not self._path.exists():
            return {"version": _VERSION, "credentials": {}}
        _, salt, token = self._read_header()
        key = self._derive_key(salt)
        try:
            plaintext = Fernet(key).decrypt(token)
        except InvalidToken as exc:
            self._invalidate_cache()
            raise WrongPassphrase(
                "cannot decrypt credential file with supplied passphrase"
            ) from exc
        return json.loads(plaintext.decode("utf-8"))

    def _write_payload(self, payload: dict) -> None:
        if self._path.exists():
            _, salt, _ = self._read_header()
        else:
            salt = os.urandom(_SALT_LEN)
        key = self._derive_key(salt)
        token = Fernet(key).encrypt(json.dumps(payload).encode("utf-8"))
        header = (
            _MAGIC
            + bytes([_VERSION])
            + _KDF.ljust(6, b"\x00")
            + bytes([_N_LOG2, _R, _P])
            + salt
            + struct.pack(">I", len(token))
        )
        tmp = self._path.with_name(f".{self._path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, header + token)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self._path)
            dfd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _locked_write(self, payload: dict) -> None:
        lock = self._path.with_suffix(self._path.suffix + ".lock")
        lock.touch(exist_ok=True)
        with lock.open("rb") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                self._write_payload(payload)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def get(self, ref: str) -> tuple[str, str]:
        payload = self._read_payload()
        try:
            entry = payload["credentials"][ref]
        except KeyError as exc:
            raise CredentialNotFound(
                f"credential ref {ref!r} not found in {self._path}"
            ) from exc
        return entry["username"], entry["password"]

    def set(self, ref: str, username: str, password: str) -> None:
        _validate_ref(ref)
        payload = self._read_payload()
        payload["credentials"][ref] = {"username": username, "password": password}
        self._locked_write(payload)
        _index_upsert(self._db, ref, self.kind)

    def delete(self, ref: str) -> None:
        _validate_ref(ref)
        payload = self._read_payload()
        payload["credentials"].pop(ref, None)
        self._locked_write(payload)
        _index_remove_if_backend(self._db, ref, self.kind)

    def list_refs(self) -> list[str]:
        return _index_list(self._db)

    def rekey(self, old: PassphraseProvider, new: PassphraseProvider) -> None:
        """Re-encrypt the file with a new passphrase. Invalidates the cache."""
        old_provider, self._passphrase_provider = self._passphrase_provider, old
        try:
            self._invalidate_cache()
            payload = self._read_payload()
        finally:
            self._passphrase_provider = old_provider
        self._passphrase_provider = new
        self._invalidate_cache()
        self._locked_write(payload)

    def invalidate_cache(self) -> None:
        """Public entry point so callers can drop the cached key."""
        self._invalidate_cache()


# ── Adapter: CredentialStore -> CredentialProvider ─────────────────────────

class StoreCredentialProvider:
    """Adapt a ``CredentialStore`` to the ``CredentialProvider`` Protocol.

    Only ``CredentialNotFound`` becomes ``None``. ``WrongPassphrase``,
    ``CredentialStoreLocked`` and every other ``CredentialError`` propagate
    unchanged, so the GUI can prompt instead of treating an unlock failure
    as a missing ref.
    """

    def __init__(self, store: CredentialStore) -> None:
        self._store = store

    @property
    def kind(self) -> str:
        return self._store.kind

    def get(self, ref: str) -> Credentials | None:
        try:
            username, password = self._store.get(ref)
        except CredentialNotFound:
            return None
        return Credentials(username=username, password=password)

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return f"StoreCredentialProvider(store_kind={self._store.kind!r})"


# ── Factory ────────────────────────────────────────────────────────────────

_BACKEND_KEY = "credential_store.backend"
FILE_NAME = "credentials.enc"


class CredentialStoreFactory:
    """Open the configured credential store.

    Selection is **sticky**: the backend chosen on first successful open is
    recorded in ``settings`` and reused. An explicit
    ``TIDEMARK_CREDENTIAL_STORE=file|keyring`` env var overrides the
    setting for the current process only.
    """

    def __init__(self, config_dir: Path, db: Database) -> None:
        self._config_dir = config_dir
        self._db = db

    def _settings(self) -> dict[str, str]:
        rows = self._db.conn.execute("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in rows}

    def get_configured_backend(self) -> str:
        settings = self._settings()
        return settings.get(_BACKEND_KEY) or "unset"

    def set_backend(self, backend: str) -> None:
        if backend not in ("keyring", "file"):
            raise ValueError("backend must be 'keyring' or 'file'")
        self._db.conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_BACKEND_KEY, backend),
        )

    def open(
        self,
        *,
        passphrase_provider: PassphraseProvider | None = None,
    ) -> CredentialStore:
        env_override = os.getenv("TIDEMARK_CREDENTIAL_STORE", "").strip().lower()
        configured = self.get_configured_backend()

        if env_override in ("file", "keyring"):
            target = env_override
        elif configured == "unset":
            target = "keyring"
        else:
            target = configured

        if target == "keyring":
            usable, reason = probe_keyring()
            if not usable:
                raise CredentialStoreUnavailable(
                    f"configured backend is 'keyring' but no usable keyring "
                    f"is available in this process ({reason}).\n\n"
                    "Two ways forward:\n\n"
                    "  1. Run this command from an interactive desktop "
                    "session, which has access to the keyring.\n\n"
                    "  2. If you want the daemon or cron to use file-based "
                    "credentials instead, migrate them now:\n"
                    "       tidemark credentials set-backend file\n"
                    "       tidemark credentials migrate-keyring-to-file\n\n"
                    "The configured backend has NOT been changed."
                )
            store = KeyringStore(self._db)
            if configured == "unset":
                self.set_backend("keyring")
            return store

        if passphrase_provider is None:
            raise CredentialStoreUnavailable(
                "credential store is 'file' but no passphrase provider was "
                "supplied. Set TIDEMARK_PASSPHRASE_FILE or "
                "TIDEMARK_PASSPHRASE, or run interactively."
            )
        store = EncryptedFileStore(
            self._config_dir / FILE_NAME, passphrase_provider, self._db,
        )
        if configured == "unset":
            self.set_backend("file")
        return store


def passphrase_provider_from_env() -> PassphraseProvider | None:
    """Return a passphrase provider based on env vars, if any are set."""
    path = os.getenv("TIDEMARK_PASSPHRASE_FILE")
    if path:
        return FilePassphraseProvider(Path(path))
    if os.getenv("TIDEMARK_PASSPHRASE"):
        logger.warning(
            "TIDEMARK_PASSPHRASE is visible via 'ps e'; prefer "
            "TIDEMARK_PASSPHRASE_FILE for anything beyond a one-off test"
        )
        return StaticPassphraseProvider(os.environ["TIDEMARK_PASSPHRASE"])
    return None


# ── Reconcile ──────────────────────────────────────────────────────────────

def reconcile(store: CredentialStore, db: Database) -> list[str]:
    """Probe the refs the DB says exist and index those that resolve.

    Called when a store is opened or unlocked, to backfill the index for
    credentials saved before the index existed.

    Candidates: ``{"default"}`` plus every device's ``credential_ref``.
    For each, call ``store.get`` — success ⇒ upsert index; ``CredentialNotFound``
    ⇒ leave as-is (nothing to remove unless a stale index row exists, which
    ``reconcile`` does not touch — ``check`` reports it; ``set``/``delete`` fix it).

    Returns the list of refs actually indexed by this call.
    """
    rows = db.conn.execute(
        "SELECT DISTINCT credential_ref FROM devices WHERE credential_ref IS NOT NULL"
    )
    candidates: set[str] = {"default"}
    for r in rows:
        ref = r["credential_ref"]
        if ref:
            candidates.add(ref)

    indexed: list[str] = []
    for ref in sorted(candidates):
        try:
            store.get(ref)
        except CredentialNotFound:
            continue
        _index_upsert(db, ref, store.kind)
        indexed.append(ref)
    return indexed
