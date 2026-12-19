"""Settings page: related options grouped into sections."""

from __future__ import annotations

import subprocess

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from tidemark.gui.dialogs.credentials import CredentialsDialog
from tidemark.gui.icons import bind_icon
from tidemark.gui.unlock import Unlocker
from tidemark.gui.widgets.page_header import PageHeader
from tidemark.store.db import Database
from tidemark.store.paths import Paths
from tidemark.store.repositories import SettingsRepo

TIMEZONES = ["System", "UTC"]
REPOSITORY_URL = "https://github.com/Kmmadu/tidemark"
MAX_CONTENT_WIDTH = 760


class Section(QFrame):
    """A titled panel holding label / description / control rows."""

    def __init__(self, title: str, description: str = "") -> None:
        super().__init__()
        self.setObjectName("panel")
        heading = QLabel(title)
        heading.setObjectName("sectionTitle")
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(24, 20, 24, 12)
        self._lay.setSpacing(0)
        self._lay.addWidget(heading)
        if description:
            sub = QLabel(description)
            sub.setObjectName("muted")
            sub.setWordWrap(True)
            self._lay.addSpacing(4)
            self._lay.addWidget(sub)
        self._lay.addSpacing(8)

    def add_row(
        self, label: str, control: QWidget | None, description: str = "", *, last: bool = False
    ) -> None:
        if self._lay.count() > 0 and not getattr(self, "_first_row", True):
            rule = QFrame()
            rule.setObjectName("rule")
            self._lay.addWidget(rule)
        self._first_row = False
        text = QVBoxLayout()
        text.setSpacing(2)
        name = QLabel(label)
        name.setWordWrap(True)
        text.addWidget(name)
        if description:
            hint = QLabel(description)
            hint.setObjectName("muted")
            hint.setWordWrap(True)
            text.addWidget(hint)
        row = QHBoxLayout()
        row.setContentsMargins(0, 14, 0, 14)
        row.setSpacing(24)
        row.addLayout(text, 1)
        if control is not None:
            row.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        self._lay.addLayout(row)


