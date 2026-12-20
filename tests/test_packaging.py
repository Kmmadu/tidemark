"""The Debian package files must stay in step with the app."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

DEB = Path(__file__).resolve().parent.parent / "packaging" / "deb"


def test_package_icon_matches_the_app_logo() -> None:
    pytest.importorskip("PySide6")
    from tidemark.gui.icons import LOGO_SVG

    assert (DEB / "tidemark.svg").read_text(encoding="utf-8") == LOGO_SVG


def test_desktop_file_matches_the_app_id() -> None:
    from tidemark.gui.desktop import APP_ID, APP_NAME

    text = (DEB / "tidemark.desktop").read_text()
    assert f"Name={APP_NAME}" in text
    assert f"Icon={APP_ID}" in text
    assert f"StartupWMClass={APP_ID}" in text
    assert "Exec=/usr/bin/tidemark-gui" in text


def test_control_file_requires_python_the_project_requires() -> None:
    control = (DEB / "control").read_text()
    pyproject = (DEB.parent.parent / "pyproject.toml").read_text()
    needed = re.search(r'requires-python = ">=(\d+\.\d+)"', pyproject).group(1)
    assert f"python3 (>= {needed})" in control
    assert "@VERSION@" in control


def test_maintainer_scripts_never_touch_user_data() -> None:
    for name in ("postinst", "prerm"):
        text = (DEB / name).read_text()
        assert "/home" not in text and ".local/share" not in text
