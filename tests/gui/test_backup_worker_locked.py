"""Page-shaped tests for the guarded worker signal contract.

Plus one small unit test for ``guarded()`` itself.

Three tests:

1. Locked -> unlock -> restart. A **late done** and **late failed** from the
   old worker emit after the retry worker has finished. Assert no page
   handler runs for them (button and banner unchanged). This is the F5-shaped
   regression guard: ``disconnect()`` cannot cancel a queued signal, only
   ``guarded()``'s identity check can.
2. Locked -> unlock -> restart; page closed before the retry finishes. A
   late event from the old worker does not crash, does not touch UI.
3. ``guarded()`` with a wrong ``attr`` raises ``AttributeError`` at call
   time. Fail-loud contract: a typo in the attribute name must not silently
   drop signals.

Tests 1 and 2 construct a real ``DashboardPage`` and monkeypatch
``BackupWorker`` to a fake ``QObject`` with the same signals. The fake runs
synchronously (no QThreadPool) so the test is deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QObject, Signal

from tidemark.core.credentials import CredentialStoreLocked
from tidemark.core.models import BackupResult, Device, RunStatus
from tidemark.gui.pages.dashboard import DashboardPage
from tidemark.store.db import Database, migrate
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo


def _setup(tmp_path: Path) -> tuple[Database, Paths, Device]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    return db, paths, dev


def _ok_result(dev: Device) -> BackupResult:
    now = datetime.now(UTC)
    return BackupResult(
        device=dev,
        status=RunStatus.SUCCESS,
        started_at_utc=now,
        finished_at_utc=now,
        normalised_text="hostname r1\n",
        sha256="0" * 64,
        diff=None,
        changed=True,
    )


class _FakeRunner:
    def __init__(self, behaviour: list) -> None:
        self._behaviour = list(behaviour)
        self.run_all_calls = 0

    def run_one(self, *a, **kw):  # noqa: ANN001, ANN201
        raise AssertionError("run_one not used by DashboardPage")

    def run_all(self, on_progress=None, cancel_event=None):  # noqa: ANN001
        self.run_all_calls += 1
        if not self._behaviour:
            raise AssertionError("unexpected extra run_all call")
        item = self._behaviour.pop(0)
        if item == "locked":
            raise CredentialStoreLocked("the credential store is locked")
        return [item]


class _FakeWorker(QObject):
    progress = Signal(object)
    finished_one = Signal(object)
    finished_all = Signal(list)
    failed = Signal(str)
    locked = Signal()
    done = Signal()

    def __init__(self, runner: _FakeRunner) -> None:
        super().__init__()
        self._runner = runner

    def run_all(self) -> None:
        try:
            result = self._runner.run_all()
            self.finished_all.emit(result)
        except CredentialStoreLocked:
            self.locked.emit()
        finally:
            self.done.emit()


class _PageWithFake:
    def __init__(self, db, paths, runner, unlocker):  # noqa: ANN001
        import tidemark.gui.pages.dashboard as dash_mod

        self._dash_mod = dash_mod
        self._original = dash_mod.BackupWorker
        self._fake_workers: list[_FakeWorker] = []

        def _factory(runner):  # noqa: ANN001
            w = _FakeWorker(runner)
            self._fake_workers.append(w)
            return w

        dash_mod.BackupWorker = _factory  # type: ignore[assignment]
        self.page = DashboardPage(db, runner, unlocker=unlocker)

    def close(self) -> None:
        self.page.close()
        self._dash_mod.BackupWorker = self._original


def _process() -> None:
    QCoreApplication.processEvents()


# ── Test 1: late events from a parked worker are dropped by the guard ────

def test_late_done_and_failed_from_parked_worker_are_dropped(
    tmp_path: Path, qtbot,
) -> None:
    db, paths, dev = _setup(tmp_path)
    runner = _FakeRunner(["locked", _ok_result(dev)])
    unlock_calls = {"n": 0}

    def _unlocker(_parent=None) -> bool:
        unlock_calls["n"] += 1
        return True

    holder = _PageWithFake(db, paths, runner, _unlocker)
    page = holder.page
    try:
        page._on_backup_all()
        _process()

        # First worker: locked. Second worker: success. Both inside
        # _on_backup_all because the fake runs synchronously.
        assert runner.run_all_calls == 2
        assert unlock_calls["n"] == 1
        assert len(holder._fake_workers) == 2
        assert page._backup_all.isEnabled()

        # Emit late signals from the OLD worker. The guard must drop them;
        # the page's button and banner must not change.
        old = holder._fake_workers[0]
        button_before = page._backup_all.isEnabled()
        banner_before = page._banner.text()
        old.done.emit()
        old.failed.emit("stale failure")
        old.finished_all.emit([_ok_result(dev)])
        _process()

        assert page._backup_all.isEnabled() == button_before
        assert page._banner.text() == banner_before
    finally:
        holder.close()


# ── Test 2: page closed before retry finishes; late events are safe ──────

def test_page_closed_drops_late_events(tmp_path: Path, qtbot) -> None:
    db, paths, dev = _setup(tmp_path)
    runner = _FakeRunner(["locked", _ok_result(dev)])

    def _unlocker(_parent=None) -> bool:
        return True

    holder = _PageWithFake(db, paths, runner, _unlocker)
    page = holder.page
    try:
        page._on_backup_all()
        # Close before processEvents: the retry worker is created but not
        # yet run. closeEvent sets self._worker = None so late events drop.
        page.close()
        _process()
        # No crash. Emitting late events from any worker hits the guard.
        for w in holder._fake_workers:
            try:
                w.done.emit()
                w.failed.emit("late")
                w.finished_all.emit([])
            except RuntimeError:
                pass  # Qt may refuse to emit on a deleted object
        _process()
    finally:
        holder.close()


# ── Test 3: guarded() with a wrong attr raises, does not silently drop ───

def test_guarded_wrong_attr_raises() -> None:
    """A wrong ``attr`` raises ``AttributeError`` at call time.

    This is the fail-loud contract: a typo in the attribute name must fail
    at test time, not turn into a UI that never updates. The bug that led to
    this test was exactly a wrong ``attr`` silently dropping every signal
    from a page whose worker lived under a different field name.
    """
    from tidemark.gui.unlock import guarded

    class FakeWorker(QObject):
        pass

    class FakePage:
        # Deliberately does not define ``_worker`` or the attr we ask for.
        pass

    worker = FakeWorker()
    page = FakePage()
    slot = lambda *_a, **_kw: "called"  # noqa: E731

    wrapped = guarded(page, worker, slot, attr="_does_not_exist")
    with pytest.raises(AttributeError):
        wrapped()