class SettingsPage(QWidget):
    def __init__(
        self,
        db: Database,
        paths: Paths,
        *,
        store=None,
        unlocker: Unlocker | None = None,
    ) -> None:
        super().__init__()
        self._db = db
        self._paths = paths
        self._store = store
        self._unlocker = unlocker
        self._settings = SettingsRepo(db)

        self._manage_btn = QPushButton("Manage credentials…")
        self._manage_btn.setObjectName("primary")
        bind_icon(self._manage_btn, "key", "on_accent", 18)
        self._manage_btn.clicked.connect(self._on_manage_credentials)
        header = PageHeader(
            "Settings",
            "Credentials, storage and display. Changes save as you make them.",
            [self._manage_btn],
        )

        # Credentials
        creds = Section("Credentials", "How Tidemark signs in to your devices.")
        self._backend_label = QLabel()
        self._backend_label.setObjectName("muted")
        creds.add_row("Storage backend", self._backend_label,
                      "Passwords are never written to the config repository or the logs.")

        # Storage
        storage = Section("Storage", "What Tidemark keeps on this computer.")
        self._raw_check = QCheckBox("On")
        self._raw_check.setAccessibleName("store_raw: keep secrets in stored snapshots")
        self._store_raw_value = (
            (self._settings.get("store_raw") or "true").lower() == "true"
        )
        self._raw_check.setChecked(self._store_raw_value)
        self._raw_check.stateChanged.connect(self._on_raw_changed)
        storage.add_row(
            "Store secrets in snapshots (store_raw)", self._raw_check,
            "On: snapshots keep secrets intact so they can be restored; a change "
            "that only touches a secret is not detected. Off: secrets are replaced "
            "by <<TIDEMARK-REDACTED>> and those snapshots cannot be restored.",
        )
        data_label = QLabel(str(paths.data_dir))
        data_label.setObjectName("muted")
        data_label.setWordWrap(True)
        data_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        open_btn = QPushButton("Open folder")
        bind_icon(open_btn, "folder", "text", 18)
        open_btn.clicked.connect(self._open_data_dir)
        storage.add_row("Data directory", open_btn, "")
        storage._lay.addWidget(data_label)
        storage._lay.addSpacing(12)

        # Display
        display = Section("Display")
        self._tz_combo = QComboBox()
        self._tz_combo.addItems(TIMEZONES)
        self._tz_combo.setAccessibleName("Timezone")
        saved_tz = self._settings.get("display.timezone") or "System"
        if saved_tz in TIMEZONES:
            self._tz_combo.setCurrentText(saved_tz)
        self._tz_combo.currentTextChanged.connect(self._on_tz_changed)
        display.add_row("Timezone", self._tz_combo, "Used when showing backup times.")
        display.add_row(
            "Appearance", QLabel("Follows your system"),
            "Tidemark switches between light and dark with your desktop setting.")

        # About
        about = Section("About")
        from tidemark import __version__
        about.add_row("Version", QLabel(__version__))
        link = QLabel(f'<a href="{REPOSITORY_URL}">github.com/Kmmadu/tidemark</a>')
        link.setOpenExternalLinks(True)
        link.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        self._repo_link = link
        about.add_row("Repository", link)

        column = QWidget()
        column.setMaximumWidth(MAX_CONTENT_WIDTH)
        column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        col_lay = QVBoxLayout(column)
        col_lay.setContentsMargins(0, 0, 12, 0)
        col_lay.setSpacing(16)
        for section in (creds, storage, display, about):
            col_lay.addWidget(section)
        col_lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        holder_lay = QHBoxLayout(holder)
        holder_lay.setContentsMargins(0, 0, 0, 0)
        holder_lay.addWidget(column, 1)
        holder_lay.addStretch(0)
        scroll.setWidget(holder)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 0)
        layout.setSpacing(24)
        layout.addWidget(header)
        layout.addWidget(scroll, 1)

        self.refresh()

    def refresh(self) -> None:
        from tidemark.store.credentials import CredentialStoreFactory
        factory = CredentialStoreFactory(self._paths.config_dir, self._db)
        self._backend_label.setText(factory.get_configured_backend())

    def _on_manage_credentials(self) -> None:
        if self._store is None:
            # Demo mode, environment credentials and the system keyring have no
            # credential file to manage here. Say so instead of raising.
            QMessageBox.information(
                self, "Credentials",
                "This session has no credential file to manage. That is the "
                "case in demo mode, when credentials come from the environment, "
                "or when the system keyring is in use.",
            )
            return
        dlg = CredentialsDialog(
            self._db, self._paths, self,
            store=self._store, unlocker=self._unlocker,
        )
        dlg.exec()
        self.refresh()

    def _on_raw_changed(self, _state: int) -> None:
        new_value = self._raw_check.isChecked()
        if new_value is False and self._store_raw_value is True:
            confirm = QMessageBox(self)
            confirm.setWindowTitle("Enable redaction?")
            confirm.setIcon(QMessageBox.Icon.Warning)
            confirm.setText(
                "Turning this off stores future snapshots with secrets "
                "replaced by <<TIDEMARK-REDACTED>>."
            )
            confirm.setInformativeText(
                "Those snapshots cannot be restored. Earlier raw snapshots "
                "on disk remain raw; this does not change them.\n\n"
                "Enable redaction?"
            )
            confirm.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            confirm.setDefaultButton(QMessageBox.StandardButton.No)
            if confirm.exec() != QMessageBox.StandardButton.Yes:
                self._raw_check.blockSignals(True)
                self._raw_check.setChecked(self._store_raw_value)
                self._raw_check.blockSignals(False)
                return

        self._store_raw_value = new_value
        self._settings.set("store_raw", "true" if new_value else "false")

    def _on_tz_changed(self, text: str) -> None:
        self._settings.set("display.timezone", text)

    def _open_data_dir(self) -> None:
        try:
            subprocess.Popen(["xdg-open", str(self._paths.data_dir)])
        except FileNotFoundError:
            pass
