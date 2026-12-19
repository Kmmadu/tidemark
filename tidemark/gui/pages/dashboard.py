"""Dashboard page: backup health, recent activity and a device overview."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from tidemark.core.engine import BackupRunner
from tidemark.daemon import schedule
from tidemark.gui.icons import bind_icon
from tidemark.gui.models.run_model import RunTableModel
from tidemark.gui.unlock import RetryOnce, Unlocker, guarded, park_worker
from tidemark.gui.widgets.badge import Badge, ElidedLabel, Notice, run_status_pill
from tidemark.gui.widgets.health_bar import HealthBar
from tidemark.gui.widgets.page_header import EmptyState, PageHeader
from tidemark.gui.widgets.stat_card import StatCard
from tidemark.gui.widgets.table import PillDelegate, TidemarkTable
from tidemark.gui.workers.backup_worker import BackupWorker
from tidemark.store.db import Database
from tidemark.store.repositories import DeviceRepo, RunRepo, SettingsRepo

OVERVIEW_LIMIT = 6


class DashboardPage(QWidget):
    request_navigate = Signal(str)
    started_backup = Signal()

    def __init__(
        self,
        db: Database,
        runner: BackupRunner,
        *,
        unlocker: Unlocker | None = None,
    ) -> None:
        super().__init__()
        self._db = db
        self._runner = runner
        self._unlocker = unlocker
        # ``self._worker`` is the identity guard for ``guarded``: any signal
        # from a different worker object is dropped. Set before wiring,
        # cleared on terminal events and in closeEvent.
        self._worker: BackupWorker | None = None
        self._parked_workers: list[BackupWorker] = []
        self._retry_guard: RetryOnce | None = None

        # Banner: scheduler status. Rewritten on every refresh; a backup
        # failure must not go here, because refresh() would erase it.
        self._banner = Notice("info")
        # Error label: the last backup failure or locked-cancel. Separate
        # from the banner so refresh() does not overwrite it (F11). Cleared
        # on the next worker done and on the next finished_all.
        self._error_label = Notice("danger")

        self._backup_all = QPushButton("Backup all now")
        self._backup_all.setObjectName("primary")
        bind_icon(self._backup_all, "backup", "on_accent", 18)
        self._backup_all.clicked.connect(self._on_backup_all)
        header = PageHeader(
            "Dashboard",
            "Backup health and recent activity at a glance.",
            [self._backup_all],
        )

        self._devices_card = StatCard("Devices", "in the inventory", "devices")
        self._backups_card = StatCard("Snapshots", "stored in git", "archive")
        self._last_card = StatCard("Last backup", "latest run", "clock")
        self._health_card = StatCard("Backup health", "no devices yet", "shield")
        cards = QHBoxLayout()
        cards.setSpacing(16)
        for c in (self._devices_card, self._backups_card, self._last_card, self._health_card):
            cards.addWidget(c)

        self._health_bar = HealthBar()

        # Recent activity
        self._recent = TidemarkTable()
        self._recent.setAccessibleName("Recent backup runs")
        self._recent.setItemDelegateForColumn(2, PillDelegate(self._recent))
        self._recent_model = RunTableModel([])
        self._recent.setModel(self._recent_model)
        self._recent_empty = EmptyState("history")
        self._recent_empty.action_clicked.connect(lambda: self.request_navigate.emit("devices"))
        self._recent_stack = QStackedWidget()
        self._recent_stack.addWidget(self._recent)
        self._recent_stack.addWidget(self._recent_empty)
        activity = self._panel("Recent activity", self._recent_stack)

        # Device overview
        self._overview = QVBoxLayout()
        self._overview.setSpacing(0)
        self._overview_holder = QWidget()
        holder_lay = QVBoxLayout(self._overview_holder)
        holder_lay.setContentsMargins(0, 0, 0, 0)
        holder_lay.setSpacing(12)
        holder_lay.addWidget(self._health_bar)
        holder_lay.addLayout(self._overview)
        holder_lay.addStretch(1)
        overview = self._panel("Devices", self._overview_holder)

        row = QHBoxLayout()
        row.setSpacing(16)
        row.addWidget(activity, 5)
        row.addWidget(overview, 3)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 28)
        layout.setSpacing(24)
        layout.addWidget(header)
        layout.addWidget(self._banner)
        layout.addWidget(self._error_label)
        layout.addLayout(cards)
        layout.addLayout(row, 1)

        self.refresh()

    @staticmethod
    def _panel(title: str, body: QWidget) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        label = QLabel(title)
        label.setObjectName("sectionTitle")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(20, 16, 20, 12)
        lay.setSpacing(12)
        lay.addWidget(label)
        lay.addWidget(body, 1)
        return panel

    def refresh(self) -> None:
        devices = DeviceRepo(self._db).list()
        run_repo = RunRepo(self._db)
        self._devices_card.set_value(str(len(devices)))

        self._backups_card.set_value(str(self._count_snapshots()))
        latest = self._latest_run_overall()
        if latest is None:
            self._last_card.set_value("Never")
            self._last_card.set_sub("no backups have run yet")
        else:
            when, _status = latest
            day, _, clock = when.replace(" ", "T").partition("T")
            self._last_card.set_value(day)
            self._last_card.set_sub(f"at {clock[:5]} UTC · latest run")

        runs_with_names: list = []
        status: dict[int, str | None] = {}
        for dev in devices:
            runs = run_repo.list_for_device(dev.id or 0, limit=5)
            status[dev.id or 0] = runs[0].status.value if runs else None
            for r in runs:
                runs_with_names.append((dev.name, r))
        runs_with_names.sort(key=lambda pair: pair[1].id or 0, reverse=True)
        self._recent_model = RunTableModel(runs_with_names[:20])
        self._recent.setModel(self._recent_model)
        self._recent.set_columns({0: 150, 1: 176, 2: 116, 4: "stretch"})
        self._recent.setColumnHidden(3, True)
        self._update_recent_empty(devices, runs_with_names)

        self._update_health(devices, status)
        self._update_overview(devices, status)

        daemon_status = SettingsRepo(self._db).get("daemon.status") or "not running"
        when = schedule.read_time()
        if when is not None:
            nxt = schedule.next_occurrence(when)
            self._banner.setText(
                f"Automatic backups are on: every day at {when}. "
                f"Next backup {nxt:%a %d %b at %H:%M}."
            )
            self._banner.setVisible(True)
        elif daemon_status == "not running":
            self._banner.setText(
                "Backups run when you start them. You can turn on daily "
                "backups in Settings."
            )
            self._banner.setVisible(True)
        else:
            self._banner.setVisible(False)

    def _update_recent_empty(self, devices: list, runs: list) -> None:
        if runs:
            self._recent_stack.setCurrentWidget(self._recent)
        elif devices:
            self._recent_empty.set_content(
                "No backups yet",
                "Run your first backup to see activity here.",
            )
            self._recent_stack.setCurrentWidget(self._recent_empty)
        else:
            self._recent_empty.set_content(
                "No devices yet",
                "Add a device first, then back it up from here.",
                "Go to Devices",
            )
            self._recent_stack.setCurrentWidget(self._recent_empty)

    def _update_health(self, devices: list, status: dict[int, str | None]) -> None:
        ok = sum(1 for d in devices if status.get(d.id or 0) in ("success", "unchanged"))
        failed = sum(1 for d in devices if status.get(d.id or 0) == "failed")
        never = len(devices) - ok - failed
        self._health_bar.set_counts(ok, failed, never)
        if not devices:
            value, tone, sub = "—", None, "no devices yet"
        elif failed:
            value, tone = "Needs attention", "danger"
            sub = f"{failed} failed · {ok} ok · {never} not run"
        elif never:
            value, tone = "Incomplete", "warning"
            sub = f"{ok} ok · {never} not run yet"
        else:
            noun = "device" if ok == 1 else "devices"
            value, tone, sub = "Healthy", "success", f"all {ok} {noun} backed up"
        self._health_card.set_value(value)
        self._health_card.set_tone(tone)
        self._health_card.set_sub(sub)

    def _update_overview(self, devices: list, status: dict[int, str | None]) -> None:
        while self._overview.count():
            item = self._overview.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)  # leave the layout at once, no ghost row
                widget.deleteLater()
        self._health_bar.setVisible(bool(devices))
        if not devices:
            hint = QLabel("Devices you add will appear here with their latest result.")
            hint.setObjectName("muted")
            hint.setWordWrap(True)
            self._overview.addWidget(hint)
            return
        for dev in devices[:OVERVIEW_LIMIT]:
            self._overview.addWidget(self._overview_row(dev, status.get(dev.id or 0)))
        extra = len(devices) - OVERVIEW_LIMIT
        if extra > 0:
            more = QLabel(f"+ {extra} more on the Devices page")
            more.setObjectName("muted")
            self._overview.addWidget(more)

    @staticmethod
    def _overview_row(dev, last_status: str | None) -> QWidget:  # noqa: ANN001
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 8, 0, 8)
        lay.setSpacing(12)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(ElidedLabel(dev.name))
        names.addWidget(ElidedLabel(dev.host, "muted"))
        lay.addLayout(names, 1)
        pill = ("Paused", "neutral") if not dev.enabled else run_status_pill(last_status)
        lay.addWidget(Badge(*pill), 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _count_snapshots(self) -> int:
        row = self._db.conn.execute(
            "SELECT COUNT(*) AS c FROM snapshots WHERE kind = 'normal'").fetchone()
        return int(row["c"])

    def _latest_run_overall(self) -> tuple[str, str] | None:
        row = self._db.conn.execute(
            "SELECT started_at_utc, status FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return (row["started_at_utc"], row["status"])

    # ── Backup all: guarded worker wiring ────────────────────────────────

    def _on_backup_all(self) -> None:
        self._backup_all.setEnabled(False)
        self._error_label.setVisible(False)
        self._retry_guard = RetryOnce()
        self._attempt_backup_all()

    def _attempt_backup_all(self) -> None:
        worker = BackupWorker(self._runner)
        self._worker = worker

        worker.done.connect(guarded(self, worker, self._on_worker_done))
        worker.finished_all.connect(guarded(self, worker, self._on_worker_finished_all))
        worker.failed.connect(guarded(self, worker, self._on_worker_failed))
        worker.locked.connect(guarded(self, worker, self._on_worker_locked))
        worker.run_all()

    def _on_worker_finished_all(self, _results) -> None:  # noqa: ANN001
        self._error_label.setVisible(False)
        self.refresh()

    def _on_worker_failed(self, msg: str) -> None:
        # Failure goes on the error label, not the banner. refresh() would
        # overwrite the banner with the daemon status.
        self._error_label.setText(msg)
        self._error_label.setVisible(True)

    def _on_worker_locked(self) -> None:
        park_worker(self._worker, self._parked_workers)
        self._worker = None

        guard = self._retry_guard
        if guard is not None and guard.take() and self._unlocker is not None \
                and self._unlocker(self):
            self._attempt_backup_all()
            return

        self._retry_guard = None
        self._backup_all.setEnabled(True)
        self._error_label.setText("the credential store is locked")
        self._error_label.setVisible(True)

    def _on_worker_done(self) -> None:
        self._worker = None
        self._retry_guard = None
        self._backup_all.setEnabled(True)
        self.refresh()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        self._worker = None
        super().closeEvent(event)
