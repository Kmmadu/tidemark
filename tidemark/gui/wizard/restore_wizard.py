"""
QWizard for planning and applying a restore.

Pages:
  1. Select snapshot
  2. Plan & risk flags (checkbox per high flag, plus one per unresolved
     unverified attempt)
  3. Options (allow_removals)
  4. Confirm (typed token)
  5. Progress
  6. Result

The plan page refreshes the device's running configuration via a
``BackupWorker`` before calling ``plan_restore``. Next stays disabled until
the refresh finishes and the plan is ready. Errors are shown on the page.

The wizard never applies without a matching token and acknowledgements, and
never saves startup-config without verifying the post-state first
(``apply_restore`` enforces this).

M3.1-4 C2:
- ``RestoreWizard`` accepts a ``CredentialProvider``. ``_start_restore``
  resolves credentials per device via ``resolve_credentials`` when a
  provider is given. When ``provider`` is ``None`` (demo mode, tests) it
  falls back to ``read_credentials``.

M3.1-4d:
- ``_start_restore`` also catches ``CredentialStoreError`` (WrongPassphrase,
  CredentialStoreLocked, CredentialStoreUnavailable) and shows the message
  in the result label instead of crashing the GUI thread. Unlock UX is
  M3.1-4h.

While a restore is running, ``reject()`` and ``closeEvent`` are no-ops and
Back/Cancel are disabled. Killing the process mid-apply is not prevented
by the UI — the recovery path is the pre-restore snapshot plus the
``restore_attempts`` row, which ``sweep_stale()`` reports as ``unverified``
on the next startup. See ``tidemark.core.restore`` for the full flow.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

from tidemark.core.credentials import (
    CredentialNotFound,
    CredentialProvider,
    read_credentials,
    resolve_credentials,
)
from tidemark.core.engine import BackupRunner
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.core.restore import (
    RestoreConfirmationError,
    RestoreError,
    RestoreModeError,
    SnapshotIntegrityError,
    plan_restore,
)
from tidemark.core.restore_risk_ios import Severity
from tidemark.gui.workers.backup_worker import BackupWorker
from tidemark.gui.workers.restore_worker import RestoreWorker
from tidemark.store.credentials import CredentialStoreError
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import SnapshotRepo
from tidemark.store.restore_attempts import RestoreAttemptsRepo

# ── Page: select snapshot ──────────────────────────────────────────────────

class _SnapshotPage(QWizardPage):
    def __init__(self, db: Database, device: Device) -> None:
        super().__init__()
        self._db = db
        self._device = device
        self.setTitle("Select snapshot")
        self.setSubTitle(f"Choose a saved snapshot for {device.name}.")

        self._combo = QComboBox()
        for s in SnapshotRepo(db).list_for_device(device.id or 0, limit=200):
            if s.kind != "normal":
                continue
            self._combo.addItem(
                f"#{s.id} · {s.taken_at_utc.isoformat().replace('T', ' ')[:19]} "
                f"· {s.sha256[:8]}", s.id)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Snapshot:"))
        layout.addWidget(self._combo)

        ua = RestoreAttemptsRepo(db).last_unverified_for_device(device.id or 0)
        if ua is not None:
            warn = QLabel(
                f"Note: a previous restore on this device ended "
                f"{ua.outcome.value} at {ua.started_at_utc.isoformat()}. "
                f"You may want to inspect the device before restoring again.")
            warn.setStyleSheet("color: #b9770e;")
            warn.setWordWrap(True)
            layout.addWidget(warn)

    def selected_snapshot_id(self) -> int | None:
        return self._combo.currentData()


# ── Page: plan & risk flags ────────────────────────────────────────────────

class _PlanPage(QWizardPage):
    def __init__(self, db: Database, paths: Paths, device: Device,
                 runner: BackupRunner, plan_holder: dict) -> None:
        super().__init__()
        self._db = db
        self._paths = paths
        self._device = device
        self._runner = runner
        self._holder = plan_holder
        self._ack: dict[str, QCheckBox] = {}
        self._unverified_ack: dict[int, QCheckBox] = {}
        self._refresh_worker: BackupWorker | None = None
        self._refresh_pending = False
        self.setTitle("Plan & risk flags")
        self.setSubTitle("Review the plan. Tick every high-risk flag to continue.")

        self._details = QPlainTextEdit()
        self._details.setReadOnly(True)
        self._details.setMinimumHeight(160)

        self._checks_container = QVBoxLayout()
        layout = QVBoxLayout(self)
        layout.addWidget(self._details)
        layout.addLayout(self._checks_container)

    def _clear_checks(self) -> None:
        while self._checks_container.count():
            item = self._checks_container.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._ack.clear()
        self._unverified_ack.clear()

    def start_refresh(self) -> None:
        self._clear_checks()
        self._holder.pop("plan", None)
        self._refresh_pending = True
        self._details.setPlainText("Refreshing current configuration…")
        self.completeChanged.emit()

        worker = BackupWorker(self._runner, self._device)
        worker.finished_one.connect(self._on_refresh_finished)
        worker.failed.connect(self._on_refresh_failed)
        worker.done.connect(self._on_refresh_done)
        self._refresh_worker = worker
        worker.run_one()

    def _on_refresh_finished(self, result) -> None:  # noqa: ANN001
        text = getattr(result, "normalised_text", None)
        if not text:
            self._show_error(
                "refresh produced no configuration; take a backup first"
            )
            return

        snap_id = self._holder.get("_snap_id")
        if snap_id is None:
            self._show_error("no snapshot selected")
            return

        profiles = ProfileRegistry(
            user_profiles_dir=self._paths.user_profiles_dir)
        profile = profiles.get(self._device.profile_id)
        allow_removals = bool(self._holder.get("allow_removals", False))
        config_repo = ConfigRepo(self._paths.configs_git_dir)
        try:
            plan = plan_restore(
                self._device, profile, snap_id, self._db, config_repo,
                current_text=text,
                allow_removals=allow_removals,
            )
        except (RestoreModeError, RestoreError, RestoreConfirmationError,
                SnapshotIntegrityError) as exc:
            self._show_error(str(exc))
            return
        self._holder["plan"] = plan
        self._holder["token"] = plan.confirm_token
        self._rebuild_checks(plan)

    def _on_refresh_failed(self, message: str) -> None:
        self._show_error(f"refresh failed: {message}")

    def _on_refresh_done(self) -> None:
        self._refresh_pending = False
        self._refresh_worker = None
        self.completeChanged.emit()

    def _show_error(self, message: str) -> None:
        self._clear_checks()
        self._details.setPlainText(f"Error: {message}")
        self.completeChanged.emit()

    def _rebuild_checks(self, plan) -> None:  # noqa: ANN001
        self._clear_checks()
        self._details.setPlainText(_render_plan(plan))
        for flag in plan.risk_flags:
            if flag.severity is Severity.HIGH:
                cb = QCheckBox(f"{flag.code}: {flag.message}")
                cb.stateChanged.connect(lambda _state: self.completeChanged.emit())
                self._checks_container.addWidget(cb)
                self._ack[flag.code] = cb

        unresolved = RestoreAttemptsRepo(
            self._db
        ).unresolved_unverified_for_device(self._device.id or 0)
        for a in unresolved:
            cb = QCheckBox(
                f"I have inspected {self._device.name} after unverified "
                f"attempt #{a.id} ({a.started_at_utc.isoformat()})"
            )
            cb.stateChanged.connect(lambda _state: self.completeChanged.emit())
            self._checks_container.addWidget(cb)
            self._unverified_ack[a.id] = cb
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802 - Qt override
        if self._refresh_pending:
            return False
        if "plan" not in self._holder:
            return False
        if not all(cb.isChecked() for cb in self._ack.values()):
            return False
        return all(cb.isChecked() for cb in self._unverified_ack.values())

    def acknowledged(self) -> list[str]:
        return [code for code, cb in self._ack.items() if cb.isChecked()]

    def acknowledged_unverified_ids(self) -> list[int]:
        return [aid for aid, cb in self._unverified_ack.items() if cb.isChecked()]


# ── Page: options ──────────────────────────────────────────────────────────

class _OptionsPage(QWizardPage):
    def __init__(self, holder: dict) -> None:
        super().__init__()
        self._holder = holder
        self.setTitle("Options")
        self.setSubTitle("Review restore behaviour.")

        self._allow_removals = QCheckBox(
            "Allow removals (lines in the current config not in the target "
            "will be removed with `no <line>`).")
        self._allow_removals.stateChanged.connect(self._on_change)

        note = QLabel(
            "Reload-in-N safety timer is deferred to a later milestone. "
            "Nothing is saved until the post-restore state has been verified.")
        note.setObjectName("muted")
        note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addWidget(self._allow_removals)
        layout.addWidget(note)

    def _on_change(self) -> None:
        self._holder["allow_removals"] = self._allow_removals.isChecked()
        self.completeChanged.emit()


# ── Page: confirm ──────────────────────────────────────────────────────────

class _ConfirmPage(QWizardPage):
    def __init__(self, holder: dict) -> None:
        super().__init__()
        self._holder = holder
        self.setTitle("Confirm")
        self.setSubTitle("Type the exact token to enable Finish.")

        self._expected_label = QLabel("")
        self._expected_label.setStyleSheet(
            "font-family: monospace; font-weight: 600;")
        self._expected_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)

        self._typed = QLineEdit()
        self._typed.textChanged.connect(lambda _text: self.completeChanged.emit())

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Type this token exactly (case-sensitive):"))
        layout.addWidget(self._expected_label)
        layout.addWidget(self._typed)

    def set_token(self, token: str) -> None:
        self._holder["token"] = token
        self._expected_label.setText(token)
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802 - Qt override
        return self._typed.text() == self._holder.get("token", "\0")


# ── Helpers ────────────────────────────────────────────────────────────────

def _render_plan(plan) -> str:  # noqa: ANN001 - RestorePlan without import cycle
    lines = [
        f"device      : {plan.device.name}",
        f"target      : snapshot #{plan.target_snapshot.id} "
        f"({plan.target_snapshot.taken_at_utc.isoformat()})",
        f"target sha  : {plan.target_sha256[:12]}…",
        f"current sha : {plan.current_sha256[:12]}…",
        f"plan hash   : {plan.plan_hash[:16]}…",
        f"status      : {plan.status}",
    ]
    if plan.status == "no_changes":
        lines.append("No changes are needed; Finish will close the wizard.")
    if plan.lines_skipped:
        lines.append(f"skipped non-replayable lines: {len(plan.lines_skipped)}")
    if plan.needs_manual_review:
        lines.append(f"lines needing manual review: {len(plan.needs_manual_review)}")
    return "\n".join(lines)


# ── Wizard ─────────────────────────────────────────────────────────────────

class RestoreWizard(QWizard):
    def __init__(
        self,
        db: Database,
        paths: Paths,
        device: Device,
        runner: BackupRunner,
        *,
        provider: CredentialProvider | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._paths = paths
        self._device = device
        self._runner = runner
        self._provider = provider
        self._holder: dict = {}
        self._restore_worker: RestoreWorker | None = None
        self._restore_running: bool = False

        self.setWindowTitle(f"Restore — {device.name}")
        self.resize(760, 560)
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)

        self._snapshot_page = _SnapshotPage(db, device)
        self._plan_page = _PlanPage(db, paths, device, runner, self._holder)
        self._options_page = _OptionsPage(self._holder)
        self._confirm_page = _ConfirmPage(self._holder)

        self._progress_page = QWizardPage()
        self._progress_page.setTitle("Progress")
        self._progress_label = QLabel("Preparing…")
        QVBoxLayout(self._progress_page).addWidget(self._progress_label)

        self._result_page = QWizardPage()
        self._result_page.setTitle("Result")
        self._result_label = QLabel("")
        self._result_label.setWordWrap(True)
        QVBoxLayout(self._result_page).addWidget(self._result_label)

        self.addPage(self._snapshot_page)
        self.addPage(self._plan_page)
        self.addPage(self._options_page)
        self.addPage(self._confirm_page)
        self.addPage(self._progress_page)
        self.addPage(self._result_page)

        self.currentIdChanged.connect(self._on_page_changed)

    def reject(self) -> None:  # noqa: D401 - Qt override
        if self._restore_running:
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        if self._restore_running:
            event.ignore()
            return
        super().closeEvent(event)

    def _on_page_changed(self, page_id: int) -> None:
        current = self.page(page_id)
        if current is self._plan_page:
            self._holder["_snap_id"] = self._snapshot_page.selected_snapshot_id()
            self._plan_page.start_refresh()
        elif current is self._options_page:
            self._rebuild_plan_after_removals_change()
        elif current is self._confirm_page:
            self._rebuild_plan_after_removals_change()
        elif current is self._progress_page:
            self._start_restore()

    def _rebuild_plan_after_removals_change(self) -> None:
        text = self._last_refreshed_text()
        if text is None:
            return
        snap_id = self._holder.get("_snap_id")
        if snap_id is None:
            return
        profiles = ProfileRegistry(
            user_profiles_dir=self._paths.user_profiles_dir)
        profile = profiles.get(self._device.profile_id)
        allow_removals = bool(self._holder.get("allow_removals", False))
        config_repo = ConfigRepo(self._paths.configs_git_dir)
        try:
            plan = plan_restore(
                self._device, profile, snap_id, self._db, config_repo,
                current_text=text,
                allow_removals=allow_removals,
            )
        except (RestoreModeError, RestoreError, RestoreConfirmationError,
                SnapshotIntegrityError):
            return
        self._holder["plan"] = plan
        self._holder["token"] = plan.confirm_token
        self._confirm_page.set_token(plan.confirm_token)

    def _last_refreshed_text(self) -> str | None:
        plan = self._holder.get("plan")
        if plan is None:
            return None
        return plan.current_text

    def _start_restore(self) -> None:
        plan = self._holder.get("plan")
        if plan is None:
            self._result_label.setText("No plan to apply.")
            return
        if plan.status == "no_changes":
            self._result_label.setText(
                "No changes needed. Nothing was sent to the device.")
            return

        if getattr(plan.device, "custom_command", None) == "DEMO":
            self._result_label.setText(
                "Demo mode: the restore plan was computed but no SSH was sent.")
            return

        typed_token = self._confirm_page._typed.text()
        acknowledged = self._plan_page.acknowledged()
        acknowledged_unverified = self._plan_page.acknowledged_unverified_ids()

        # Resolve credentials: via the provider when one is available
        # (production), else via read_credentials() as a last resort
        # (demo mode and tests that pass provider=None).
        if self._provider is not None:
            try:
                credentials = resolve_credentials(self._device, self._provider)
            except CredentialNotFound as exc:
                self._result_label.setText(str(exc))
                return
            except CredentialStoreError as exc:
                # WrongPassphrase, CredentialStoreLocked, CredentialStoreUnavailable,
                # or any other store-side failure. Show it on the result label;
                # do not crash the GUI thread. Unlock UX is M3.1-4h.
                self._result_label.setText(str(exc))
                return
        else:
            credentials = read_credentials(prompt_device=self._device.name)

        config_repo = ConfigRepo(self._paths.configs_git_dir)

        worker = RestoreWorker(
            plan, typed_token, acknowledged, credentials,
            self._db, config_repo,
            state_dir=self._paths.state_dir,
            acknowledge_unverified_ids=acknowledged_unverified,
        )
        worker.progress.connect(self._on_worker_progress)
        worker.finished.connect(self._on_worker_finished)
        worker.failed.connect(self._on_worker_failed)
        worker.done.connect(self._on_worker_done)

        self._restore_worker = worker
        self._restore_running = True
        self._disable_navigation()

        worker.start()

    def _on_worker_progress(self, msg: str) -> None:
        self._progress_label.setText(msg)

    def _on_worker_finished(self, outcome) -> None:  # noqa: ANN001
        self._result_label.setText(f"Restore finished: {outcome.value}")

    def _on_worker_failed(self, message: str) -> None:
        if "could not fetch live configuration" in message:
            self._result_label.setText(
                f"Restore could not read {self._device.name}'s running "
                f"configuration: {message}. Check connectivity and the "
                f"credentials, then retry. Nothing was sent to the device."
            )
        elif "device rejected command" in message:
            self._result_label.setText(
                f"Restore stopped: the device rejected a command. {message}. "
                f"The device may be in a partial state — inspect it and, if "
                f"needed, use `tidemark restore resolve <attempt_id>`."
            )
        else:
            self._result_label.setText(
                f"Restore ended: {message}. If the device is unreachable, "
                f"reload it to roll back to the pre-restore startup-config."
            )

    def _on_worker_done(self) -> None:
        self._restore_running = False
        self._restore_worker = None
        self._enable_navigation()

    def _disable_navigation(self) -> None:
        self.setOption(QWizard.WizardOption.NoBackButtonOnLastPage, True)
        back = self.button(QWizard.WizardButton.BackButton)
        cancel = self.button(QWizard.WizardButton.CancelButton)
        if back is not None:
            back.setEnabled(False)
        if cancel is not None:
            cancel.setEnabled(False)

    def _enable_navigation(self) -> None:
        back = self.button(QWizard.WizardButton.BackButton)
        cancel = self.button(QWizard.WizardButton.CancelButton)
        if back is not None:
            back.setEnabled(True)
        if cancel is not None:
            cancel.setEnabled(True)
