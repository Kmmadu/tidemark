"""Redesigned pages: summary cards, row actions, empty states, search, badges.

Behaviour is checked through the page objects and the real store layer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QMenu, QToolButton  # noqa: E402

from tidemark.core.models import BackupRun, Device, RunStatus, Snapshot  # noqa: E402
from tidemark.gui.models.roles import PILLS_ROLE  # noqa: E402
from tidemark.gui.pages.dashboard import DashboardPage  # noqa: E402
from tidemark.gui.pages.devices import DevicesPage  # noqa: E402
from tidemark.gui.pages.history import HistoryPage  # noqa: E402
from tidemark.gui.pages.settings import SettingsPage  # noqa: E402
from tidemark.store.db import Database, migrate  # noqa: E402
from tidemark.store.paths import Paths  # noqa: E402
from tidemark.store.repositories import DeviceRepo, RunRepo, SnapshotRepo  # noqa: E402


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "t.db")
    migrate(database)
    return database


def _device(db: Database, name: str, *, enabled: bool = True, port: int = 22) -> Device:
    return DeviceRepo(db).add(Device(
        name=name, host=f"{name}.lab", port=port, profile_id="cisco_ios",
        credential_ref="default", enabled=enabled,
    ))


def _run(db: Database, device: Device, status: RunStatus, error: str | None = None) -> None:
    now = datetime.now(UTC)
    RunRepo(db).add(BackupRun(
        device_id=device.id or 0, started_at_utc=now, finished_at_utc=now,
        status=status, error=error,
    ))


def _paths(tmp_path: Path) -> Paths:
    paths = Paths(
        config_dir=tmp_path / "cfg", data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    return paths


def _devices_page(db: Database, qtbot, *, show: bool = True) -> DevicesPage:
    page = DevicesPage(db, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    if show:  # column fitting depends on the real viewport width
        page.resize(1180, 700)
        page.show()
        qtbot.waitExposed(page)
    page.refresh()
    return page


# ── Devices ──────────────────────────────────────────────────────────────────

def test_summary_cards_count_total_enabled_and_failures(db, qtbot) -> None:
    a = _device(db, "a")
    b = _device(db, "b", enabled=False)
    _device(db, "c")
    _run(db, a, RunStatus.FAILED, "boom")
    _run(db, b, RunStatus.SUCCESS)
    page = _devices_page(db, qtbot)
    assert page._total_card.value_text() == "3"  # noqa: SLF001
    assert page._enabled_card.value_text() == "2"  # noqa: SLF001
    assert page._failed_card.value_text() == "1"  # noqa: SLF001


def test_only_the_latest_run_counts_as_a_failure(db, qtbot) -> None:
    a = _device(db, "a")
    _run(db, a, RunStatus.FAILED, "boom")
    _run(db, a, RunStatus.SUCCESS)
    page = _devices_page(db, qtbot)
    assert page._failed_card.value_text() == "0"  # noqa: SLF001


def test_no_devices_shows_the_empty_state_with_add_action(db, qtbot) -> None:
    page = _devices_page(db, qtbot)
    assert page._stack.currentWidget() is page._empty  # noqa: SLF001
    assert page._empty.action_button().text() == "Add device"  # noqa: SLF001


def test_filter_with_no_match_shows_empty_state_then_recovers(db, qtbot) -> None:
    _device(db, "core")
    page = _devices_page(db, qtbot)
    assert page._stack.currentWidget() is page._table  # noqa: SLF001
    page._search.setText("zzz")  # noqa: SLF001
    assert page._stack.currentWidget() is page._empty  # noqa: SLF001
    page._search.setText("")  # noqa: SLF001
    assert page._stack.currentWidget() is page._table  # noqa: SLF001


def test_port_column_only_shows_when_a_device_uses_a_custom_port(db, qtbot) -> None:
    _device(db, "a")
    page = _devices_page(db, qtbot)
    assert page._table.isColumnHidden(2)  # noqa: SLF001
    _device(db, "b", port=2222)
    page.refresh()
    assert not page._table.isColumnHidden(2)  # noqa: SLF001


def _prepared_menu(page: DevicesPage, row: int) -> QMenu:
    menu = QMenu(page)  # parented: a bare QMenu would take its actions with it
    page._prepare_menu(menu, row)  # noqa: SLF001
    return menu


def test_row_menu_offers_the_documented_actions(db, qtbot) -> None:
    _device(db, "a")
    page = _devices_page(db, qtbot)
    labels = [a.text() for a in _prepared_menu(page, 0).actions() if not a.isSeparator()]
    assert labels == ["Edit", "Test connection", "Backup now", "Disable", "Remove…"]


def test_row_menu_selects_its_own_row_and_acts_on_it(db, qtbot, monkeypatch) -> None:
    _device(db, "first")
    _device(db, "second")
    page = _devices_page(db, qtbot)
    called: list[str] = []
    monkeypatch.setattr(
        page, "_on_edit",
        lambda: called.append(page._selected_device().name),  # noqa: SLF001
    )
    menu = _prepared_menu(page, 1)
    next(a for a in menu.actions() if a.text() == "Edit").trigger()
    assert called == ["second"]


def test_row_menu_backup_and_test_dispatch_to_the_existing_handlers(
    db, qtbot, monkeypatch,
) -> None:
    _device(db, "only")
    page = _devices_page(db, qtbot)
    seen: list[str] = []
    monkeypatch.setattr(page, "_on_backup", lambda: seen.append("backup"))
    monkeypatch.setattr(page, "_on_test", lambda: seen.append("test"))
    monkeypatch.setattr(page, "_on_remove", lambda: seen.append("remove"))
    menu = _prepared_menu(page, 0)
    for label in ("Backup now", "Test connection", "Remove…"):
        next(a for a in menu.actions() if a.text() == label).trigger()
    assert seen == ["backup", "test", "remove"]


def test_busy_backup_disables_backup_now_in_the_menu(db, qtbot) -> None:
    _device(db, "a")
    page = _devices_page(db, qtbot)
    page._backup_busy = True  # noqa: SLF001
    backup = next(a for a in _prepared_menu(page, 0).actions() if a.text() == "Backup now")
    test = next(a for a in _prepared_menu(page, 0).actions() if a.text() == "Test connection")
    assert not backup.isEnabled()
    assert test.isEnabled()


def test_menu_disable_then_enable_round_trips_through_the_database(db, qtbot) -> None:
    dev = _device(db, "a")
    page = _devices_page(db, qtbot)
    next(a for a in _prepared_menu(page, 0).actions() if a.text() == "Disable").trigger()
    assert DeviceRepo(db).get_by_id(dev.id or 0).enabled is False
    labels = [a.text() for a in _prepared_menu(page, 0).actions()]
    assert "Enable" in labels
    next(a for a in _prepared_menu(page, 0).actions() if a.text() == "Enable").trigger()
    assert DeviceRepo(db).get_by_id(dev.id or 0).enabled is True


def test_every_row_has_a_keyboard_reachable_actions_button(db, qtbot) -> None:
    _device(db, "a")
    _device(db, "b")
    page = _devices_page(db, qtbot)
    for row in range(2):
        cell = page._table.indexWidget(page._model.index(row, 7))  # noqa: SLF001
        button = cell.findChild(QToolButton)
        assert button is not None
        assert button.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert button.accessibleName().startswith("Actions for ")
        assert button.menu() is not None


def test_clicking_the_enabled_pill_toggles_the_device(db, qtbot) -> None:
    dev = _device(db, "a")
    page = _devices_page(db, qtbot)
    table = page._table  # noqa: SLF001
    rect = table.visualRect(page._model.index(0, 4))  # noqa: SLF001
    QTest.mouseClick(
        table.viewport(), Qt.MouseButton.LeftButton,
        pos=QPoint(rect.left() + 30, rect.center().y()),
    )
    assert DeviceRepo(db).get_by_id(dev.id or 0).enabled is False


def test_narrow_table_drops_low_value_columns_first(db, qtbot) -> None:
    _device(db, "a")
    page = _devices_page(db, qtbot)
    assert not page._table.isColumnHidden(3)  # noqa: SLF001
    page.resize(640, 700)
    qtbot.waitUntil(lambda: page._table.isColumnHidden(3), timeout=2000)  # noqa: SLF001
    assert not page._table.isColumnHidden(0)  # noqa: SLF001
    assert not page._table.isColumnHidden(6)  # noqa: SLF001


def test_models_keep_plain_display_text_alongside_badges(db, qtbot) -> None:
    dev = _device(db, "a")
    _run(db, dev, RunStatus.FAILED, "x")
    page = _devices_page(db, qtbot)
    index = page._model.index(0, 6)  # noqa: SLF001
    assert index.data(Qt.ItemDataRole.DisplayRole) == "Failed"
    assert index.data(PILLS_ROLE) == [("Failed", "danger")]


# ── Dashboard ────────────────────────────────────────────────────────────────

def _dashboard(db, qtbot) -> DashboardPage:
    page = DashboardPage(db, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    return page


def test_dashboard_health_reflects_failures_and_gaps(db, qtbot) -> None:
    page = _dashboard(db, qtbot)
    assert page._health_card.value_text() == "—"  # noqa: SLF001
    a = _device(db, "a")
    b = _device(db, "b")
    page.refresh()
    assert page._health_card.value_text() == "Incomplete"  # noqa: SLF001
    _run(db, a, RunStatus.SUCCESS)
    _run(db, b, RunStatus.UNCHANGED)
    page.refresh()
    assert page._health_card.value_text() == "Healthy"  # noqa: SLF001
    _run(db, b, RunStatus.FAILED, "nope")
    page.refresh()
    assert page._health_card.value_text() == "Needs attention"  # noqa: SLF001
    assert page._health_bar.counts() == (1, 1, 0)  # noqa: SLF001


def test_dashboard_empty_states_guide_the_next_step(db, qtbot) -> None:
    page = _dashboard(db, qtbot)
    assert page._recent_stack.currentWidget() is page._recent_empty  # noqa: SLF001
    assert page._recent_empty.action_button().text() == "Go to Devices"  # noqa: SLF001
    with qtbot.waitSignal(page.request_navigate) as sig:
        page._recent_empty.action_button().click()  # noqa: SLF001
    assert sig.args == ["devices"]
    _device(db, "a")
    page.refresh()
    assert not page._recent_empty.action_button().isVisibleTo(page)  # noqa: SLF001
    assert page._recent_stack.currentWidget() is page._recent_empty  # noqa: SLF001


def test_dashboard_lists_runs_and_devices_once_data_exists(db, qtbot) -> None:
    a = _device(db, "a")
    _run(db, a, RunStatus.SUCCESS)
    page = _dashboard(db, qtbot)
    assert page._recent_stack.currentWidget() is page._recent  # noqa: SLF001
    assert page._recent_model.rowCount() == 1  # noqa: SLF001
    assert page._overview.count() == 1  # noqa: SLF001
    page.refresh()  # no stale rows after a second refresh
    assert page._overview.count() == 1  # noqa: SLF001


def test_dashboard_overview_caps_the_list(db, qtbot) -> None:
    for i in range(9):
        _device(db, f"d{i}")
    page = _dashboard(db, qtbot)
    assert page._overview.count() == 7  # 6 rows + the "+ 3 more" note  # noqa: SLF001


# ── History ──────────────────────────────────────────────────────────────────

def _history(db, tmp_path, qtbot) -> HistoryPage:
    page = HistoryPage(db, _paths(tmp_path), runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    return page


def _snap(db, dev, kind="normal", redacted=False, sha="aa" * 32) -> None:
    SnapshotRepo(db).add(Snapshot(
        device_id=dev.id or 0, taken_at_utc=datetime.now(UTC), sha256=sha,
        path="/nonexistent", size=10, kind=kind, is_redacted=redacted,
    ))


def test_history_without_devices_shows_a_page_level_empty_state(db, tmp_path, qtbot) -> None:
    page = _history(db, tmp_path, qtbot)
    assert page._body.currentWidget() is page._no_devices  # noqa: SLF001
    assert not page._restore_btn.isEnabled()  # noqa: SLF001


def test_history_snapshot_kinds_become_badges_and_search_filters(db, tmp_path, qtbot) -> None:
    dev = _device(db, "a")
    _snap(db, dev, sha="11" * 32)
    _snap(db, dev, kind="pre_restore", sha="22" * 32)
    _snap(db, dev, redacted=True, sha="33" * 32)
    page = _history(db, tmp_path, qtbot)
    model = page._snapshot_model  # noqa: SLF001
    pills = {tuple(model.index(r, 3).data(PILLS_ROLE)) for r in range(3)}
    assert (("Pre-restore", "warning"),) in pills
    assert (("Backup", "info"), ("Redacted", "warning")) in pills
    assert model.index(0, 3).data(Qt.ItemDataRole.DisplayRole) in ("normal", "pre_restore")

    table = page._snapshot_table  # noqa: SLF001
    page._search.setText("pre-restore")  # noqa: SLF001
    assert sum(not table.isRowHidden(r) for r in range(3)) == 1
    page._search.setText("redacted")  # noqa: SLF001
    assert sum(not table.isRowHidden(r) for r in range(3)) == 1
    page._search.setText("333333")  # noqa: SLF001
    assert sum(not table.isRowHidden(r) for r in range(3)) == 1
    page._search.setText("nothing-like-this")  # noqa: SLF001
    assert page._snap_stack.currentWidget() is page._snap_empty  # noqa: SLF001
    page._search.setText("")  # noqa: SLF001
    assert page._snap_stack.currentWidget() is table


def test_history_actions_enable_only_with_a_selected_snapshot(db, tmp_path, qtbot) -> None:
    dev = _device(db, "a")
    page = _history(db, tmp_path, qtbot)
    assert not page._restore_btn.isEnabled()  # noqa: SLF001
    assert page._snap_stack.currentWidget() is page._snap_empty  # noqa: SLF001
    _snap(db, dev)
    page.refresh()
    assert page._restore_btn.isEnabled()  # noqa: SLF001


# ── Settings ─────────────────────────────────────────────────────────────────

def test_settings_links_to_this_repository_not_the_legacy_one(db, tmp_path, qtbot) -> None:
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    text = page._repo_link.text()  # noqa: SLF001
    assert "Kmmadu/tidemark" in text
    assert "AutoConfigBackup" not in text


def test_manage_credentials_without_a_store_explains_instead_of_crashing(
    db, tmp_path, qtbot, monkeypatch,
) -> None:
    from PySide6.QtWidgets import QMessageBox

    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information",
        staticmethod(lambda _parent, title, *_a, **_k: shown.append(title)),
    )
    page = SettingsPage(db, _paths(tmp_path), store=None)
    qtbot.addWidget(page)
    page._manage_btn.click()  # noqa: SLF001
    assert shown == ["Credentials"]


def test_add_dialog_reports_a_taken_name_in_plain_words(db, qtbot, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    from tidemark.gui.dialogs.device_edit import DeviceEditDialog

    _device(db, "chr-lab")
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        staticmethod(lambda _p, title, text, *_a, **_k: shown.append((title, text))),
    )
    dlg = DeviceEditDialog(db, None)
    qtbot.addWidget(dlg)
    dlg._name.setText("chr-lab")  # noqa: SLF001
    dlg._host.setText("192.168.122.12")  # noqa: SLF001
    dlg._on_ok()  # noqa: SLF001
    assert shown and shown[0][0] == "Name already used"
    assert "already exists" in shown[0][1]
    assert "UNIQUE" not in shown[0][1]


def test_backup_result_is_announced_so_unchanged_is_visible(db, qtbot) -> None:
    from types import SimpleNamespace

    dev = _device(db, "chr-lab")
    page = _devices_page(db, qtbot)
    page._backup_device = dev  # noqa: SLF001
    assert not page._result_notice.isVisibleTo(page)  # noqa: SLF001

    page._on_backup_finished_one(SimpleNamespace(status=RunStatus.UNCHANGED))  # noqa: SLF001
    notice = page._result_notice  # noqa: SLF001
    assert notice.isVisibleTo(page)
    assert "no change" in notice.text()
    assert "chr-lab" in notice.text()

    page._on_backup_finished_one(SimpleNamespace(status=RunStatus.SUCCESS))  # noqa: SLF001
    assert "new snapshot" in notice.text()


def test_health_sub_label_is_grammatical_for_one_and_many(db, qtbot) -> None:
    a = _device(db, "a")
    _run(db, a, RunStatus.SUCCESS)
    page = _dashboard(db, qtbot)
    assert page._health_card._sub.text() == "all 1 device backed up"  # noqa: SLF001
    b = _device(db, "b")
    _run(db, b, RunStatus.SUCCESS)
    page.refresh()
    assert page._health_card._sub.text() == "all 2 devices backed up"  # noqa: SLF001


# ── Automatic backups ──────────────────────────────────────────────────────

from PySide6.QtCore import QTime  # noqa: E402

from tidemark.daemon import schedule as schedule_mod  # noqa: E402


class _FakeSystemd:
    """Stands in for systemctl; install/remove then really write the unit files."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]):
        import subprocess
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _write_timer(hhmm: str) -> None:
    target = schedule_mod.unit_dir()
    target.mkdir(parents=True, exist_ok=True)
    (target / schedule_mod.SERVICE_FILE).write_text(schedule_mod.service_text("/py"))
    (target / schedule_mod.TIMER_FILE).write_text(schedule_mod.timer_text(hhmm))


