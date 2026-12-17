"""Dashboard: a backup failure stays visible after ``refresh()`` (F11).

The error label is separate from the daemon banner because ``refresh()``
rewrites the banner on every call. A runner exception emits ``failed`` and
then ``done``; ``done`` calls ``refresh()``. The message must survive that,
and only the next successful run (``finished_all``) or the next click may
clear it. The worker runs on a real thread pool; only the runner is a stub.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from tidemark.gui.pages.dashboard import DashboardPage  # noqa: E402
from tidemark.store.db import Database, migrate  # noqa: E402


class _Runner:
    """Stands in for ``BackupRunner.run_all`` only."""

    def __init__(self, *, raises: Exception | None = None) -> None:
        self._raises = raises

    def run_all(self, on_progress=None, cancel_event=None):  # noqa: ANN001, ANN201
        if self._raises is not None:
            raise self._raises
        return []


def _page(tmp_path: Path, qtbot, runner) -> DashboardPage:  # noqa: ANN001
    db = Database(tmp_path / "t.db")
    migrate(db)
    page = DashboardPage(db, runner)
    qtbot.addWidget(page)
    return page


def _shown(page: DashboardPage) -> bool:
    # isVisible() is False for a child of a window that was never shown.
    return not page._error_label.isHidden()  # noqa: SLF001


def _run_and_wait(page: DashboardPage, qtbot) -> None:  # noqa: ANN001
    page._on_backup_all()  # noqa: SLF001
    # ``done`` re-enables the button; that is the end of the worker's life.
    qtbot.waitUntil(lambda: page._backup_all.isEnabled(), timeout=5000)  # noqa: SLF001


def test_failure_message_survives_done_and_a_manual_refresh(
    tmp_path: Path, qtbot
) -> None:
    page = _page(tmp_path, qtbot, _Runner(raises=RuntimeError("boom: unreachable")))
    _run_and_wait(page, qtbot)

    assert _shown(page)
    assert page._error_label.text() == "boom: unreachable"  # noqa: SLF001

    page.refresh()  # what a timer or a tab switch does
    page.refresh()
    assert _shown(page)
    assert page._error_label.text() == "boom: unreachable"  # noqa: SLF001


def test_a_successful_run_clears_the_previous_error(tmp_path: Path, qtbot) -> None:
    page = _page(tmp_path, qtbot, _Runner(raises=RuntimeError("boom")))
    _run_and_wait(page, qtbot)
    assert _shown(page)

    page._runner = _Runner()  # noqa: SLF001 - the next click succeeds
    _run_and_wait(page, qtbot)
    assert not _shown(page)


def test_clicking_backup_again_hides_the_stale_error_immediately(
    tmp_path: Path, qtbot
) -> None:
    page = _page(tmp_path, qtbot, _Runner(raises=RuntimeError("boom")))
    _run_and_wait(page, qtbot)
    assert _shown(page)

    page._runner = _Runner()  # noqa: SLF001
    page._on_backup_all()  # noqa: SLF001
    assert not _shown(page)  # before the worker has even finished
    qtbot.waitUntil(lambda: page._backup_all.isEnabled(), timeout=5000)  # noqa: SLF001
