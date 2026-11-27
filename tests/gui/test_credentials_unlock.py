"""``MainWindow.ensure_unlocked`` — passphrase prompt, wrong-passphrase loop,
cancel, create flow, and CredentialError messages.

Uses the real ``EncryptedFileStore`` in a tmp dir; monkeypatches
``QInputDialog.getText`` and ``QMessageBox``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QInputDialog, QMessageBox

from tidemark.core.credentials import (
    CredentialError,
    CredentialStoreLocked,
)
from tidemark.gui.main_window import MainWindow
from tidemark.store.credentials import (
    EncryptedFileStore,
    NullPassphraseProvider,
    StaticPassphraseProvider,
)
from tidemark.store.db import Database, migrate
from tidemark.store.paths import Paths
from tidemark.store.repositories import SettingsRepo


def _setup(tmp_path: Path) -> tuple[Database, Paths]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    SettingsRepo(db).set("store_raw", "true")
    return db, paths


def _write_store(paths: Paths, db: Database, passphrase: str) -> EncryptedFileStore:
    seed = EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        StaticPassphraseProvider(passphrase),
        db,
    )
    seed.set("default", "u", "p")
    return EncryptedFileStore(
        paths.config_dir / "credentials.enc",
        NullPassphraseProvider(),
        db,
    )


class _EmptyRunner:
    def run_one(self, *a, **kw):  # noqa: ANN001, ANN201
        raise AssertionError("no run expected")

    def run_all(self, *a, **kw):  # noqa: ANN001, ANN201
        raise AssertionError("no run expected")


def test_ensure_unlocked_correct_passphrase(tmp_path: Path, qtbot) -> None:
    db, paths = _setup(tmp_path)
    store = _write_store(paths, db, "correctpass")
    win = MainWindow(db, paths, _EmptyRunner(), store=store, provider=None)

    with pytest.raises(CredentialStoreLocked):
        store.get("default")

    with patch.object(QInputDialog, "getText", return_value=("correctpass", True)):
        result = win.ensure_unlocked(win)
    assert result is True
    assert store.get("default") == ("u", "p")
    win.close()


def test_ensure_unlocked_wrong_then_correct(tmp_path: Path, qtbot) -> None:
    db, paths = _setup(tmp_path)
    store = _write_store(paths, db, "correctpass")
    win = MainWindow(db, paths, _EmptyRunner(), store=store, provider=None)

    calls = [("wrong1", True), ("correctpass", True)]
    with patch.object(QInputDialog, "getText", side_effect=calls), \
         patch.object(QMessageBox, "warning"):
        result = win.ensure_unlocked(win)
    assert result is True
    assert store.get("default") == ("u", "p")
    win.close()


def test_ensure_unlocked_three_wrong_returns_false(tmp_path: Path, qtbot) -> None:
    db, paths = _setup(tmp_path)
    store = _write_store(paths, db, "correctpass")
    win = MainWindow(db, paths, _EmptyRunner(), store=store, provider=None)

    calls = [("wrong1", True), ("wrong2", True), ("wrong3", True)]
    with patch.object(QInputDialog, "getText", side_effect=calls), \
         patch.object(QMessageBox, "warning"), \
         patch.object(QMessageBox, "critical"):
        result = win.ensure_unlocked(win)
    assert result is False
    with pytest.raises(CredentialStoreLocked):
        store.get("default")
    win.close()


def test_ensure_unlocked_cancel_returns_false(tmp_path: Path, qtbot) -> None:
    db, paths = _setup(tmp_path)
    store = _write_store(paths, db, "correctpass")
    win = MainWindow(db, paths, _EmptyRunner(), store=store, provider=None)

    with patch.object(QInputDialog, "getText", return_value=("", False)):
        result = win.ensure_unlocked(win)
    assert result is False
    win.close()


def test_ensure_unlocked_no_store_returns_true(tmp_path: Path, qtbot) -> None:
    db, paths = _setup(tmp_path)
    win = MainWindow(db, paths, _EmptyRunner(), store=None, provider=None)
    assert win.ensure_unlocked(win) is True
    win.close()


# ── 4h-3b: create flow when the file does not exist ──────────────────────

def test_ensure_unlocked_creates_when_file_missing(
    tmp_path: Path, qtbot,
) -> None:
    """With no credentials.enc, ensure_unlocked runs the create flow:
    two masked prompts, empty rejected, mismatch re-prompts, success
    writes the file and returns True.
    """
    db, paths = _setup(tmp_path)
    path = paths.config_dir / "credentials.enc"
    assert not path.exists()

    store = EncryptedFileStore(path, NullPassphraseProvider(), db)
    win = MainWindow(db, paths, _EmptyRunner(), store=store, provider=None)

    # First attempt empty -> continue; second attempt mismatch -> warn and
    # re-prompt; third attempt correct -> creates the file.
    prompts = [
        ("", True),                # empty, continue
        ("newpass", True),         # first half of a mismatch
        ("different", True),       # mismatch: warning, loop again
        ("newpass", True),         # second attempt: correct
        ("newpass", True),         # confirm
    ]
    with patch.object(QInputDialog, "getText", side_effect=prompts), \
         patch.object(QMessageBox, "warning"), \
         patch.object(QMessageBox, "information"):
        result = win.ensure_unlocked(win)

    assert result is True
    assert path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    # The store is unlocked under the new passphrase and can read.
    store.set("default", "u", "p")
    assert store.get("default") == ("u", "p")

    # A fresh store with the new passphrase reads what was written.
    fresh = EncryptedFileStore(path, StaticPassphraseProvider("newpass"), db)
    assert fresh.get("default") == ("u", "p")
    win.close()


# ── 4h-3b: CredentialError shown, not swallowed ─────────────────────────

def test_ensure_unlocked_shows_credential_error_message(
    tmp_path: Path, qtbot,
) -> None:
    """A CredentialError other than WrongPassphrase shows a message and
    returns False; it does not loop and does not crash.
    """
    db, paths = _setup(tmp_path)
    path = paths.config_dir / "credentials.enc"

    class _BrokenStore:
        """Duck-typed store that raises on every unlock attempt."""
        kind = "file"
        def unlock(self, passphrase: str) -> None:
            raise CredentialError("the credential file is corrupt")
        def get(self, ref: str) -> tuple[str, str]:
            raise CredentialError("unreachable")
        def set(self, *a, **kw) -> None: pass
        def delete(self, ref: str) -> None: pass
        def list_refs(self) -> list[str]: return []

    # Seed a file so the create-flow branch does not fire.
    _seed = EncryptedFileStore(
        path, StaticPassphraseProvider("p"), db,
    )
    _seed.set("default", "u", "p")

    win = MainWindow(db, paths, _EmptyRunner(), store=_BrokenStore(), provider=None)

    with patch.object(QInputDialog, "getText", return_value=("anything", True)), \
         patch.object(QMessageBox, "critical") as crit:
        result = win.ensure_unlocked(win)

    assert result is False
    # The message was shown and it names the file problem.
    assert any("corrupt" in str(call) for call in crit.call_args_list)
    win.close()
