"""Credentials dialog: backend, change-passphrase, reindex, and per-ref editor.

M3.1-4h-3b:
- Requires an injected store. The ``sys.modules`` fallback was a hack and a
  spoofable one; tests inject a store explicitly.
- ``_on_change_passphrase`` rekeys on the live store, then drops the cache
  and re-unlocks under the new passphrase, so the next ``set`` writes under
  the new key. The earlier version rekeyed a throwaway instance and left
  the live store's cache holding the old key.
- ``_create_passphrase`` calls the shared ``create_passphrase`` helper;
  before this it called ``unlock`` on a throwaway, produced no file, and
  reported success.
- Every ``except CredentialStoreError`` becomes ``except CredentialError``
  so ``CredentialStoreLocked`` (which lives in core under ``CredentialError``)
  is caught. On a locked store, the unlocker is called once and the
  operation retried; if the unlocker is missing or returns False, the
  locked message is shown.
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from tidemark.core.credentials import CredentialError, CredentialStoreLocked
from tidemark.gui.unlock import RetryOnce, Unlocker, create_passphrase
from tidemark.store.credentials import (
    CredentialStore,
    CredentialStoreFactory,
    StaticPassphraseProvider,
    WrongPassphrase,
    probe_keyring,
    reconcile,
)
from tidemark.store.db import Database
from tidemark.store.paths import Paths


class CredentialsDialog(QDialog):
    def __init__(
        self,
        db: Database,
        paths: Paths,
        parent=None,
        *,
        store: CredentialStore,
        unlocker: Unlocker | None = None,
    ) -> None:
        super().__init__(parent)
        if store is None:
            raise RuntimeError(
                "CredentialsDialog requires an injected store; the "
                "standalone fallback was removed in 4h-3b."
            )
        self._db = db
        self._paths = paths
        self._store = store
        self._unlocker = unlocker
        self.setWindowTitle("Credentials")
        self.resize(600, 480)

        backend_group = QGroupBox("Backend")
        backend_form = QFormLayout(backend_group)

        factory = CredentialStoreFactory(paths.config_dir, db)
        self._backend = QComboBox()
        self._backend.addItems(["keyring", "file"])
        self._backend.setCurrentText(
            factory.get_configured_backend()
            if factory.get_configured_backend() != "unset"
            else "keyring"
        )

        keyring_usable, reason = probe_keyring()
        self._status = QLabel(
            f"keyring usable now: {'yes' if keyring_usable else 'no'} ({reason})")
        self._status.setObjectName("muted")

        self._save_backend = QPushButton("Save backend")
        self._save_backend.clicked.connect(self._on_save_backend)
        self._reindex = QPushButton("Reindex from devices")
        self._reindex.clicked.connect(self._on_reindex)
        self._change_pw = QPushButton("Change file passphrase…")
        self._change_pw.clicked.connect(self._on_change_passphrase)

        backend_form.addRow("Backend:", self._backend)
        backend_form.addRow(self._status)
        row = QHBoxLayout()
        row.addWidget(self._save_backend)
        row.addWidget(self._reindex)
        row.addWidget(self._change_pw)
        backend_form.addRow(row)

        refs_group = QGroupBox("Credential refs")
        refs_layout = QVBoxLayout(refs_group)

        self._refs = QListWidget()
        self._refs.currentTextChanged.connect(self._on_ref_selected)

        self._ref_input = QLineEdit()
        self._ref_input.setPlaceholderText("ref name (default, r1, ...)")
        self._user_input = QLineEdit()
        self._user_input.setPlaceholderText("username")
        self._pass_input = QLineEdit()
        self._pass_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._pass_input.setPlaceholderText("password")

        form = QFormLayout()
        form.addRow("Ref:", self._ref_input)
        form.addRow("Username:", self._user_input)
        form.addRow("Password:", self._pass_input)

        set_btn = QPushButton("Set")
        set_btn.clicked.connect(self._on_set_ref)
        delete_btn = QPushButton("Delete")
        delete_btn.clicked.connect(self._on_delete_ref)
        btn_row = QHBoxLayout()
        btn_row.addWidget(set_btn)
        btn_row.addWidget(delete_btn)
        btn_row.addStretch(1)

        refs_layout.addWidget(self._refs)
        refs_layout.addLayout(form)
        refs_layout.addLayout(btn_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(16)
        layout.addWidget(backend_group)
        layout.addWidget(refs_group)
        layout.addWidget(buttons)

        self._reload_refs()

    # ── Helpers ──────────────────────────────────────────────────────────

    def _with_unlock(self, action) -> bool:  # noqa: ANN001
        """Run ``action``; on CredentialStoreLocked, prompt once and retry.

        The prompt is the injected ``self._unlocker``; if none is set, the
        locked message is shown and ``action`` is not retried. A second
        locked result after a successful unlock is final.
        """
        guard = RetryOnce()
        try:
            action()
            return True
        except CredentialStoreLocked:
            pass
        except CredentialError as exc:
            QMessageBox.warning(self, "Credentials error", str(exc))
            return False

        if self._unlocker is None:
            QMessageBox.warning(
                self, "Credentials locked", "the credential store is locked",
            )
            return False
        if not guard.take() or not self._unlocker(self):
            return False
        try:
            action()
            return True
        except CredentialError as exc:
            QMessageBox.warning(self, "Credentials error", str(exc))
            return False

    # ── Actions ──────────────────────────────────────────────────────────

    def _reload_refs(self) -> None:
        self._refs.clear()

        def _load() -> None:
            for ref in self._store.list_refs():
                self._refs.addItem(ref)

        self._with_unlock(_load)

    def _on_ref_selected(self, ref: str) -> None:
        if ref:
            self._ref_input.setText(ref)

    def _on_save_backend(self) -> None:
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        factory.set_backend(self._backend.currentText())
        QMessageBox.information(self, "Saved", "Backend preference saved.")
        self._reload_refs()

    def _on_reindex(self) -> None:
        result: dict[str, int] = {"n": -1}

        def _do() -> None:
            indexed = reconcile(self._store, self._db)
            result["n"] = len(indexed)
            if not indexed:
                QMessageBox.information(self, "Reindex", "Nothing to reindex.")
            else:
                QMessageBox.information(
                    self, "Reindex",
                    f"Indexed {len(indexed)} ref(s): {', '.join(indexed)}",
                )

        self._with_unlock(_do)
        self._reload_refs()

    def _on_change_passphrase(self) -> None:
        """Rekey the live store, then re-unlock under the new passphrase.

        The earlier version created a fresh ``EncryptedFileStore`` and
        rekeyed that. The live store kept its old cached key and the next
        ``set`` would have written the old key's ciphertext over a file
        that only the new passphrase could open. Here the rekey runs on
        ``self._store`` so the object the app uses is the object that gets
        the new salt and key. ``unlock(new)`` afterwards installs the new
        key in the cache, so the next read/write does not prompt again.
        """
        file_path = self._paths.config_dir / "credentials.enc"
        if not file_path.exists():
            if not create_passphrase(self, self._store):
                return
            self._reload_refs()
            return

        current, ok = QInputDialog.getText(
            self, "Change passphrase", "Current passphrase:",
            QLineEdit.EchoMode.Password, "",
        )
        if not ok:
            return
        new1, ok = QInputDialog.getText(
            self, "Change passphrase", "New passphrase:",
            QLineEdit.EchoMode.Password, "",
        )
        if not ok or not new1:
            return
        new2, ok = QInputDialog.getText(
            self, "Change passphrase", "Confirm new passphrase:",
            QLineEdit.EchoMode.Password, "",
        )
        if not ok:
            return
        if new1 != new2:
            QMessageBox.warning(self, "Mismatch", "Passphrases do not match.")
            return

        try:
            self._store.rekey(
                StaticPassphraseProvider(current),
                StaticPassphraseProvider(new1),
            )
        except WrongPassphrase:
            QMessageBox.warning(self, "Wrong passphrase",
                                "Current passphrase is incorrect.")
            return
        except CredentialError as exc:
            QMessageBox.warning(self, "Change failed", str(exc))
            return
        # rekey leaves the cache empty and the provider set to ``new``. On
        # the live store that means the next read will derive from ``new``
        # and succeed, but the cache is empty until then. Proving the new
        # passphrase decrypts once, and caching the key, avoids a surprise
        # prompt on the next read.
        try:
            self._store.unlock(new1)
        except WrongPassphrase:
            # Cannot happen if rekey succeeded; defensive.
            QMessageBox.warning(
                self, "Change failed",
                "The file was rekeyed but could not be unlocked with the "
                "new passphrase. Restart the GUI.",
            )
            return
        QMessageBox.information(self, "Done", "Passphrase changed.")

    def _on_set_ref(self) -> None:
        ref = self._ref_input.text().strip()
        username = self._user_input.text().strip()
        password = self._pass_input.text()
        if not ref or not username or not password:
            QMessageBox.warning(self, "Missing fields",
                                "Ref, username and password are required.")
            return

        def _do() -> None:
            self._store.set(ref, username, password)

        if not self._with_unlock(_do):
            return
        self._pass_input.clear()
        self._reload_refs()
        QMessageBox.information(self, "Saved", f"Ref {ref!r} saved.")

    def _on_delete_ref(self) -> None:
        ref = self._ref_input.text().strip()
        if not ref:
            return
        answer = QMessageBox.question(
            self, "Delete ref",
            f"Delete credential ref {ref!r}?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def _do() -> None:
            self._store.delete(ref)

        if not self._with_unlock(_do):
            return
        self._ref_input.clear()
        self._user_input.clear()
        self._pass_input.clear()
        self._reload_refs()
