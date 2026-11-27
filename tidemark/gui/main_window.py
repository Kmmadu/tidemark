"""QMainWindow with navigation and tray icon."""

from __future__ import annotations

from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QSystemTrayIcon,
    QWidget,
)

from tidemark.core.credentials import CredentialProvider
from tidemark.core.engine import BackupRunner
from tidemark.gui.pages.dashboard import DashboardPage
from tidemark.gui.pages.devices import DevicesPage
from tidemark.gui.pages.history import HistoryPage
from tidemark.gui.pages.settings import SettingsPage
from tidemark.gui.wizard.restore_wizard import RestoreWizard
from tidemark.store.credentials import WrongPassphrase
from tidemark.store.db import Database
from tidemark.store.paths import Paths

# Max wrong passphrases before the unlock dialog gives up. Distinct from the
# dialog's own retry counter in CredentialsDialog (which handles a different
# flow — changing the passphrase, not unlocking).
_MAX_UNLOCK_ATTEMPTS = 3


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
        self.resize(1100, 700)

        self._db = db
        self._paths = paths
        self._runner = runner                # persisting: Backup now/all
        self._tester = tester if tester is not None else runner
        self._provider = provider
        self._store = store

        # Sidebar
        self._sidebar = QListWidget()
        self._sidebar.setObjectName("sidebar")
        self._sidebar.setFixedWidth(180)
        for label in ("Dashboard", "Devices", "History", "Settings"):
            QListWidgetItem(label, self._sidebar)
        self._sidebar.currentRowChanged.connect(self._on_navigate)

        # Pages. Each page gets ``unlocker=self.ensure_unlocked`` so it can
        # prompt for the passphrase and retry once when a worker emits
        # ``locked``. The wizard and the credentials dialog receive the same
        # callable from the page that constructs them.
        self._stack = QStackedWidget()
        self._dashboard = DashboardPage(db, runner, unlocker=self.ensure_unlocked)
        self._devices = DevicesPage(
            db, runner, tester=self._tester, unlocker=self.ensure_unlocked,
        )
        self._history = HistoryPage(
            db, paths, runner, provider=provider,
            unlocker=self.ensure_unlocked,
        )
        self._settings = SettingsPage(
            db, paths, store=store, unlocker=self.ensure_unlocked,
        )
        for page in (self._dashboard, self._devices, self._history, self._settings):
            self._stack.addWidget(page)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._sidebar)
        layout.addWidget(self._stack, 1)
        self.setCentralWidget(central)

        self._menu()

        # Tray
        self._tray = QSystemTrayIcon(self)
        self._tray.setToolTip(title)
        self._tray.setVisible(QSystemTrayIcon.isSystemTrayAvailable())

        self._sidebar.setCurrentRow(0)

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
        for i, label in enumerate(("Dashboard", "Devices", "History", "Settings")):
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

        Returns ``True`` when there is no store to unlock (keyring backend
        or env-var path), or when the user successfully enters the
        passphrase within ``_MAX_UNLOCK_ATTEMPTS``.

        Returns ``False`` on cancel, or after the last wrong passphrase.

        Called from the GUI thread. The dialog uses ``QLineEdit.EchoMode.Password``
        so the passphrase is masked. The create-passphrase flow (when
        ``credentials.enc`` does not exist yet) is not handled here — it is
        the credentials dialog's job, because creating a new file is a
        different user intent from unlocking an existing one.
        """
        if self._store is None:
            return True
        unlock = getattr(self._store, "unlock", None)
        if unlock is None:
            return True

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
                        "cancelled; try again from the menu.",
                    )
                continue
        return False

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        for w in self.findChildren(RestoreWizard):
            if getattr(w, "_restore_running", False):
                event.ignore()
                return
        super().closeEvent(event)
