"""The tray icon has an image (Qt prints "No Icon set" otherwise)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from tidemark.gui import demo as demo_mod  # noqa: E402
from tidemark.gui.main_window import MainWindow  # noqa: E402


def test_tray_and_window_icons_are_set(tmp_xdg: Path, qtbot) -> None:
    ctx = demo_mod.make_context()
    try:
        w = MainWindow(ctx.db, ctx.paths, ctx.runner, demo=True)
        qtbot.addWidget(w)
        assert not w._tray.icon().isNull()  # noqa: SLF001
        assert not w.windowIcon().isNull()
    finally:
        ctx.close()
