"""Settings page: related options grouped into sections."""

from __future__ import annotations

import subprocess

from PySide6.QtCore import Qt, QTime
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
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from tidemark.daemon import notify, schedule
from tidemark.gui.dialogs.credentials import CredentialsDialog
from tidemark.gui.icons import bind_icon
from tidemark.gui.unlock import Unlocker
from tidemark.gui.widgets.badge import Notice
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
        demo: bool = False,
    ) -> None:
        super().__init__()
        self._demo = demo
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

        # Automatic backups
        auto = Section(
            "Automatic backups",
            "Back up every enabled device once a day, even when Tidemark is closed.",
        )
        self._sched_check = QCheckBox("On")
        self._sched_check.setAccessibleName("Back up every day")
        self._sched_time = QTimeEdit(QTime(2, 0))
        self._sched_time.setDisplayFormat("HH:mm")
        self._sched_time.setAccessibleName("Backup time of day")
        self._sched_apply = QPushButton("Apply")
        self._sched_apply.setAccessibleName("Apply the backup schedule")
        self._sched_apply.clicked.connect(self._on_apply_schedule)
        controls = QWidget()
        controls_lay = QHBoxLayout(controls)
        controls_lay.setContentsMargins(0, 0, 0, 0)
        controls_lay.setSpacing(12)
        for widget in (self._sched_check, self._sched_time, self._sched_apply):
            controls_lay.addWidget(widget)
        auto.add_row(
            "Back up every day", controls,
            "Uses this computer's clock. If it is off at that time, the backup "
            "runs the next time it starts. Press Apply to save.",
        )
        self._alert_check = QCheckBox("On")
        self._alert_check.setAccessibleName("Notify me when an automatic backup fails")
        self._alert_check.setChecked(notify.alerts_enabled(db))
        self._alert_check.stateChanged.connect(self._on_alert_changed)
        self._alert_test = QPushButton("Send test")
        self._alert_test.setAccessibleName("Send a test notification")
        self._alert_test.clicked.connect(self._on_test_alert)
        alert_controls = QWidget()
        alert_lay = QHBoxLayout(alert_controls)
        alert_lay.setContentsMargins(0, 0, 0, 0)
        alert_lay.setSpacing(12)
        alert_lay.addWidget(self._alert_check)
        alert_lay.addWidget(self._alert_test)
        auto.add_row(
            "Notify me when a backup fails", alert_controls,
            "A desktop notification when an automatic backup fails or cannot start.",
        )
        self._sound_check = QCheckBox("On")
        self._sound_check.setAccessibleName("Play a sound with the notification")
        self._sound_check.setChecked(notify.sound_enabled(db))
        self._sound_check.stateChanged.connect(self._on_sound_changed)
        auto.add_row(
            "Play a sound", self._sound_check,
            "A short warning sound with the notification, so you notice it when "
            "you are away from the screen.",
        )
        self._sched_status = QLabel()
        self._sched_status.setObjectName("muted")
        self._sched_status.setWordWrap(True)
        self._alert_status = QLabel()
        self._alert_status.setObjectName("muted")
        self._alert_status.setWordWrap(True)
        self._alert_status.setVisible(False)
        self._sched_warning = Notice("warning")
        self._sched_error = Notice("danger")
        auto._lay.addWidget(self._sched_status)
        auto._lay.addWidget(self._alert_status)
        auto._lay.addSpacing(8)
        auto._lay.addWidget(self._sched_warning)
        auto._lay.addWidget(self._sched_error)
        auto._lay.addSpacing(12)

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
        for section in (creds, auto, storage, display, about):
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
        backend = factory.get_configured_backend()
        self._backend_label.setText(backend)
        self._refresh_schedule(backend)

    def _refresh_schedule(self, backend: str) -> None:
        when = schedule.read_time()
        installed = when is not None
        self._sched_check.setChecked(installed)
        if when is not None:
            self._sched_time.setTime(QTime.fromString(when, "HH:mm"))
        # A scheduled run cannot type the passphrase for the encrypted file.
        blocked = backend == "file"
        usable = (installed or not blocked) and not self._demo
        for widget in (self._sched_check, self._sched_time, self._sched_apply):
            widget.setEnabled(usable)
        self._sched_warning.setText(
            "Your credentials are in the encrypted file, and an automatic run "
            "cannot type its passphrase. Move them to the system keyring "
            "(tidemark credentials migrate-file-to-keyring), or set up the "
            "schedule from the command line with --passphrase-file."
        )
        self._sched_warning.setVisible(blocked and not self._demo)
        if self._demo:
            self._sched_status.setText(
                "Demo mode uses fake devices, so automatic backups are not available here."
            )
            return
        if when is None:
            self._sched_status.setText("Off. Backups run only when you start them.")
        else:
            nxt = schedule.next_occurrence(when)
            self._sched_status.setText(
                f"On. Every day at {when}. Next backup: {nxt:%a %d %b at %H:%M}."
            )

    def _on_alert_changed(self, _state: int) -> None:
        notify.set_alerts_enabled(self._db, self._alert_check.isChecked())

    def _on_sound_changed(self, _state: int) -> None:
        notify.set_sound_enabled(self._db, self._sound_check.isChecked())

    def _on_test_alert(self) -> None:
        ok = notify.send_desktop(
            "Tidemark: test notification",
            "If you can read this, failed automatic backups will reach you.",
        )
        heard = notify.play_sound() if self._sound_check.isChecked() else None
        if not ok:
            text = (
                "Could not show a notification. Install notify-send (package "
                "libnotify-bin on Ubuntu) and make sure a desktop session is running."
            )
        else:
            text = (
                "Test notification sent. If you did not see it, check your "
                "desktop's Do Not Disturb setting."
            )
        if heard is False:
            text += (
                " The sound could not be played; install canberra-gtk-play "
                "(libcanberra-gtk3-module) or pulseaudio-utils."
            )
        self._alert_status.setText(text)
        self._alert_status.setVisible(True)

    def _on_apply_schedule(self) -> None:
        self._sched_error.setVisible(False)
        try:
            if self._sched_check.isChecked():
                schedule.install(self._sched_time.time().toString("HH:mm"))
            else:
                schedule.remove()
        except schedule.ScheduleError as exc:
            self._sched_error.setText(str(exc))
            self._sched_error.setVisible(True)
        self.refresh()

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