@pytest.fixture
def fake_systemd(monkeypatch) -> _FakeSystemd:
    fake = _FakeSystemd()
    real_install, real_remove = schedule_mod.install, schedule_mod.remove
    monkeypatch.setattr(
        schedule_mod, "install", lambda t, **kw: real_install(t, run=fake, python="/py", **kw))
    monkeypatch.setattr(schedule_mod, "remove", lambda **kw: real_remove(run=fake, **kw))
    return fake


def test_settings_schedule_starts_off(db, tmp_path, qtbot) -> None:
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    assert not page._sched_check.isChecked()
    assert "Off" in page._sched_status.text()
    assert page._sched_check.isEnabled() and page._sched_apply.isEnabled()
    assert not page._sched_warning.isVisibleTo(page)


def test_settings_turn_on_installs_timer_and_shows_next_run(
    db, tmp_path, qtbot, fake_systemd,
) -> None:
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    page._sched_check.setChecked(True)
    page._sched_time.setTime(QTime(3, 15))
    page._sched_apply.click()
    assert schedule_mod.read_time() == "03:15"
    assert "Every day at 03:15" in page._sched_status.text()
    assert "Next backup" in page._sched_status.text()
    assert ["systemctl", "--user", "enable", "--now", schedule_mod.TIMER_FILE] in fake_systemd.calls
    # A new page picks the saved schedule up.
    again = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(again)
    assert again._sched_check.isChecked()
    assert again._sched_time.time().toString("HH:mm") == "03:15"


