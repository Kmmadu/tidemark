"""Devices page: Remove on a device with restore history offers Disable.

Real store layer; only the message boxes are answered by the test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QMessageBox  # noqa: E402

from tidemark.core.models import Device  # noqa: E402
from tidemark.gui.pages.devices import DevicesPage  # noqa: E402
from tidemark.store.db import Database, migrate  # noqa: E402
from tidemark.store.repositories import DeviceRepo  # noqa: E402
from tidemark.store.restore_attempts import RestoreAttemptsRepo  # noqa: E402

YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No


def _page(tmp_path: Path, qtbot):
    db = Database(tmp_path / "t.db")
    migrate(db)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="10.0.0.1", port=22, profile_id="cisco_ios",
        credential_ref="default",
    ))
    assert dev.id is not None
    RestoreAttemptsRepo(db).begin(dev.id, None, "operator", "plan-hash")
    page = DevicesPage(db, runner=object())  # type: ignore[arg-type]
    qtbot.addWidget(page)
    page.refresh()
    page._table.selectRow(0)  # noqa: SLF001
    return db, page, dev.id


def _answers(monkeypatch: pytest.MonkeyPatch, *answers) -> list[str]:
    asked: list[str] = []
    queue = list(answers)

    def _question(_parent, title, _text, *a, **k):
        asked.append(title)
        return queue.pop(0)

    monkeypatch.setattr(QMessageBox, "question", staticmethod(_question))
    return asked


def test_remove_then_disable_persists(tmp_path: Path, qtbot, monkeypatch) -> None:
    db, page, dev_id = _page(tmp_path, qtbot)
    asked = _answers(monkeypatch, YES, YES)  # remove? yes. disable instead? yes.
    page._on_remove()  # noqa: SLF001
    assert asked == ["Remove device", "Device has restore history"]
    row = DeviceRepo(db).get_by_id(dev_id)
    assert row is not None  # not deleted
    assert row.enabled is False  # re-read from the DB, not the page's copy
    db.close()


def test_remove_then_decline_disable_changes_nothing(
    tmp_path: Path, qtbot, monkeypatch
) -> None:
    db, page, dev_id = _page(tmp_path, qtbot)
    _answers(monkeypatch, YES, NO)
    page._on_remove()  # noqa: SLF001
    row = DeviceRepo(db).get_by_id(dev_id)
    assert row is not None and row.enabled is True
    db.close()
