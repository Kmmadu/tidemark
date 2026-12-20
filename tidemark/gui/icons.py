"""Stroke icons drawn from inline SVG, recoloured from the active theme.

Shapes follow the Lucide set (ISC licence): plain 24x24 outlines that read the
same in light and dark. ``bind_icon`` keeps a button's icon in step with the
theme without the caller doing anything.
"""

from __future__ import annotations

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from tidemark.gui.theme import active_tokens, notifier

_SHAPES: dict[str, str] = {
    "dashboard": (
        '<rect width="7" height="9" x="3" y="3" rx="1"/>'
        '<rect width="7" height="5" x="14" y="3" rx="1"/>'
        '<rect width="7" height="9" x="14" y="12" rx="1"/>'
        '<rect width="7" height="5" x="3" y="16" rx="1"/>'
    ),
    "devices": (
        '<rect width="20" height="8" x="2" y="2" rx="2"/>'
        '<rect width="20" height="8" x="2" y="14" rx="2"/>'
        '<path d="M6 6h.01M6 18h.01"/>'
    ),
    "history": (
        '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/>'
        '<path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>'
    ),
    "settings": (
        '<path d="M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3"/>'
        '<path d="M14 2v4M8 10v4M16 18v4"/>'
    ),
    "chevron_up": '<path d="m18 15-6-6-6 6"/>',
    "chevron_down": '<path d="m6 9 6 6 6-6"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "plus": '<path d="M5 12h14M12 5v14"/>',
    "import": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<path d="m7 10 5 5 5-5M12 15V3"/>'
    ),
    "more": '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>'
            '<circle cx="5" cy="12" r="1"/>',
    "edit": '<path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/>',
    "trash": (
        '<path d="M3 6h18M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/>'
        '<path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>'
    ),
    "pulse": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    "export": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<path d="m17 8-5-5-5 5M12 3v12"/>'
    ),
    "backup": '<path d="M12 17V3"/><path d="m6 11 6 6 6-6"/><path d="M19 21H5"/>',
    "pause": '<rect x="14" y="4" width="4" height="16" rx="1"/>'
             '<rect x="6" y="4" width="4" height="16" rx="1"/>',
    "play": '<path d="m6 3 14 9-14 9Z"/>',
    "restore": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    "shield": '<path d="M20 13c0 5-3.5 7.5-7.7 8.9a1 1 0 0 1-.6 0C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.2-2.7a1.2 1.2 0 0 1 1.6 0C14.5 3.8 17 5 19 5a1 1 0 0 1 1 1z"/>'
              '<path d="m9 12 2 2 4-4"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    "archive": '<rect width="20" height="5" x="2" y="3" rx="1"/>'
               '<path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8M10 12h4"/>',
    "folder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    "key": '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6M15.5 7.5l3 3L22 7l-3-3"/>',
    "alert": '<path d="m21.7 18-8-14a2 2 0 0 0-3.4 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.7-3Z"/>'
             '<path d="M12 9v4M12 17h.01"/>',
    "info": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
}

LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="9" fill="#0F766E"/>'
    '<g fill="none" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" '
    'stroke-linejoin="round">'
    '<path d="M6 12.5c2.5-3 4.5-3 7 0s4.5 3 7 0 3.5-2.5 6-.8"/>'
    '<path d="M6 20c2.5-3 4.5-3 7 0s4.5 3 7 0 3.5-2.5 6-.8" opacity=".7"/>'
    "</g></svg>"
)

# Role name -> attribute on Tokens, so icons recolour with the theme.
_ROLES = {
    "text": "text", "muted": "muted", "accent": "accent_text",
    "on_accent": "on_accent", "danger": "danger_text",
}


def names() -> list[str]:
    return sorted(_SHAPES)


def _render(svg: str, size: int) -> QPixmap:
    scale = 2  # draw at 2x so icons stay crisp on HiDPI
    pm = QPixmap(size * scale, size * scale)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pm.setDevicePixelRatio(scale)
    return pm


def pixmap(name: str, colour: str, size: int = 20, stroke: float = 2.0) -> QPixmap:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{colour}" stroke-width="{stroke}" stroke-linecap="round" '
        f'stroke-linejoin="round">{_SHAPES[name]}</svg>'
    )
    return _render(svg, size)


def logo_pixmap(size: int = 36) -> QPixmap:
    return _render(LOGO_SVG, size)


def icon(name: str, colour: str, size: int = 20) -> QIcon:
    return QIcon(pixmap(name, colour, size))


def themed_icon(name: str, role: str = "text", size: int = 20) -> QIcon:
    return icon(name, getattr(active_tokens(), _ROLES[role]), size)


def nav_icon(name: str, size: int = 20) -> QIcon:
    """Muted when idle, teal when selected."""
    t = active_tokens()
    ic = QIcon()
    ic.addPixmap(pixmap(name, t.muted, size), QIcon.Mode.Normal, QIcon.State.Off)
    ic.addPixmap(pixmap(name, t.accent_text, size), QIcon.Mode.Selected, QIcon.State.Off)
    ic.addPixmap(pixmap(name, t.accent_text, size), QIcon.Mode.Active, QIcon.State.Off)
    return ic


def bind_icon(widget, name: str, role: str = "text", size: int = 20) -> None:  # noqa: ANN001
    """Set ``widget``'s icon now and again whenever the theme changes."""

    def apply() -> None:
        try:
            widget.setIcon(themed_icon(name, role, size))
            widget.setIconSize(QSize(size, size))
        except RuntimeError:  # the widget was deleted; stop listening
            notifier().changed.disconnect(apply)

    apply()
    notifier().changed.connect(apply)
