"""CredentialsDialog — live-store rekey, locked-store prompt on file operations.

The dialog's refs list is the SQLite index, always available. ``list_refs``
does not touch the credentials file and cannot raise ``CredentialStoreLocked``.
So opening the dialog on a locked store does not prompt — there is nothing to
prompt for. The prompt belongs on operations that read the file: ``set``,
``delete``, ``reindex`` (via ``reconcile`` → ``store.get``), and
``change-passphrase``. That is the behaviour these tests exercise.

Claude's 4h-2 review named three failures these cover:

- ``_on_change_passphrase`` rekeying a throwaway instance, leaving the live
  store's cached key on the old passphrase.
- ``_reload_refs`` catching ``CredentialStoreError`` (misses
  ``CredentialStoreLocked`` under ``CredentialError``) and never using the
  stored ``unlocker``. (The list-refs path does not raise, so the fix is
  about the file operations. The tests below are on those.)
- ``CredentialsDialog`` without an injected store: construction raises.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QInputDialog, QMessageBox

from tidemark.core.credentials import CredentialStoreLocked
from tidemark.gui.dialogs.credentials import CredentialsDialog
from tidemark.store.credentials import (
    EncryptedFileStore,
    NullPassphraseProvider,
    StaticPassphraseProvider,
    WrongPassphrase,
)
from tidemark.store.db import Database, migrate
from tidemark.store.paths import Paths


def _setup(tmp_path: Path) -> tuple[Database, Paths, Path]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    return db, paths, paths.config_dir / "credentials.enc"


def _seed_store(
    path: Path, db: Database, passphrase: str = "correct",
) -> EncryptedFileStore:
    seed = EncryptedFileStore(path, StaticPassphraseProvider(passphrase), db)
    seed.set("default", "u", "p")
    return seed


def _locked_store(path: Path, db: Database) -> EncryptedFileStore:
    return EncryptedFileStore(path, NullPassphraseProvider(), db)


# ── Live-store rekey ──────────────────────────────────────────────────────

def test_change_passphrase_acts_on_live_store(tmp_path: Path, qtbot) -> None:
    """After the dialog's change-passphrase, the live store can read and
    write under the new passphrase, and a fresh store opened with the new
    passphrase sees the values the live store wrote.
    """
    db, paths, path = _setup(tmp_path)
    _seed_store(path, db, "oldpass")
    live = _locked_store(path, db)
    live.unlock("oldpass")

    dlg = CredentialsDialog(db, paths, store=live)

    prompts = [
        ("oldpass", True),
        ("newpass", True),
        ("newpass", True),
    ]
    with patch.object(QInputDialog, "getText", side_effect=prompts), \
         patch.object(QMessageBox, "information"), \
         patch.object(QMessageBox, "warning"):
        dlg._on_change_passphrase()  # noqa: SLF001

    live.set("other", "bob", "hunter2")
    assert live.get("other") == ("bob", "hunter2")
    assert live.get("default") == ("u", "p")

    fresh = EncryptedFileStore(path, StaticPassphraseProvider("newpass"), db)
    assert fresh.get("default") == ("u", "p")
    assert fresh.get("other") == ("bob", "hunter2")

    stale = EncryptedFileStore(path, StaticPassphraseProvider("oldpass"), db)
    with pytest.raises(WrongPassphrase):
        stale.get("default")


def test_change_passphrase_wrong_current_refused(tmp_path: Path, qtbot) -> None:
    db, paths, path = _setup(tmp_path)
    _seed_store(path, db, "correct")
    live = _locked_store(path, db)
    live.unlock("correct")

    dlg = CredentialsDialog(db, paths, store=live)
    prompts = [
        ("wrong", True),
        ("newpass", True),
        ("newpass", True),
    ]
    with patch.object(QInputDialog, "getText", side_effect=prompts), \
         patch.object(QMessageBox, "information"), \
         patch.object(QMessageBox, "warning"):
        dlg._on_change_passphrase()  # noqa: SLF001

    still_original = EncryptedFileStore(
        path, StaticPassphraseProvider("correct"), db,
    )
    assert still_original.get("default") == ("u", "p")
    not_new = EncryptedFileStore(
        path, StaticPassphraseProvider("newpass"), db,
    )
    with pytest.raises(WrongPassphrase):
        not_new.get("default")


# ── Locked store: Set ref (a file operation) prompts via the unlocker ─────

def test_set_ref_on_locked_store_prompts_via_unlocker(
    tmp_path: Path, qtbot,
) -> None:
    """Opening the dialog does not prompt (the refs list is the index,
    always available). Clicking Set prompts through the injected unlocker
    once, retries the set, and the ref is written.

    This is the flow Claude's item 3 was about: a file operation on a
    locked store must not surface a raw CredentialStoreLocked to the user
    and must use the unlocker.
    """
    db, paths, path = _setup(tmp_path)
    _seed_store(path, db, "correct")
    live = _locked_store(path, db)

    unlock_calls = {"n": 0}

    def _unlocker(_parent) -> bool:  # noqa: ANN001
        unlock_calls["n"] += 1
        live.unlock("correct")
        return True

    dlg = CredentialsDialog(db, paths, store=live, unlocker=_unlocker)

    # The refs list loaded from the index without prompting.
    assert unlock_calls["n"] == 0
    assert dlg._refs.count() == 1  # noqa: SLF001

    # Now trigger a file operation: Set a new ref.
    dlg._ref_input.setText("other")  # noqa: SLF001
    dlg._user_input.setText("bob")  # noqa: SLF001
    dlg._pass_input.setText("hunter2")  # noqa: SLF001
    with patch.object(QMessageBox, "information"):
        dlg._on_set_ref()  # noqa: SLF001

    assert unlock_calls["n"] == 1
    assert live.get("other") == ("bob", "hunter2")


def test_set_ref_on_locked_store_without_unlocker_shows_message(
    tmp_path: Path, qtbot,
) -> None:
    """With no unlocker, a locked store's Set shows 'the credential store
    is locked' and writes nothing. Dialog construction does not raise.
    """
    db, paths, path = _setup(tmp_path)
    _seed_store(path, db, "correct")
    live = _locked_store(path, db)

    dlg = CredentialsDialog(db, paths, store=live)

    dlg._ref_input.setText("other")  # noqa: SLF001
    dlg._user_input.setText("bob")  # noqa: SLF001
    dlg._pass_input.setText("hunter2")  # noqa: SLF001
    with patch.object(QMessageBox, "warning") as warn:
        dlg._on_set_ref()  # noqa: SLF001

    # The warning names the locked state; nothing was written.
    assert any("locked" in str(call) for call in warn.call_args_list)
    # The live store, still locked, cannot read the ref.
    with pytest.raises(CredentialStoreLocked):
        live.get("other")


# ── No injected store: construction raises ────────────────────────────────

def test_dialog_requires_injected_store(tmp_path: Path, qtbot) -> None:
    db, paths, _path = _setup(tmp_path)
    with pytest.raises(RuntimeError, match="requires an injected store"):
        CredentialsDialog(db, paths, store=None)  # type: ignore[arg-type]
