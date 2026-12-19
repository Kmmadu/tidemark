"""Desktop integration for Linux: name and icon in the dock and app launcher.

Wayland (and most docks) identify an app by its ``.desktop`` file, not by the
window icon Qt sets, so without one the dock shows the Python interpreter.
``install_desktop_entry`` writes a per-user launcher and icons; the running app
announces the matching id through ``QGuiApplication.setDesktopFileName``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_ID = "tidemark"
APP_NAME = "Tidemark"
COMMENT = "Back up, compare and safely restore network device configs"


def _data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def desktop_entry_text(exec_line: str) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        f"Comment={COMMENT}\n"
        f"Exec={exec_line}\n"
        f"Icon={APP_ID}\n"
        "Terminal=false\n"
        "Categories=Network;System;Utility;\n"
        f"StartupWMClass={APP_ID}\n"
        "StartupNotify=true\n"
    )


def exec_line() -> str:
    """Launch with the interpreter that installed this copy, so it works from a
    virtualenv without anything on PATH."""
    return f'"{sys.executable}" -m tidemark.gui.app'


def install_desktop_entry(data_home: Path | None = None) -> list[Path]:
    """Write the launcher and icons under ``data_home`` (default: XDG data dir).

    Returns the files written. Needs a ``QApplication`` for icon rendering.
    """
    from PySide6.QtCore import QByteArray

    from tidemark.gui import icons

    root = data_home or _data_home()
    apps = root / "applications"
    scalable = root / "icons" / "hicolor" / "scalable" / "apps"
    png_dir = root / "icons" / "hicolor" / "256x256" / "apps"
    for d in (apps, scalable, png_dir):
        d.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    svg = scalable / f"{APP_ID}.svg"
    svg.write_bytes(bytes(QByteArray(icons.LOGO_SVG.encode())))
    written.append(svg)

    png = png_dir / f"{APP_ID}.png"
    icons.logo_pixmap(256).save(str(png), "PNG")
    written.append(png)

    entry = apps / f"{APP_ID}.desktop"
    entry.write_text(desktop_entry_text(exec_line()), encoding="utf-8")
    entry.chmod(0o755)
    written.append(entry)
    return written
