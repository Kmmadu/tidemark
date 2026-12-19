"""QMainWindow with navigation and tray icon."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QAction, QCloseEvent, QIcon
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from tidemark.core.credentials import CredentialError, CredentialProvider
from tidemark.core.engine import BackupRunner
from tidemark.gui import icons
from tidemark.gui.pages.dashboard import DashboardPage
from tidemark.gui.pages.devices import DevicesPage
from tidemark.gui.pages.history import HistoryPage
from tidemark.gui.pages.settings import SettingsPage
from tidemark.gui.theme import notifier
from tidemark.gui.unlock import create_passphrase
from tidemark.gui.wizard.restore_wizard import RestoreWizard
from tidemark.store.credentials import FILE_NAME, WrongPassphrase
from tidemark.store.db import Database
from tidemark.store.paths import Paths

_MAX_UNLOCK_ATTEMPTS = 3

NAV_ITEMS = (
    ("Dashboard", "dashboard"),
    ("Devices", "devices"),
    ("History", "history"),
    ("Settings", "settings"),
)


class MainWindow(QMainWindow):
    def __init__(
        self,
        db: Database,
        paths: Paths,
        runner: BackupRunner,
        *,
        tester: BackupRunner | None = None,
        provider: CredentialProvider | None = None,
        store=None,
        demo: bool = False,
    ) -> None:
        super().__init__()
        title = "Tidemark"
        if demo:
            title += " [demo]"
        self.setWindowTitle(title)
        self.setMinimumSize(960, 620)
        self.resize(1180, 760)

        self._db = db
        self._paths = paths
        self._runner = runner
        self._tester = tester if tester is not None else runner
        self._provider = provider
        self._store = store

        self._sidebar = QListWidget()
        self._sidebar.setObjectName("sidebar")
        self._sidebar.setIconSize(QSize(20, 20))
        self._sidebar.setSpacing(4)
        self._sidebar.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for label, _icon in NAV_ITEMS:
            item = QListWidgetItem(label, self._sidebar)
            item.setSizeHint(QSize(0, 44))
        self._refresh_nav_icons()
        notifier().changed.connect(self._refresh_nav_icons)
        self._sidebar.currentRowChanged.connect(self._on_navigate)

        self._stack = QStackedWidget()
        self._dashboard = DashboardPage(db, runner, unlocker=self.ensure_unlocked)
        self._devices = DevicesPage(
            db, runner, tester=self._tester, unlocker=self.ensure_unlocked,
        )
        self._history = HistoryPage(
            db, paths, runner, provider=provider,
            unlocker=self.ensure_unlocked, demo=demo,
        )
        self._settings = SettingsPage(
            db, paths, store=store, unlocker=self.ensure_unlocked, demo=demo,
        )
        for page in (self._dashboard, self._devices, self._history, self._settings):
            self._stack.addWidget(page)
        self._dashboard.request_navigate.connect(self._go)
        self._history.request_navigate.connect(self._go)
        self._devices.request_backup_all.connect(self._on_backup_all)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_sidebar_panel(title))
        layout.addWidget(self._stack, 1)
        self.setCentralWidget(central)

        self._menu()

        # No bundled artwork yet: use the desktop theme's icon, falling back to
        # a stock Qt one. A tray icon with no image prints "No Icon set" and
        # shows as an empty slot on some desktops.
        icon = QIcon(icons.logo_pixmap(64))
        if icon.isNull():
            icon = QIcon.fromTheme(
                "drive-harddisk",
                self.style().standardIcon(QStyle.StandardPixmap.SP_DriveHDIcon),
            )
        self.setWindowIcon(icon)
        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip(title)
        self._tray.setVisible(QSystemTrayIcon.isSystemTrayAvailable())

        self._sidebar.setCurrentRow(0)

    def _build_sidebar_panel(self, title: str) -> QFrame:
        panel = QFrame()
        panel.setObjectName("sidebarPanel")
        panel.setFixedWidth(224)

        logo = QLabel()
        logo.setPixmap(icons.logo_pixmap(36))
        logo.setFixedSize(36, 36)
        name = QLabel("Tidemark")
        name.setObjectName("brandName")
        tag = QLabel("Demo mode" if "[demo]" in title else "Config backup")
        tag.setObjectName("brandTag")
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(name)
        names.addWidget(tag)
        brand = QHBoxLayout()
        brand.setSpacing(12)
        brand.addWidget(logo)
        brand.addLayout(names, 1)

        from tidemark import __version__
        version = QLabel(f"Version {__version__}")
        version.setObjectName("brandTag")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(16, 24, 16, 16)
        lay.setSpacing(24)
        lay.addLayout(brand)
        lay.addWidget(self._sidebar, 1)
        lay.addWidget(version)
        return panel

    def _refresh_nav_icons(self) -> None:
        for row, (_label, icon_name) in enumerate(NAV_ITEMS):
            self._sidebar.item(row).setIcon(icons.nav_icon(icon_name))

    def _go(self, page: str) -> None:
        for row, (label, _icon) in enumerate(NAV_ITEMS):
            if label.lower() == page.lower():
                self._sidebar.setCurrentRow(row)
                return

    def _menu(self) -> None:
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")
        backup_all = QAction("Backup all now", self)
        backup_all.triggered.connect(self._on_backup_all)
        file_menu.addAction(backup_all)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        view_menu = mb.addMenu("&View")
        for i, (label, _icon) in enumerate(NAV_ITEMS):
            act = QAction(label, self)
            act.triggered.connect(lambda _checked=False, idx=i: self._sidebar.setCurrentRow(idx))
            view_menu.addAction(act)

    def _on_navigate(self, row: int) -> None:
        if row < 0:
            return
        self._stack.setCurrentIndex(row)
        page = self._stack.currentWidget()
        if hasattr(page, "refresh"):
            page.refresh()

    def _on_backup_all(self) -> None:
        self._sidebar.setCurrentRow(0)
        self._dashboard._on_backup_all()

    def ensure_unlocked(self, parent=None) -> bool:
        """Ensure the credential store is unlocked.

        Returns True when there is no store to unlock (keyring or env-var
        path), when the user unlocks with the correct passphrase within
        ``_MAX_UNLOCK_ATTEMPTS``, or when the user completes the
        create-passphrase flow for a store whose file does not yet exist.

        The store's own ``path`` attribute is used when present. The earlier
        version guessed ``paths.config_dir / FILE_NAME``, which is wrong for
        any store whose path differs (tests, future backends): an existing
        file would look missing, ``create()`` would raise "already exists",
        and the store would never unlock. The fallback path is kept only for
        tests that pass a fake store without a ``path``.
        """
        if self._store is None:
            return True
        unlock = getattr(self._store, "unlock", None)
        if unlock is None:
            return True

        # The store knows its own path. Use it. Fall back to the
        # conventional path only when the store does not expose one (a
        # test double, not the real EncryptedFileStore).
        store_path = getattr(self._store, "path", None)
        if store_path is None:
            store_path = self._paths.config_dir / FILE_NAME

        if not store_path.exists():
            create = getattr(self._store, "create", None)
            if create is None:
                QMessageBox.critical(
                    parent or self, "Credentials unavailable",
                    "The credential store does not support creation.",
                )
                return False
            return create_passphrase(parent or self, self._store)

        for attempt in range(_MAX_UNLOCK_ATTEMPTS):
            passphrase, ok = QInputDialog.getText(
                parent or self,
                "Unlock credentials",
                "Passphrase:",
                QLineEdit.EchoMode.Password,
                "",
            )
            if not ok:
                return False
            if not passphrase:
                continue
            try:
                unlock(passphrase)
                return True
            except WrongPassphrase:
                remaining = _MAX_UNLOCK_ATTEMPTS - attempt - 1
                if remaining > 0:
                    QMessageBox.warning(
                        parent or self,
                        "Wrong passphrase",
                        f"Wrong passphrase. {remaining} attempt(s) remaining.",
                    )
                else:
                    QMessageBox.critical(
                        parent or self,
                        "Wrong passphrase",
                        "Too many wrong attempts. The action has been "
                        "cancelled; try again.",
                    )
                continue
            except CredentialError as exc:
                QMessageBox.critical(
                    parent or self,
                    "Credentials unavailable",
                    str(exc),
                )
                return False
        return False

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        for w in self.findChildren(RestoreWizard):
            if getattr(w, "_restore_running", False):
                event.ignore()
                return
        super().closeEvent(event)