def test_settings_turn_off_removes_timer(db, tmp_path, qtbot, fake_systemd) -> None:
    _write_timer("04:00")
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    assert page._sched_check.isChecked()
    page._sched_check.setChecked(False)
    page._sched_apply.click()
    assert schedule_mod.read_time() is None
    assert "Off" in page._sched_status.text()


def test_settings_schedule_error_is_shown_plainly(db, tmp_path, qtbot, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise schedule_mod.ScheduleError("systemctl was not found.")
    monkeypatch.setattr(schedule_mod, "install", boom)
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    page.show()
    page._sched_check.setChecked(True)
    page._sched_apply.click()
    assert page._sched_error.isVisible()
    assert "systemctl was not found" in page._sched_error.text()


def test_settings_schedule_blocked_for_encrypted_file_store(db, tmp_path, qtbot) -> None:
    from tidemark.store.credentials import CredentialStoreFactory
    paths = _paths(tmp_path)
    CredentialStoreFactory(paths.config_dir, db).set_backend("file")
    page = SettingsPage(db, paths)
    qtbot.addWidget(page)
    page.show()
    assert page._sched_warning.isVisible()
    assert "keyring" in page._sched_warning.text()
    assert not page._sched_check.isEnabled()
    assert not page._sched_apply.isEnabled()


def test_settings_schedule_unavailable_in_demo(db, tmp_path, qtbot) -> None:
    page = SettingsPage(db, _paths(tmp_path), demo=True)
    qtbot.addWidget(page)
    assert not page._sched_apply.isEnabled()
    assert "Demo mode" in page._sched_status.text()


def test_dashboard_banner_shows_schedule(db, qtbot, fake_systemd) -> None:
    page = DashboardPage(db, runner=None)
    qtbot.addWidget(page)
    page.show()
    page.refresh()
    assert "turn on daily backups in Settings" in page._banner.text()
    _write_timer("05:30")
    page.refresh()
    assert "every day at 05:30" in page._banner.text()
    assert page._banner.isVisible()


def test_settings_alert_switch_saves_and_defaults_on(db, tmp_path, qtbot) -> None:
    from tidemark.daemon import notify
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    assert page._alert_check.isChecked()
    page._alert_check.setChecked(False)
    assert notify.alerts_enabled(db) is False
    again = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(again)
    assert not again._alert_check.isChecked()


def test_settings_test_notification_reports_both_outcomes(
    db, tmp_path, qtbot, monkeypatch,
) -> None:
    from tidemark.daemon import notify
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    page.show()
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(notify, "play_sound", lambda **k: True)
    monkeypatch.setattr(notify, "send_desktop", lambda t, b, **k: sent.append((t, b)) or True)
    page._alert_test.click()
    assert sent and "test" in sent[0][0].lower()
    assert "Test notification sent" in page._alert_status.text()
    monkeypatch.setattr(notify, "send_desktop", lambda *a, **k: False)
    page._alert_test.click()
    assert "notify-send" in page._alert_status.text()


def test_settings_sound_switch_saves_and_test_reports_a_silent_player(
    db, tmp_path, qtbot, monkeypatch,
) -> None:
    from tidemark.daemon import notify
    page = SettingsPage(db, _paths(tmp_path))
    qtbot.addWidget(page)
    page.show()
    assert page._sound_check.isChecked()
    monkeypatch.setattr(notify, "send_desktop", lambda *a, **k: True)
    monkeypatch.setattr(notify, "play_sound", lambda **k: False)
    page._alert_test.click()
    assert "sound could not be played" in page._alert_status.text()
    page._sound_check.setChecked(False)
    assert notify.sound_enabled(db) is False
    page._alert_test.click()  # sound off: not attempted, so not reported
    assert "sound could not be played" not in page._alert_status.text()


# ── Export snapshot ─────────────────────────────────────────────────────────

def _stored_snapshot(db, paths, name="chr-lab", profile="mikrotik_routeros", redacted=False):
    from tidemark.store.git_repo import ConfigRepo
    dev = DeviceRepo(db).add(Device(
        name=name, host=f"{name}.lab", port=22, profile_id=profile,
        credential_ref="default", enabled=True,
    ))
    text = "/ip address add address=10.0.0.1/24 interface=ether1\n"
    when = datetime(2026, 12, 19, 22, 10, tzinfo=UTC)
    path, _c, sha = ConfigRepo(paths.configs_git_dir).store_normal(name, text, when)
    snap = SnapshotRepo(db).add(Snapshot(
        device_id=dev.id or 0, taken_at_utc=when, sha256="bb" * 32, path=str(path),
        size=len(text), commit_sha=sha, is_redacted=redacted,
    ))
    RunRepo(db).add(BackupRun(
        device_id=dev.id or 0, started_at_utc=when, finished_at_utc=when,
        status=RunStatus.SUCCESS, snapshot_id=snap.id,
    ))
    return text


def test_history_export_button_needs_a_selected_snapshot(db, tmp_path, qtbot) -> None:
    page = _history(db, tmp_path, qtbot)
    assert not page._export_btn.isEnabled()
    paths = _paths(tmp_path)
    _stored_snapshot(db, paths)
    page = HistoryPage(db, paths, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    assert page._export_btn.isEnabled()


def test_history_export_saves_the_file_and_explains_how_to_load_it(
    db, tmp_path, qtbot, monkeypatch,
) -> None:
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    paths = _paths(tmp_path)
    text = _stored_snapshot(db, paths)
    page = HistoryPage(db, paths, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    target = tmp_path / "chr-lab.rsc"
    offered: list[str] = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (offered.append(a[2]) or str(target), "")))
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "information",
                        staticmethod(lambda _p, _t, body: shown.append(body)))
    page._export_btn.click()
    assert Path(offered[0]).name == "chr-lab-2026-12-19-2210.rsc"
    assert target.read_text() == text
    assert "/import file-name=chr-lab.rsc" in shown[0]
    assert "keep it private" in shown[0]


def test_history_export_cancel_writes_nothing(db, tmp_path, qtbot, monkeypatch) -> None:
    from PySide6.QtWidgets import QFileDialog
    paths = _paths(tmp_path)
    _stored_snapshot(db, paths)
    page = HistoryPage(db, paths, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    page._export_btn.click()
    assert list(tmp_path.glob("*.rsc")) == []


def test_history_export_of_redacted_snapshot_asks_first(
    db, tmp_path, qtbot, monkeypatch,
) -> None:
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    paths = _paths(tmp_path)
    _stored_snapshot(db, paths, redacted=True)
    page = HistoryPage(db, paths, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    dialog_opened: list[bool] = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: dialog_opened.append(True) or ("", "")))
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    page._export_btn.click()
    assert dialog_opened == []  # declined: never reached the file dialog
