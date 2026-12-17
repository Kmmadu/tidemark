"""Devices page: table, add/edit dialog, per-row Backup now, Test connection."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from tidemark.core.engine import BackupRunner
from tidemark.core.models import Device
from tidemark.gui.dialogs.device_edit import DeviceEditDialog
from tidemark.gui.dialogs.import_yaml import ImportYamlDialog
from tidemark.gui.models.device_model import DeviceTableModel
from tidemark.gui.unlock import RetryOnce, Unlocker, guarded, park_worker
from tidemark.gui.workers.backup_worker import BackupWorker
from tidemark.store.db import Database
from tidemark.store.repositories import (
    DeviceHasRestoreHistory,
    DeviceRepo,
    RunRepo,
)


class DevicesPage(QWidget):
    started_backup = Signal()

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

        title = QLabel("Devices")
        title.setObjectName("title")

        self._search = QLineEdit()
        self._search.setPlaceholderText("Filter by name or host…")
        self._search.textChanged.connect(self._on_filter)

        self._add_btn = QPushButton("+ Add device")
        self._add_btn.setObjectName("primary")
        self._add_btn.clicked.connect(self._on_add)
        self._edit_btn = QPushButton("Edit")
        self._edit_btn.clicked.connect(self._on_edit)
        self._remove_btn = QPushButton("Remove")
        self._remove_btn.clicked.connect(self._on_remove)
        self._backup_btn = QPushButton("Backup now")
        self._backup_btn.clicked.connect(self._on_backup)
        self._test_btn = QPushButton("Test connection")
        self._test_btn.clicked.connect(self._on_test)
        self._import_btn = QPushButton("Import YAML…")
        self._import_btn.clicked.connect(self._on_import)

        toolbar = QHBoxLayout()
        toolbar.addWidget(self._add_btn)
        toolbar.addWidget(self._edit_btn)
        toolbar.addWidget(self._remove_btn)
        toolbar.addWidget(self._backup_btn)
        toolbar.addWidget(self._test_btn)
        toolbar.addWidget(self._import_btn)
        toolbar.addStretch(1)
        toolbar.addWidget(self._search, 2)

        self._table = QTableView()
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.doubleClicked.connect(lambda _i: self._on_edit())
        self._table.setAlternatingRowColors(True)
        self._table.horizontalHeader().setStretchLastSection(True)

        self._last_runs: dict[int, str] = {}
        self._model = DeviceTableModel(DeviceRepo(self._db), self._last_runs)
        self._table.setModel(self._model)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.addWidget(title)
        layout.addLayout(toolbar)
        layout.addWidget(self._table, 1)

        self.refresh()

    def refresh(self) -> None:
        run_repo = RunRepo(self._db)
        last: dict[int, str] = {}
        for d in DeviceRepo(self._db).list():
            r = run_repo.latest_for_device(d.id or 0)
            if r is not None:
                last[d.id or 0] = r.started_at_utc.isoformat().replace("T", " ")[:16]
        self._last_runs = last
        self._model = DeviceTableModel(DeviceRepo(self._db), last)
        self._table.setModel(self._model)
        self._on_filter(self._search.text())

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
        for row in range(self._model.rowCount()):
            d = self._model.device_at(row)
            hidden = text and (text not in d.name.lower() and text not in d.host.lower())
            self._table.setRowHidden(row, bool(hidden))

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
        self._backup_btn.setEnabled(False)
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

    def _on_backup_finished_one(self, _result) -> None:  # noqa: ANN001
        self.refresh()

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
        self._backup_btn.setEnabled(True)
        QMessageBox.warning(
            self, "Backup cancelled",
            "the credential store is locked. Nothing was backed up.",
        )

    def _on_backup_done(self) -> None:
        self._backup_worker = None
        self._backup_guard = None
        self._backup_device = None
        self._backup_btn.setEnabled(True)

    # ── Test connection: guarded wiring ──────────────────────────────────

    def _on_test(self) -> None:
        device = self._selected_device()
        if device is None:
            return
        self._test_btn.setEnabled(False)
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
        self._test_btn.setEnabled(True)
        # Cancelled, not failed: distinct message.
        QMessageBox.warning(
            self, "Test cancelled",
            "the credential store is locked. The device was not contacted.",
        )

    def _on_test_done(self) -> None:
        self._test_worker = None
        self._test_guard = None
        self._test_device = None
        self._test_btn.setEnabled(True)

    def _on_import(self) -> None:
        dlg = ImportYamlDialog(self._db, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        self._backup_worker = None
        self._test_worker = None
        super().closeEvent(event)
