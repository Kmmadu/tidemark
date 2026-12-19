"""Devices page: summary cards, inventory table, per-row actions."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tidemark.core.engine import BackupRunner
from tidemark.core.models import Device, RunStatus
from tidemark.gui.dialogs.device_edit import DeviceEditDialog
from tidemark.gui.dialogs.import_yaml import ImportYamlDialog
from tidemark.gui.icons import bind_icon, themed_icon
from tidemark.gui.models.device_model import DeviceInventoryModel
from tidemark.gui.unlock import RetryOnce, Unlocker, guarded, park_worker
from tidemark.gui.widgets.badge import Notice
from tidemark.gui.widgets.page_header import EmptyState, PageHeader
from tidemark.gui.widgets.stat_card import StatCard
from tidemark.gui.widgets.table import PillDelegate, TidemarkTable, ToggleDelegate
from tidemark.gui.workers.backup_worker import BackupWorker
from tidemark.store.db import Database
from tidemark.store.repositories import (
    DeviceHasRestoreHistory,
    DeviceRepo,
    RunRepo,
)


def style_menu(menu: QMenu) -> QMenu:
    """Rounded popup: needs a frameless, translucent window to avoid square corners."""
    menu.setWindowFlags(
        menu.windowFlags() | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.NoDropShadowWindowHint
    )
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    return menu


# Fixed column widths (Name and Host share what is left) and their minimums.
_FIXED_WIDTHS = {2: 64, 3: 146, 4: 100, 5: 142, 6: 108, 7: 52}
_MIN_NAME = 170
_MIN_HOST = 130


class DevicesPage(QWidget):
    started_backup = Signal()
    request_backup_all = Signal()

    def __init__(
        self,
        db: Database,
        runner: BackupRunner,
        *,
        tester: BackupRunner | None = None,
        unlocker: Unlocker | None = None,
    ) -> None:
        super().__init__()
        self._db = db
        self._runner = runner
        self._tester = tester if tester is not None else runner
        self._unlocker = unlocker
        # Two independent workers: backup and test. Each has its own guard.
        self._backup_worker: BackupWorker | None = None
        self._test_worker: BackupWorker | None = None
        self._parked_workers: list[BackupWorker] = []
        self._backup_guard: RetryOnce | None = None
        self._test_guard: RetryOnce | None = None
        self._backup_device: Device | None = None
        self._test_device: Device | None = None
        self._backup_busy = False
        self._test_busy = False
        self._port_hidden = True

        self._add_btn = QPushButton("Add device")
        self._add_btn.setObjectName("primary")
        bind_icon(self._add_btn, "plus", "on_accent", 18)
        self._add_btn.clicked.connect(self._on_add)
        header = PageHeader(
            "Devices",
            "The routers and switches Tidemark backs up. Add a device, or "
            "import several at once.",
            [self._add_btn],
        )

        self._total_card = StatCard("Total devices", "in the inventory", "devices")
        self._enabled_card = StatCard("Enabled", "included in Backup all", "play")
        self._failed_card = StatCard("Backup failures", "latest run failed", "alert")
        cards = QHBoxLayout()
        cards.setSpacing(16)
        for c in (self._total_card, self._enabled_card, self._failed_card):
            cards.addWidget(c)

        self._result_notice = Notice("info")
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(lambda: self._result_notice.setVisible(False))

        # Inventory panel: search, import, bulk backup, table or empty state.
        self._search = QLineEdit()
        self._search.setPlaceholderText("Filter by name or host…")
        self._search.setClearButtonEnabled(True)
        self._search.setMinimumWidth(140)
        self._search.setMaximumWidth(320)
        self._search.addAction(
            themed_icon("search", "muted", 16), QLineEdit.ActionPosition.LeadingPosition)
        self._search.setAccessibleName("Filter devices")
        self._search.textChanged.connect(self._on_filter)

        self._import_btn = QPushButton("Import YAML…")
        bind_icon(self._import_btn, "import", "text", 18)
        self._import_btn.clicked.connect(self._on_import)
        self._backup_all_btn = QPushButton("Backup all")
        bind_icon(self._backup_all_btn, "backup", "text", 18)
        self._backup_all_btn.clicked.connect(self.request_backup_all)

        self._count_label = QLabel("Inventory")
        self._count_label.setObjectName("sectionTitle")
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(self._count_label)
        bar.addStretch(1)
        bar.addWidget(self._search)
        bar.addWidget(self._import_btn)
        bar.addWidget(self._backup_all_btn)

        self._table = TidemarkTable()
        self._table.doubleClicked.connect(lambda _i: self._on_edit())
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._on_context_menu)
        self._table.setItemDelegateForColumn(
            DeviceInventoryModel.ENABLED_COL, ToggleDelegate(self._table))
        self._table.setItemDelegateForColumn(6, PillDelegate(self._table))
        self._table.setAccessibleName("Device inventory")

        self._empty = EmptyState("devices")
        self._empty.action_clicked.connect(self._on_add)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._table)
        self._stack.addWidget(self._empty)

        panel = QFrame()
        panel.setObjectName("panel")
        panel_lay = QVBoxLayout(panel)
        panel_lay.setContentsMargins(20, 16, 20, 8)
        panel_lay.setSpacing(12)
        panel_lay.addLayout(bar)
        panel_lay.addWidget(self._stack, 1)

        self._last_runs: dict[int, str] = {}
        self._last_status: dict[int, str] = {}
        self._model = DeviceInventoryModel(DeviceRepo(self._db), self._last_runs)
        self._table.setModel(self._model)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 28)
        layout.setSpacing(24)
        layout.addWidget(header)
        layout.addLayout(cards)
        layout.addWidget(self._result_notice)
        layout.addWidget(panel, 1)

        self.refresh()

    def refresh(self) -> None:
        run_repo = RunRepo(self._db)
        devices = DeviceRepo(self._db).list()
        last: dict[int, str] = {}
        status: dict[int, str] = {}
        for d in devices:
            r = run_repo.latest_for_device(d.id or 0)
            if r is not None:
                last[d.id or 0] = r.started_at_utc.isoformat().replace("T", " ")[:16]
                status[d.id or 0] = r.status.value
        self._last_runs = last
        self._last_status = status
        self._model = DeviceInventoryModel(DeviceRepo(self._db), last, status)
        self._table.setModel(self._model)
        self._table.set_columns({
            0: "stretch", 1: "stretch", **_FIXED_WIDTHS,
        })
        # Port is shown only when some device uses something other than 22.
        self._port_hidden = all(d.port == 22 for d in devices)
        self._fit_columns()
        self._install_row_actions()
        self._update_summary(devices, status)
        self._on_filter(self._search.text())

    def _fit_columns(self) -> None:
        """Drop the least useful columns (port, profile, last backup) when the
        table is too narrow to give Name and Host readable room."""
        width = self._table.viewport().width()
        hidden = {2} if self._port_hidden else set()

        def needed() -> int:
            fixed = sum(w for c, w in _FIXED_WIDTHS.items() if c not in hidden)
            return fixed + _MIN_NAME + _MIN_HOST

        for col in (2, 3, 5):
            if needed() <= width:
                break
            hidden.add(col)
        for col in (2, 3, 5):
            self._table.setColumnHidden(col, col in hidden)

    def resizeEvent(self, event) -> None:  # noqa: N802, ANN001 - Qt override
        super().resizeEvent(event)
        if hasattr(self, "_port_hidden"):
            self._fit_columns()

    def _update_summary(self, devices: list[Device], status: dict[int, str]) -> None:
        failures = sum(1 for d in devices if status.get(d.id or 0) == "failed")
        self._total_card.set_value(str(len(devices)))
        self._enabled_card.set_value(str(sum(1 for d in devices if d.enabled)))
        self._failed_card.set_value(str(failures))
        self._failed_card.set_tone("danger" if failures else None)
        self._failed_card.set_sub(
            "latest run failed" if failures else "no device has a failed latest run")
        self._count_label.setText(
            "Inventory" if not devices else f"Inventory · {len(devices)}")

    # ── per-row action menu ──────────────────────────────────────────────

    def _install_row_actions(self) -> None:
        for row in range(self._model.rowCount()):
            name = self._model.device_at(row).name
            button = QToolButton()
            button.setObjectName("rowAction")
            bind_icon(button, "more", "muted", 20)
            button.setToolTip("Actions")
            button.setAccessibleName(f"Actions for {name}")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = style_menu(QMenu(button))
            menu.aboutToShow.connect(
                lambda r=row, m=menu: self._prepare_menu(m, r))
            button.setMenu(menu)
            cell = QWidget()
            lay = QHBoxLayout(cell)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
            self._table.setIndexWidget(
                self._model.index(row, DeviceInventoryModel.ACTIONS_COL), cell)

    def _prepare_menu(self, menu: QMenu, row: int) -> None:
        """Select the row, then (re)build the menu so every action works on it."""
        self._table.selectRow(row)
        menu.clear()
        device = self._model.device_at(row)
        edit = menu.addAction(themed_icon("edit"), "Edit")
        edit.triggered.connect(self._on_edit)
        test = menu.addAction(themed_icon("pulse"), "Test connection")
        test.setEnabled(not self._test_busy)
        test.triggered.connect(self._on_test)
        backup = menu.addAction(themed_icon("backup"), "Backup now")
        backup.setEnabled(not self._backup_busy)
        backup.triggered.connect(self._on_backup)
        menu.addSeparator()
        toggle = menu.addAction(
            themed_icon("pause" if device.enabled else "play"),
            "Disable" if device.enabled else "Enable")
        toggle.triggered.connect(self._on_toggle_enabled)
        remove = menu.addAction(themed_icon("trash", "danger"), "Remove…")
        remove.triggered.connect(self._on_remove)

    def _on_context_menu(self, pos: QPoint) -> None:
        row = self._table.rowAt(pos.y())
        if row < 0:
            return
        menu = style_menu(QMenu(self))
        self._prepare_menu(menu, row)
        menu.exec(self._table.viewport().mapToGlobal(pos))

    def _on_toggle_enabled(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        row = self._table.selectionModel().selectedRows()[0].row()
        index = self._model.index(row, DeviceInventoryModel.ENABLED_COL)
        new = Qt.CheckState.Unchecked if device.enabled else Qt.CheckState.Checked
        self._model.setData(index, new, Qt.ItemDataRole.CheckStateRole)
        self.refresh()

    def _selected_device(self) -> Device | None:
        sel = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        if not sel:
            return None
        row = sel[0].row()
        try:
            return self._model.device_at(row)
        except IndexError:
            return None

    def _on_filter(self, text: str) -> None:
        text = text.strip().lower()
        shown = 0
        for row in range(self._model.rowCount()):
            d = self._model.device_at(row)
            hidden = bool(text) and (text not in d.name.lower() and text not in d.host.lower())
            self._table.setRowHidden(row, hidden)
            shown += 0 if hidden else 1
        total = self._model.rowCount()
        if total == 0:
            self._empty.set_content(
                "No devices yet",
                "Add your first router or switch, or import a YAML inventory. "
                "Tidemark backs up its configuration over SSH.",
                "Add device",
            )
            self._stack.setCurrentWidget(self._empty)
        elif shown == 0:
            self._empty.set_content(
                "No matching devices", f"Nothing matches \u201c{text}\u201d. Try a shorter name or host.")
            self._stack.setCurrentWidget(self._empty)
        else:
            self._stack.setCurrentWidget(self._table)

    def _on_add(self) -> None:
        dlg = DeviceEditDialog(self._db, None, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def _on_edit(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        dlg = DeviceEditDialog(self._db, device, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def _on_remove(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        if QMessageBox.question(
            self, "Remove device",
            f"Remove {device.name}?\n\n"
            f"Run and snapshot rows for this device will be removed. "
            f"Git history is kept (the snapshots are still in the repo).",
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            DeviceRepo(self._db).delete(device.id or 0)
        except DeviceHasRestoreHistory as exc:
            # The device has restore attempts; deleting would erase the
            # audit trail. Offer the safe alternative.
            answer = QMessageBox.question(
                self, "Device has restore history",
                f"{exc}\n\nDisable {device.name} instead? It will be hidden "
                f"from Backup all but kept in the inventory so the restore "
                f"history stays intact.",
            )
            if answer == QMessageBox.StandardButton.Yes:
                device.enabled = False
                DeviceRepo(self._db).update(device)
                self.refresh()
            return
        self.refresh()

    # ── Backup now: guarded wiring ───────────────────────────────────────

    def _on_backup(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        self._backup_busy = True
        self._backup_device = device
        self._backup_guard = RetryOnce()
        self._attempt_backup()

    def _attempt_backup(self) -> None:
        device = self._backup_device
        if device is None:
            return
        worker = BackupWorker(self._runner, device)
        self._backup_worker = worker
        worker.finished_one.connect(
            guarded(self, worker, self._on_backup_finished_one, attr="_backup_worker")
        )
        worker.failed.connect(
            guarded(self, worker, self._on_backup_failed, attr="_backup_worker")
        )
        worker.locked.connect(
            guarded(self, worker, self._on_backup_locked, attr="_backup_worker")
        )
        worker.done.connect(
            guarded(self, worker, self._on_backup_done, attr="_backup_worker")
        )
        worker.run_one()
        self.started_backup.emit()

    def _on_backup_finished_one(self, result) -> None:  # noqa: ANN001
        self.refresh()
        name = self._backup_device.name if self._backup_device else "Device"
        status = getattr(result, "status", None)
        if status is RunStatus.UNCHANGED:
            self._announce(
                f"{name}: checked, no change since the last backup. "
                "No new snapshot was needed.", "info")
        elif status is RunStatus.SUCCESS:
            self._announce(f"{name}: backed up. A new snapshot was saved.", "success")

    def _announce(self, text: str, kind: str) -> None:
        """Show a result line under the summary cards; it hides itself."""
        self._result_notice.set_kind(kind)
        self._result_notice.setText(text)
        self._result_notice.setVisible(True)
        self._notice_timer.start(10_000)

    def _on_backup_failed(self, msg: str) -> None:
        QMessageBox.warning(self, "Backup failed", msg)

    def _on_backup_locked(self) -> None:
        park_worker(self._backup_worker, self._parked_workers)
        self._backup_worker = None

        guard = self._backup_guard
        if guard is not None and guard.take() and self._unlocker is not None \
                and self._unlocker(self):
            self._attempt_backup()
            return

        self._backup_guard = None
        self._backup_device = None
        self._backup_busy = False
        QMessageBox.warning(
            self, "Backup cancelled",
            "the credential store is locked. Nothing was backed up.",
        )

    def _on_backup_done(self) -> None:
        self._backup_worker = None
        self._backup_guard = None
        self._backup_device = None
        self._backup_busy = False

    # ── Test connection: guarded wiring ──────────────────────────────────

    def _on_test(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        self._test_busy = True
        self._test_device = device
        self._test_guard = RetryOnce()
        self._attempt_test()

    def _attempt_test(self) -> None:
        device = self._test_device
        if device is None:
            return
        worker = BackupWorker(self._tester, device)
        self._test_worker = worker
        worker.finished_one.connect(
            guarded(self, worker, self._on_test_finished, attr="_test_worker")
        )
        worker.failed.connect(
            guarded(self, worker, self._on_test_failed, attr="_test_worker")
        )
        worker.locked.connect(
            guarded(self, worker, self._on_test_locked, attr="_test_worker")
        )
        worker.done.connect(
            guarded(self, worker, self._on_test_done, attr="_test_worker")
        )
        worker.run_one()

    def _on_test_finished(self, result) -> None:  # noqa: ANN001
        device = self._test_device
        name = device.name if device is not None else "device"
        QMessageBox.information(
            self, "Test connection",
            f"Connected to {name}. "
            f"Config length: {len(result.normalised_text or '')} characters.",
        )

    def _on_test_failed(self, msg: str) -> None:
        QMessageBox.warning(self, "Test failed", msg)

    def _on_test_locked(self) -> None:
        park_worker(self._test_worker, self._parked_workers)
        self._test_worker = None

        guard = self._test_guard
        if guard is not None and guard.take() and self._unlocker is not None \
                and self._unlocker(self):
            self._attempt_test()
            return

        self._test_guard = None
        self._test_device = None
        self._test_busy = False
        # Cancelled, not failed: distinct message.
        QMessageBox.warning(
            self, "Test cancelled",
            "the credential store is locked. The device was not contacted.",
        )

    def _on_test_done(self) -> None:
        self._test_worker = None
        self._test_guard = None
        self._test_device = None
        self._test_busy = False

    def _on_import(self) -> None:
        dlg = ImportYamlDialog(self._db, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        self._backup_worker = None
        self._test_worker = None
        super().closeEvent(event)
