"""Credentials dialog: backend, change-passphrase, reindex, and per-ref editor."""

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

from tidemark.gui.unlock import Unlocker
from tidemark.store.credentials import (
    CredentialStore,
    CredentialStoreError,
    CredentialStoreFactory,
    CredentialStoreUnavailable,
    EncryptedFileStore,
    StaticPassphraseProvider,
    WrongPassphrase,
    probe_keyring,
    reconcile,
)
from tidemark.store.db import Database
from tidemark.store.paths import Paths

_FILE_NAME = "credentials.enc"
_CREATE_MAX_MISMATCHES = 10  # safety bound; the user can always cancel


class CredentialsDialog(QDialog):
    def __init__(
        self,
        db: Database,
        paths: Paths,
        parent=None,
        *,
        store: CredentialStore | None = None,
        unlocker: Unlocker | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._paths = paths
        self._store = store
        self._unlocker = unlocker
        self.setWindowTitle("Credentials")
        self.resize(600, 480)

        # ── Backend selection ─────────────────────────────────────────────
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

        # ── Per-ref editor ────────────────────────────────────────────────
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

        # ── Dialog buttons ────────────────────────────────────────────────
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.addWidget(backend_group)
        layout.addWidget(refs_group)
        layout.addWidget(buttons)

        self._reload_refs()

    def _reload_refs(self) -> None:
        self._refs.clear()
        store = self._store_for_use()
        if store is None:
            return
        try:
            for ref in store.list_refs():
                self._refs.addItem(ref)
        except CredentialStoreError:
            # Leave the list as-is; the user can still fix the backend.
            pass

    def _on_ref_selected(self, ref: str) -> None:
        if ref:
            self._ref_input.setText(ref)

    def _store_for_use(self) -> CredentialStore | None:
        """Return the injected store if one was provided; otherwise fail.

        The dialog always receives the live store from ``SettingsPage`` in
        production. The fallback that opens a fresh store is **test-only**:
        a fresh ``EncryptedFileStore`` opened with an empty passphrase would
        allow this dialog to create a ``credentials.enc`` that nobody can
        recover, and that path must not be reachable outside a test run.

        Detected by ``pytest`` being importable and loaded. If a future
        automated (non-pytest) caller wants the standalone dialog, it must
        construct the dialog with an injected store; that is the whole point
        of the injection.
        """
        if self._store is not None:
            return self._store
        import sys
        if "pytest" not in sys.modules:
            raise RuntimeError(
                "CredentialsDialog requires an injected store outside tests"
            )
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        try:
            return factory.open(passphrase_provider=StaticPassphraseProvider(""))
        except CredentialStoreUnavailable:
            return None

    def _on_save_backend(self) -> None:
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        factory.set_backend(self._backend.currentText())
        QMessageBox.information(self, "Saved", "Backend preference saved.")
        self._reload_refs()

    def _on_reindex(self) -> None:
        store = self._store_for_use()
        if store is None:
            QMessageBox.warning(
                self, "Credentials unavailable",
                "the credential store is not available",
            )
            return
        try:
            indexed = reconcile(store, self._db)
        except CredentialStoreError as exc:
            QMessageBox.warning(self, "Reindex failed", str(exc))
            return
        if not indexed:
            QMessageBox.information(self, "Reindex", "Nothing to reindex.")
        else:
            QMessageBox.information(
                self, "Reindex",
                f"Indexed {len(indexed)} ref(s): {', '.join(indexed)}",
            )
        self._reload_refs()

    def _on_change_passphrase(self) -> None:
        file_path = self._paths.config_dir / _FILE_NAME
        if not file_path.exists():
            self._create_passphrase(file_path)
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

        store = EncryptedFileStore(
            file_path, StaticPassphraseProvider(current), self._db,
        )
        try:
            store.rekey(
                StaticPassphraseProvider(current),
                StaticPassphraseProvider(new1),
            )
        except WrongPassphrase:
            QMessageBox.warning(self, "Wrong passphrase",
                                "Current passphrase is incorrect.")
            return
        QMessageBox.information(self, "Done", "Passphrase changed.")

    def _create_passphrase(self, file_path) -> None:  # noqa: ANN001
        """Create-passphrase flow: two masked prompts, mismatch re-prompts."""
        for _ in range(_CREATE_MAX_MISMATCHES):
            new1, ok = QInputDialog.getText(
                self, "Create passphrase", "Passphrase:",
                QLineEdit.EchoMode.Password, "",
            )
            if not ok:
                return
            if not new1:
                continue
            new2, ok = QInputDialog.getText(
                self, "Create passphrase", "Confirm passphrase:",
                QLineEdit.EchoMode.Password, "",
            )
            if not ok:
                return
            if new1 != new2:
                QMessageBox.warning(self, "Mismatch",
                                    "Passphrases do not match. Try again.")
                continue
            store = EncryptedFileStore(
                file_path, StaticPassphraseProvider(new1), self._db,
            )
            try:
                store.unlock(new1)
            except WrongPassphrase:
                QMessageBox.warning(
                    self, "Creation failed",
                    "Could not create credential file (unexpected).",
                )
                return
            QMessageBox.information(
                self, "Done",
                "Credential file created. Use `Set` to add a credential ref.",
            )
            self._reload_refs()
            return
        QMessageBox.warning(
            self, "Cancelled",
            "Too many mismatch attempts. Passphrase not created.",
        )

    def _on_set_ref(self) -> None:
        ref = self._ref_input.text().strip()
        username = self._user_input.text().strip()
        password = self._pass_input.text()
        if not ref or not username or not password:
            QMessageBox.warning(self, "Missing fields",
                                "Ref, username and password are required.")
            return
        store = self._store_for_use()
        if store is None:
            QMessageBox.warning(self, "Credentials unavailable",
                                "the credential store is locked or unavailable")
            return
        try:
            store.set(ref, username, password)
        except CredentialStoreError as exc:
            QMessageBox.warning(self, "Save failed", str(exc))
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
        store = self._store_for_use()
        if store is None:
            QMessageBox.warning(self, "Credentials unavailable",
                                "the credential store is locked or unavailable")
            return
        try:
            store.delete(ref)
        except CredentialStoreError as exc:
            QMessageBox.warning(self, "Delete failed", str(exc))
            return
        self._ref_input.clear()
        self._user_input.clear()
        self._pass_input.clear()
        self._reload_refs()
