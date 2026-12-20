"""History page: searchable snapshot list, config viewer, diff viewer, restore."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from tidemark.core.credentials import CredentialProvider
from tidemark.core.engine import BackupRunner
from tidemark.core.redact import redact_lines
from tidemark.gui.icons import bind_icon, themed_icon
from tidemark.gui.models.snapshot_model import SnapshotTableModel
from tidemark.gui.theme import notifier
from tidemark.gui.unlock import Unlocker
from tidemark.gui.widgets.badge import snapshot_pills
from tidemark.gui.widgets.config_viewer import ConfigViewer
from tidemark.gui.widgets.diff_viewer import DiffViewer
from tidemark.gui.widgets.page_header import EmptyState, PageHeader
from tidemark.gui.widgets.table import PillDelegate, TidemarkTable
from tidemark.gui.wizard.restore_wizard import RestoreWizard
from tidemark.store import export as export_mod
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo, SnapshotRepo


class HistoryPage(QWidget):
    request_navigate = Signal(str)

    def __init__(
        self,
        db: Database,
        paths: Paths,
        runner: BackupRunner,
        *,
        provider: CredentialProvider | None = None,
        unlocker: Unlocker | None = None,
        demo: bool = False,
    ) -> None:
        super().__init__()
        self._db = db
        self._paths = paths
        self._runner = runner
        self._provider = provider
        self._unlocker = unlocker
        self._demo = demo
        self._config_repo = ConfigRepo(paths.configs_git_dir)

        self._restore_btn = QPushButton("Restore snapshot…")
        self._restore_btn.setObjectName("primary")
        bind_icon(self._restore_btn, "restore", "on_accent", 18)
        self._restore_btn.clicked.connect(self._on_restore)
        self._export_btn = QPushButton("Export snapshot…")
        bind_icon(self._export_btn, "export", "text", 18)
        self._export_btn.clicked.connect(self._on_export)
        header = PageHeader(
            "History",
            "Browse saved configurations, compare changes, export or restore a snapshot.",
            [self._export_btn, self._restore_btn],
        )

        self._device_combo = QComboBox()
        self._device_combo.setAccessibleName("Device")
        self._device_combo.setMinimumWidth(240)
        self._device_combo.setMaximumWidth(420)
        self._device_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._device_combo.setMinimumContentsLength(20)
        self._device_combo.currentIndexChanged.connect(self._on_device_changed)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search snapshots by id, date or hash…")
        self._search.setClearButtonEnabled(True)
        self._search.setAccessibleName("Search snapshots")
        self._search.addAction(
            themed_icon("search", "muted", 16), QLineEdit.ActionPosition.LeadingPosition)
        self._search.textChanged.connect(self._on_filter)

        self._diff_prev_btn = QPushButton("Diff with previous")
        self._diff_prev_btn.clicked.connect(self._on_diff_prev)

        bar = QHBoxLayout()
        bar.setSpacing(12)
        bar.addWidget(self._device_combo)
        bar.addWidget(self._search, 1)
        bar.addWidget(self._diff_prev_btn)

        self._snapshot_model = SnapshotTableModel([])
        self._snapshot_table = TidemarkTable()
        self._snapshot_table.setAccessibleName("Snapshots")
        self._snapshot_table.setModel(self._snapshot_model)
        self._snapshot_table.setItemDelegateForColumn(3, PillDelegate(self._snapshot_table))
        self._snapshot_table.set_columns({0: 64, 1: 190, 2: 150, 3: "stretch", 4: 90})
        self._snapshot_table.selectionModel().selectionChanged.connect(
            lambda *_: self._on_snapshot_selected())

        self._snap_empty = EmptyState("archive")
        self._snap_stack = QStackedWidget()
        self._snap_stack.addWidget(self._snapshot_table)
        self._snap_stack.addWidget(self._snap_empty)

        self._config_viewer = ConfigViewer()
        self._diff_viewer = DiffViewer()
        self._diff_viewer.refresh_colours()
        notifier().changed.connect(self._diff_viewer.refresh_colours)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._config_viewer, "Config")
        self._tabs.addTab(self._diff_viewer, "Diff")

        self._snap_title = QLabel("Snapshots")
        self._snap_title.setObjectName("sectionTitle")
        left = self._panel(self._snap_title, self._snap_stack)
        right = self._panel(None, self._tabs)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([300, 330])
        left.setMinimumHeight(190)
        right.setMinimumHeight(220)

        self._no_devices = EmptyState("devices")
        self._no_devices.set_content(
            "No devices yet",
            "History fills in once a device has been backed up. Add a device to begin.",
            "Go to Devices",
        )
        self._no_devices.action_clicked.connect(lambda: self.request_navigate.emit("devices"))

        content = QWidget()
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(16)
        content_lay.addLayout(bar)
        content_lay.addWidget(splitter, 1)
        self._body = QStackedWidget()
        self._body.addWidget(content)
        self._body.addWidget(self._no_devices)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 28)
        layout.setSpacing(24)
        layout.addWidget(header)
        layout.addWidget(self._body, 1)

        self.refresh()

    @staticmethod
    def _panel(title: QLabel | None, body: QWidget) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(20, 16, 20, 12)
        lay.setSpacing(12)
        if title is not None:
            lay.addWidget(title)
        lay.addWidget(body, 1)
        return panel

    def refresh(self) -> None:
        current = self._device_combo.currentData()
        self._device_combo.blockSignals(True)
        self._device_combo.clear()
        devices = DeviceRepo(self._db).list()
        for d in devices:
            self._device_combo.addItem(f"{d.name} ({d.host})", d.id)
            self._device_combo.setItemData(
                self._device_combo.count() - 1, f"{d.name} ({d.host})",
                Qt.ItemDataRole.ToolTipRole)
        self._device_combo.blockSignals(False)
        if current is not None:
            for i in range(self._device_combo.count()):
                if self._device_combo.itemData(i) == current:
                    self._device_combo.setCurrentIndex(i)
                    break
        self._body.setCurrentIndex(0 if devices else 1)
        self._on_device_changed()
        self._sync_actions()

    def _on_filter(self, text: str) -> None:
        text = text.strip().lower()
        shown = 0
        for row in range(self._snapshot_model.rowCount()):
            snap = self._snapshot_model.snapshot_at(row)
            haystack = " ".join((
                str(snap.id), snap.taken_at_utc.isoformat().replace("T", " "),
                snap.sha256, snap.kind, snap.kind.replace("_", " "),
                *(label.lower() for label, _k in snapshot_pills(snap.kind, snap.is_redacted)),
            )).lower()
            hidden = bool(text) and text not in haystack
            self._snapshot_table.setRowHidden(row, hidden)
            shown += 0 if hidden else 1
        self._update_snapshot_stack(shown, text)

    def _update_snapshot_stack(self, shown: int, text: str = "") -> None:
        total = self._snapshot_model.rowCount()
        if total == 0:
            self._snap_empty.set_content(
                "No snapshots yet",
                "This device has not been backed up, or its config has not "
                "changed since the first run.",
            )
            self._snap_stack.setCurrentWidget(self._snap_empty)
        elif shown == 0:
            self._snap_empty.set_content(
                "No matching snapshots", f"Nothing matches \u201c{text}\u201d.")
            self._snap_stack.setCurrentWidget(self._snap_empty)
        else:
            self._snap_stack.setCurrentWidget(self._snapshot_table)
        self._snap_title.setText("Snapshots" if not total else f"Snapshots · {total}")

    def _on_device_changed(self) -> None:
        device_id = self._device_combo.currentData()
        if device_id is None:
            self._snapshot_model.set_snapshots([])
            self._update_snapshot_stack(0)
            self._config_viewer.set_text("")
            self._diff_viewer.set_diff("", "")
            return
        snaps = SnapshotRepo(self._db).list_for_device(int(device_id), limit=200)
        self._snapshot_model.set_snapshots(snaps)
        self._on_filter(self._search.text())
        if snaps:
            self._snapshot_table.selectRow(0)
        else:
            self._config_viewer.set_text("")
            self._diff_viewer.set_diff("", "")

    def _selected_snapshot(self):
        sel = self._snapshot_table.selectionModel().selectedRows() \
            if self._snapshot_table.selectionModel() else []
        if not sel:
            return None
        row = sel[0].row()
        try:
            return self._snapshot_model.snapshot_at(row)
        except IndexError:
            return None

    def _read_snapshot(self, snap) -> str:  # noqa: ANN001
        return export_mod.read_snapshot_text(self._db, self._config_repo, snap)

    def _previous_snapshot_of(self, snap):  # noqa: ANN001, ANN201
        snaps = SnapshotRepo(self._db).list_for_device(snap.device_id, limit=200)
        idx = next((i for i, s in enumerate(snaps) if s.id == snap.id), None)
        if idx is None or idx + 1 >= len(snaps):
            return None
        return snaps[idx + 1]

    def _sync_actions(self) -> None:
        has = self._selected_snapshot() is not None
        self._restore_btn.setEnabled(has)
        self._export_btn.setEnabled(has)
        self._diff_prev_btn.setEnabled(has)

    def _on_snapshot_selected(self) -> None:
        self._sync_actions()
        snap = self._selected_snapshot()
        if snap is None:
            self._config_viewer.set_text("")
            self._diff_viewer.set_diff("", "")
            return

        current_text = self._read_snapshot(snap)
        self._config_viewer.set_text(
            "\n".join(redact_lines(current_text.splitlines()))
        )

        previous = self._previous_snapshot_of(snap)
        if previous is None:
            self._diff_viewer.set_diff("", "")
            return

        old_text = self._read_snapshot(previous)
        self._diff_viewer.set_diff(
            "\n".join(redact_lines(old_text.splitlines())),
            "\n".join(redact_lines(current_text.splitlines())),
        )

    def _on_diff_prev(self) -> None:
        self._on_snapshot_selected()
        self._tabs.setCurrentWidget(self._diff_viewer)

    def _on_export(self) -> None:
        snap = self._selected_snapshot()
        if snap is None:
            return
        device = DeviceRepo(self._db).get_by_id(snap.device_id)
        if device is None:
            return
        allow_redacted = False
        if snap.is_redacted:
            answer = QMessageBox.question(
                self, "Export a redacted snapshot?",
                "This snapshot was saved with secrets removed. The file will contain "
                "markers instead of passwords, so it cannot rebuild a device.\n\n"
                "Export it anyway, for reference?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            allow_redacted = True
        name = export_mod.suggested_filename(device.name, snap, device.profile_id)
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "Export snapshot", str(Path.home() / name))
        if not chosen:
            return
        try:
            out = export_mod.export_snapshot(
                self._db, self._config_repo, snap, Path(chosen),
                allow_redacted=allow_redacted, overwrite=True,
            )
        except (export_mod.ExportError, OSError) as exc:
            QMessageBox.warning(self, "Could not export", str(exc))
            return
        note = export_mod.load_hint(device.profile_id).replace("<name>", out.name)
        QMessageBox.information(
            self, "Snapshot exported",
            f"Saved to {out}\n\n"
            + (note + "\n\n" if note else "")
            + "The file can contain secrets. It is readable only by you; keep it private.",
        )

    def _on_restore(self) -> None:
        snap = self._selected_snapshot()
        if snap is None:
            return
        device = DeviceRepo(self._db).get_by_id(snap.device_id)
        if device is None:
            return
        wizard = RestoreWizard(
            self._db, self._paths, device, self._runner,
            provider=self._provider, unlocker=self._unlocker,
            demo=self._demo, parent=self,
        )
        wizard.exec()
        self.refresh()
