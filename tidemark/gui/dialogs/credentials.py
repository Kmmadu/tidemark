"""Credentials dialog: backend, change-passphrase, reindex, and per-ref editor."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from tidemark.store.credentials import (
    CredentialStoreError,
    CredentialStoreFactory,
    CredentialStoreUnavailable,
    EncryptedFileStore,
    InteractivePassphraseProvider,
    StaticPassphraseProvider,
    WrongPassphrase,
    probe_keyring,
    reconcile,
)
from tidemark.store.db import Database
from tidemark.store.paths import Paths


class CredentialsDialog(QDialog):
    def __init__(self, db: Database, paths: Paths, parent=None) -> None:
        super().__init__(parent)
        self._db = db
        self._paths = paths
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
        try:
            store = CredentialStoreFactory(self._paths.config_dir, self._db).open(
                passphrase_provider=InteractivePassphraseProvider()
            )
            for ref in store.list_refs():
                self._refs.addItem(ref)
        except CredentialStoreUnavailable:
            # Store not usable; leave the list empty — the user can still
            # fix the backend above.
            pass

    def _on_ref_selected(self, ref: str) -> None:
        if ref:
            self._ref_input.setText(ref)

    def _open_store(self):
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        return factory.open(passphrase_provider=InteractivePassphraseProvider())

    def _on_save_backend(self) -> None:
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        factory.set_backend(self._backend.currentText())
        QMessageBox.information(self, "Saved", "Backend preference saved.")
        self._reload_refs()

    def _on_reindex(self) -> None:
        try:
            store = self._open_store()
        except CredentialStoreUnavailable as exc:
            QMessageBox.warning(self, "Credentials unavailable", str(exc))
            return
        indexed = reconcile(store, self._db)
        if not indexed:
            QMessageBox.information(self, "Reindex", "Nothing to reindex.")
        else:
            QMessageBox.information(
                self, "Reindex",
                f"Indexed {len(indexed)} ref(s): {', '.join(indexed)}",
            )
        self._reload_refs()

    def _on_change_passphrase(self) -> None:
        import getpass
        file_path = self._paths.config_dir / "credentials.enc"
        if not file_path.exists():
            QMessageBox.warning(self, "No file store",
                                "No file store exists to change.")
            return
        old = getpass.getpass("Current passphrase: ")
        new1 = getpass.getpass("New passphrase: ")
        new2 = getpass.getpass("Confirm new passphrase: ")
        if new1 != new2:
            QMessageBox.warning(self, "Mismatch", "Passphrases do not match.")
            return
        store = EncryptedFileStore(
            file_path, StaticPassphraseProvider(old), self._db,
        )
        try:
            store.rekey(
                StaticPassphraseProvider(old),
                StaticPassphraseProvider(new1),
            )
        except WrongPassphrase:
            QMessageBox.warning(self, "Wrong passphrase",
                                "Current passphrase is incorrect.")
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
        try:
            store = self._open_store()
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
        try:
            store = self._open_store()
            store.delete(ref)
        except CredentialStoreError as exc:
            QMessageBox.warning(self, "Delete failed", str(exc))
            return
        self._ref_input.clear()
        self._user_input.clear()
        self._pass_input.clear()
        self._reload_refs()
