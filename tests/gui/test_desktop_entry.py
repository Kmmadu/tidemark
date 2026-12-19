"""Dock identity: the launcher file and icons the install step writes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from tidemark.gui import desktop  # noqa: E402


def test_install_writes_launcher_and_icons(tmp_path: Path, qapp) -> None:
    written = desktop.install_desktop_entry(tmp_path)
    names = {p.name for p in written}
    assert names == {"tidemark.svg", "tidemark.png", "tidemark.desktop"}
    assert all(p.exists() and p.stat().st_size > 0 for p in written)
    assert (tmp_path / "icons/hicolor/scalable/apps/tidemark.svg").read_text().startswith("<svg")
    assert (tmp_path / "icons/hicolor/256x256/apps/tidemark.png").read_bytes()[:4] == b"\x89PNG"


def test_launcher_names_the_app_and_matches_the_window_class(tmp_path: Path, qapp) -> None:
    desktop.install_desktop_entry(tmp_path)
    text = (tmp_path / "applications/tidemark.desktop").read_text()
    assert "Name=Tidemark\n" in text
    assert "Icon=tidemark\n" in text
    assert "StartupWMClass=tidemark\n" in text
    assert f'Exec="{sys.executable}" -m tidemark.gui.app\n' in text
    assert "Python" not in text.split("Exec=")[0]


def test_app_declares_the_matching_desktop_id() -> None:
    source = (Path(desktop.__file__).parent / "app.py").read_text()
    assert f'setDesktopFileName("{desktop.APP_ID}")' in source


def test_install_is_repeatable(tmp_path: Path, qapp) -> None:
    desktop.install_desktop_entry(tmp_path)
    desktop.install_desktop_entry(tmp_path)  # overwrites, no error
