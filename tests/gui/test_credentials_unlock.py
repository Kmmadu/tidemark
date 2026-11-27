"""``MainWindow.ensure_unlocked`` — passphrase prompt, wrong-passphrase loop,
and cancel. Uses the real ``EncryptedFileStore`` in a tmp dir; monkeypatches
only ``QInputDialog.getText`` and ``QMessageBox``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QInputDialog, QMessageBox

from tidemark.core.credentials import CredentialStoreLocked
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
