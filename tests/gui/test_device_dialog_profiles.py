"""Add/Edit device dialog: no custom profile, no custom-command field (3b)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLineEdit  # noqa: E402

from tidemark.gui.dialogs.device_edit import DeviceEditDialog  # noqa: E402
from tidemark.store.db import Database, migrate  # noqa: E402
from tidemark.store.repositories import DeviceRepo  # noqa: E402


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    migrate(db)
    return db


def _items(dlg: DeviceEditDialog) -> list[str]:
    combo = dlg._profile  # noqa: SLF001
    return [combo.itemText(i) for i in range(combo.count())]


def test_new_device_dialog_does_not_offer_custom(
    tmp_xdg: Path, tmp_path: Path, qtbot
) -> None:
    db = _db(tmp_path)
    dlg = DeviceEditDialog(db, None)
    qtbot.addWidget(dlg)
    items = _items(dlg)
    assert "cisco_ios" in items and "custom" not in items
    assert not hasattr(dlg, "_custom")
    db.close()


def test_dialog_has_no_free_text_command_field(
    tmp_xdg: Path, tmp_path: Path, qtbot
) -> None:
    db = _db(tmp_path)
    dlg = DeviceEditDialog(db, None)
    qtbot.addWidget(dlg)
    names = {w.placeholderText() or w.objectName() for w in dlg.findChildren(QLineEdit)}
    assert not any("command" in n.lower() for n in names)
    db.close()


def test_editing_a_legacy_custom_device_keeps_its_profile(
    tmp_xdg: Path, tmp_path: Path, qtbot
) -> None:
    """The combo must not silently fall back to its first item, which would
    change the stored profile on Save. Saving keeps profile and command."""
    db = _db(tmp_path)
    now = datetime.now(UTC).isoformat()
    db.conn.execute(
        "INSERT INTO devices (name, host, port, profile_id, credential_ref,"
        " custom_command, created_at, updated_at)"
        " VALUES ('old', '10.0.0.1', 22, 'custom', 'default', 'show run', ?, ?)",
        (now, now),
    )
    legacy = DeviceRepo(db).get_by_name("old")
    assert legacy is not None
    dlg = DeviceEditDialog(db, legacy)
    qtbot.addWidget(dlg)
    assert dlg._profile.currentText() == "custom"  # noqa: SLF001
    dlg._enabled.setChecked(False)  # noqa: SLF001
    dlg._on_ok()  # noqa: SLF001
    saved = DeviceRepo(db).get_by_name("old")
    assert saved is not None
    assert saved.profile_id == "custom"
    assert saved.custom_command == "show run"
    assert saved.enabled is False
    db.close()
