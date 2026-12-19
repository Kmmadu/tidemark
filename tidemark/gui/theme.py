"""
tidemark.gui.theme
──────────────────
Design tokens, the generated stylesheet and the light/dark switch.

* ``LIGHT`` and ``DARK`` are the only places colours are defined. The QSS, the
  Qt palette, the painted widgets (badges, health bar, icons) and the diff
  colours all read from the active token set.
* The scheme follows the system: ``QStyleHints.colorScheme()`` first, then the
  palette Qt started with. It re-applies live when the system scheme changes
  (where the platform reports it). ``TIDEMARK_THEME=light|dark`` forces a
  scheme, which is what the screenshot tooling and the tests use.
* QSS cannot animate. Hover, pressed and selected states change instantly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from string import Template

from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

ENV_OVERRIDE = "TIDEMARK_THEME"
BADGE_KINDS = ("success", "warning", "danger", "neutral", "info")


# ── colour maths ─────────────────────────────────────────────────────────────

def _rgb(hex_colour: str) -> tuple[int, int, int]:
    h = hex_colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def blend(fg: str, bg: str, alpha: float) -> str:
    """``fg`` laid over ``bg`` at ``alpha`` opacity, as a solid hex colour."""
    f, b = _rgb(fg), _rgb(bg)
    mixed = (round(f[i] * alpha + b[i] * (1 - alpha)) for i in range(3))
    return "#{:02X}{:02X}{:02X}".format(*mixed)


def luminance(hex_colour: str) -> float:
    def chan(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(v) for v in _rgb(hex_colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


# ── tokens ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Tokens:
    name: str
    dark: bool
    bg: str
    panel: str
    panel_alt: str
    input_bg: str
    border: str
    input_border: str
    text: str
    muted: str
    disabled: str
    accent: str          # brand teal #0D9488: logo, focus ring, tints, icons
    accent_text: str     # teal that is readable as text on this scheme
    accent_fill: str     # filled-button background (white text passes AA)
    accent_fill_hover: str
    accent_fill_press: str
    on_accent: str
    accent_soft: str
    select_bg: str
    select_bg_inactive: str
    hover_bg: str
    focus: str
    danger_text: str
    sidebar_bg: str
    badges: dict[str, tuple[str, str]]   # kind -> (foreground, background)


def _light() -> Tokens:
    panel = "#FFFFFF"
    return Tokens(
        name="light", dark=False,
        bg="#F4F7FA", panel=panel, panel_alt="#F1F5F9", input_bg="#FFFFFF",
        border="#E2E8F0", input_border="#8493A8",
        text="#0F172A", muted="#475569", disabled="#94A3B8",
        accent="#0D9488", accent_text="#115E59",
        accent_fill="#0F766E", accent_fill_hover="#115E59", accent_fill_press="#134E4A",
        on_accent="#FFFFFF",
        accent_soft=blend("#0D9488", panel, 0.12),
        select_bg=blend("#0D9488", panel, 0.18),
        select_bg_inactive=blend("#0D9488", panel, 0.10),
        hover_bg=blend("#0F172A", panel, 0.04),
        focus="#0D9488", danger_text="#B91C1C", sidebar_bg=panel,
        badges={
            "success": ("#166534", "#DCFCE7"),
            "warning": ("#92400E", "#FEF3C7"),
            "danger": ("#B91C1C", "#FEE2E2"),
            "neutral": ("#475569", "#E2E8F0"),
            "info": ("#0F766E", "#CCFBF1"),
        },
    )


def _dark() -> Tokens:
    panel = "#1E293B"
    return Tokens(
        name="dark", dark=True,
        bg="#0F172A", panel=panel, panel_alt="#273449", input_bg="#0F172A",
        border="#334155", input_border="#64748B",
        text="#E2E8F0", muted="#94A3B8", disabled="#64748B",
        accent="#0D9488", accent_text="#2DD4BF",
        accent_fill="#0F766E", accent_fill_hover="#115E59", accent_fill_press="#134E4A",
        on_accent="#FFFFFF",
        accent_soft=blend("#0D9488", panel, 0.20),
        select_bg=blend("#0D9488", panel, 0.28),
        select_bg_inactive=blend("#0D9488", panel, 0.16),
        hover_bg=blend("#FFFFFF", panel, 0.05),
        focus="#2DD4BF", danger_text="#FCA5A5", sidebar_bg=panel,
        badges={
            "success": ("#86EFAC", blend("#22C55E", panel, 0.16)),
            "warning": ("#FCD34D", blend("#F59E0B", panel, 0.16)),
            "danger": ("#FCA5A5", blend("#EF4444", panel, 0.18)),
            "neutral": ("#CBD5E1", "#334155"),
            "info": ("#5EEAD4", blend("#0D9488", panel, 0.22)),
        },
    )


LIGHT = _light()
DARK = _dark()
_active: Tokens = LIGHT


def active_tokens() -> Tokens:
    """Tokens currently applied (light until ``apply_theme`` runs)."""
    return _active


def contrast_pairs(t: Tokens) -> list[tuple[str, str, str, float]]:
    """``(label, foreground, background, minimum ratio)`` for every pair the UI
    relies on. The tests assert each one, so a token edit cannot quietly break
    readability."""
    pairs = [
        ("text on background", t.text, t.bg, 4.5),
        ("text on panel", t.text, t.panel, 4.5),
        ("muted on background", t.muted, t.bg, 4.5),
        ("muted on panel", t.muted, t.panel, 4.5),
        ("accent text on panel", t.accent_text, t.panel, 4.5),
        ("accent text on selection", t.accent_text, t.select_bg, 4.5),
        ("text on selection", t.text, t.select_bg, 4.5),
        ("filled button label", t.on_accent, t.accent_fill, 4.5),
        ("filled button label (hover)", t.on_accent, t.accent_fill_hover, 4.5),
        ("danger text on panel", t.danger_text, t.panel, 4.5),
        ("input border on input", t.input_border, t.input_bg, 3.0),
        ("focus ring on panel", t.focus, t.panel, 3.0),
        ("focus ring on background", t.focus, t.bg, 3.0),
    ]
    for kind, (fg, bg) in t.badges.items():
        pairs.append((f"{kind} badge", fg, bg, 4.5))
    return pairs


# ── change notification ──────────────────────────────────────────────────────

class _Notifier(QObject):
    changed = Signal()


_notifier: _Notifier | None = None


def notifier() -> _Notifier:
    """Emits ``changed`` after every ``apply_theme`` so painted widgets and
    icons can refresh."""
    global _notifier
    if _notifier is None:
        _notifier = _Notifier()
    return _notifier


# ── palette ──────────────────────────────────────────────────────────────────

def _palette(t: Tokens) -> QPalette:
    p = QPalette()
    roles = {
        QPalette.ColorRole.Window: t.bg,
        QPalette.ColorRole.WindowText: t.text,
        QPalette.ColorRole.Base: t.input_bg,
        QPalette.ColorRole.AlternateBase: t.panel_alt,
        QPalette.ColorRole.Text: t.text,
        QPalette.ColorRole.Button: t.panel,
        QPalette.ColorRole.ButtonText: t.text,
        QPalette.ColorRole.BrightText: "#FFFFFF",
        QPalette.ColorRole.Highlight: t.accent_fill,
        QPalette.ColorRole.HighlightedText: t.on_accent,
        QPalette.ColorRole.PlaceholderText: t.muted,
        QPalette.ColorRole.ToolTipBase: t.panel_alt,
        QPalette.ColorRole.ToolTipText: t.text,
        QPalette.ColorRole.Link: t.accent_text,
        QPalette.ColorRole.LinkVisited: t.accent_text,
        QPalette.ColorRole.Mid: t.border,
        QPalette.ColorRole.Midlight: t.hover_bg,
        QPalette.ColorRole.Light: t.panel,
        QPalette.ColorRole.Dark: t.border,
        QPalette.ColorRole.Shadow: "#000000",
    }
    for role, colour in roles.items():
        p.setColor(role, QColor(colour))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                 QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(t.disabled))
    return p


# ── stylesheet ───────────────────────────────────────────────────────────────

_QSS = Template("""
QWidget { font-size: 14px; }
QMainWindow, QDialog, QWizard, QWizardPage { background: $bg; color: $text; }
QLabel { background: transparent; color: $text; }
QToolTip {
    background: $panel_alt; color: $text; border: 1px solid $border;
    border-radius: 6px; padding: 6px 8px;
}

/* typography */
QLabel#pageTitle { font-size: 28px; font-weight: 700; }
QLabel#pageSubtitle { color: $muted; font-size: 14px; }
QLabel#sectionTitle { font-size: 16px; font-weight: 600; }
QLabel#title { font-size: 18px; font-weight: 600; }
QLabel#muted { color: $muted; }
QLabel#brandName { font-size: 20px; font-weight: 700; }
QLabel#brandTag { color: $muted; font-size: 12px; }
QLabel#statLabel { color: $muted; font-size: 13px; font-weight: 600; }
QLabel#statValue { font-size: 28px; font-weight: 700; }
QLabel#statValue[compact="true"] { font-size: 20px; padding: 5px 0; }
QLabel#statSub { color: $muted; font-size: 12px; }
$tones

/* surfaces */
QFrame#panel, QFrame#card {
    background: $panel; border: 1px solid $border; border-radius: 12px;
}
QFrame#sidebarPanel { background: $sidebar_bg; border: none; border-right: 1px solid $border; }
QFrame#statIcon { background: $accent_soft; border: none; border-radius: 10px; }
QFrame#emptyIcon { background: $accent_soft; border: none; border-radius: 28px; }
QFrame#rule { background: $border; border: none; max-height: 1px; min-height: 1px; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }

/* badges and notices */
QLabel#badge { border-radius: 10px; padding: 1px 9px; font-size: 12px; font-weight: 600; }
$badges
QFrame#notice { border: none; border-radius: 10px; }
QFrame#notice QLabel { background: transparent; }
$notices

/* inputs */
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit {
    background: $input_bg; color: $text; border: 1px solid $input_border;
    border-radius: 10px; padding: 7px 12px;
    selection-background-color: $accent_fill; selection-color: $on_accent;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus, QTextEdit:focus {
    border: 2px solid $focus; padding: 6px 11px;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    color: $disabled; border-color: $border;
}
QComboBox QAbstractItemView {
    background: $panel; color: $text; border: 1px solid $border; border-radius: 8px;
    padding: 4px; selection-background-color: $select_bg; selection-color: $text;
    outline: 0;
}
QCheckBox { spacing: 8px; background: transparent; }
QCheckBox::indicator { width: 18px; height: 18px; image: url($img_check_off); }
QCheckBox::indicator:hover { image: url($img_check_off_hover); }
QCheckBox::indicator:checked { image: url($img_check_on); }
QCheckBox::indicator:checked:hover { image: url($img_check_on_hover); }
QCheckBox::indicator:disabled { image: url($img_check_off_disabled); }
QSpinBox { padding-right: 30px; }
QSpinBox::up-button, QSpinBox::down-button { subcontrol-origin: border; width: 24px; border: none; background: transparent; }
QSpinBox::up-button { subcontrol-position: top right; margin: 4px 4px 0 0; }
QSpinBox::down-button { subcontrol-position: bottom right; margin: 0 4px 4px 0; }
QSpinBox::up-arrow { image: url($img_chevron_up); width: 10px; height: 10px; }
QSpinBox::down-arrow { image: url($img_chevron); width: 10px; height: 10px; }
QAbstractScrollArea::corner { background: transparent; border: none; }
QComboBox::drop-down { border: none; width: 32px; }
QComboBox::down-arrow { image: url($img_chevron); width: 14px; height: 14px; }

/* buttons */
QPushButton {
    background: $panel; color: $text; border: 1px solid $input_border;
    border-radius: 10px; padding: 8px 16px; font-weight: 600; min-height: 20px;
}
QPushButton:hover { background: $hover_bg; }
QPushButton:pressed { background: $select_bg; }
QPushButton:checked { background: $select_bg; border-color: $accent; }
QPushButton:focus { border: 2px solid $focus; padding: 7px 15px; }
QPushButton:disabled { color: $disabled; background: transparent; border-color: $border; }
QPushButton#primary {
    background: $accent_fill; color: $on_accent; border: 1px solid $accent_fill;
}
QPushButton#primary:hover { background: $accent_fill_hover; border-color: $accent_fill_hover; }
QPushButton#primary:pressed { background: $accent_fill_press; border-color: $accent_fill_press; }
QPushButton#primary:focus { border: 2px solid $text; padding: 7px 15px; }
QPushButton#primary:disabled {
    background: $border; color: $disabled; border-color: $border;
}
QPushButton#danger { color: $danger_text; }
QToolButton#rowAction {
    background: transparent; border: none; border-radius: 8px; padding: 6px;
}
QToolButton#rowAction:hover { background: $select_bg_inactive; }
QToolButton#rowAction:pressed, QToolButton#rowAction:checked { background: $select_bg; }
QToolButton#rowAction:focus { border: 2px solid $focus; padding: 4px; }
QToolButton#rowAction::menu-indicator { image: none; width: 0; }

/* navigation */
QListWidget#sidebar { background: transparent; border: none; outline: 0; }
QListWidget#sidebar::item {
    padding: 0 12px; border-radius: 10px; color: $muted; font-weight: 600;
}
QListWidget#sidebar::item:hover { background: $hover_bg; color: $text; }
QListWidget#sidebar::item:selected { background: $select_bg_inactive; color: $accent_text; }
QListWidget#sidebar::item:selected:active { background: $select_bg; }
QMenuBar { background: $bg; color: $text; }
QMenuBar::item { padding: 6px 10px; border-radius: 6px; background: transparent; }
QMenuBar::item:selected { background: $select_bg; }
QMenu {
    background: $panel; color: $text; border: 1px solid $border;
    border-radius: 10px; padding: 6px;
}
QMenu::item { padding: 8px 20px 8px 12px; border-radius: 6px; }
QMenu::item:selected { background: $select_bg; color: $text; }
QMenu::item:disabled { color: $disabled; }
QMenu::separator { height: 1px; background: $border; margin: 6px 8px; }
QTabWidget::pane { border: none; }
QTabBar::tab {
    background: transparent; color: $muted; padding: 8px 16px; margin-right: 4px;
    border: none; border-bottom: 2px solid transparent; font-weight: 600;
}
QTabBar::tab:hover:!selected { color: $text; }
QTabBar::tab:selected { color: $accent_text; border-bottom: 2px solid $accent; }
QTabBar::tab:focus { background: $hover_bg; }

/* tables */
QTableView {
    background: transparent; color: $text; border: none; outline: 0;
    gridline-color: transparent; alternate-background-color: transparent;
    selection-background-color: $select_bg_inactive; selection-color: $text;
}
QTableView::item { padding: 0 12px 0 9px; border: none; border-bottom: 1px solid $border; }
QTableView::item:selected { background: $select_bg_inactive; color: $text; }
QTableView::item:selected:active { background: $select_bg; color: $text; }
QHeaderView { background: transparent; border: none; }
QHeaderView::section {
    background: transparent; color: $muted; border: none;
    border-bottom: 1px solid $border; padding: 10px 12px; font-size: 12px; font-weight: 600;
}
QTableCornerButton::section { background: transparent; border: none; }

/* misc */
QSplitter::handle { background: transparent; }
QSplitter::handle:horizontal { width: 8px; }
QSplitter::handle:vertical { height: 8px; }
QScrollBar:vertical { background: transparent; width: 12px; margin: 2px; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 2px; }
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {
    background: $input_border; border-radius: 4px; min-height: 28px; min-width: 28px;
}
QScrollBar::handle:hover { background: $muted; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QGroupBox {
    background: transparent; border: 1px solid $border; border-radius: 10px;
    margin-top: 18px; padding: 16px 12px 12px 12px;
}
QGroupBox::title {
    subcontrol-origin: margin; left: 12px; padding: 0 6px; color: $muted; font-weight: 600;
}
QProgressBar {
    background: $border; border: none; border-radius: 4px; min-height: 8px; max-height: 8px;
    text-align: center; color: transparent;
}
QProgressBar::chunk { background: $accent; border-radius: 4px; }
""")


def build_qss(t: Tokens) -> str:
    tones = "\n".join(
        f'QLabel#statValue[tone="{k}"] {{ color: {t.badges[k][0]}; }}'
        for k in ("success", "warning", "danger")
    )
    badges = "\n".join(
        f'QLabel#badge[kind="{k}"] {{ color: {fg}; background: {bg}; '
        f'border: 1px solid {bg}; }}'
        for k, (fg, bg) in t.badges.items()
    )
    notices = "\n".join(
        f'QFrame#notice[kind="{k}"] {{ background: {bg}; }}\n'
        f'QFrame#notice[kind="{k}"] QLabel {{ color: {fg}; }}'
        for k, (fg, bg) in t.badges.items()
    )
    return _QSS.substitute(
        {**t.__dict__, "tones": tones, "badges": badges, "notices": notices,
         **_theme_images(t)}
    )


def _theme_images(t: Tokens) -> dict[str, str]:
    """Indicator and arrow images QSS can only reference by file path. They are
    drawn per theme into a cache folder and rewritten whenever the theme is
    applied."""
    import tempfile
    from pathlib import Path

    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QPainter, QPen, QPixmap

    from tidemark.gui import icons

    root = Path(tempfile.gettempdir()) / f"tidemark-theme-{os.getuid() if hasattr(os, 'getuid') else 0}"
    root.mkdir(mode=0o700, exist_ok=True)

    def box(name: str, fill: str | None, edge: str, tick: bool) -> str:
        pm = QPixmap(36, 36)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(edge), 3))
        painter.setBrush(QColor(fill) if fill else QColor(t.input_bg))
        painter.drawRoundedRect(QRectF(2, 2, 32, 32), 9, 9)
        if tick:
            painter.setPen(QPen(QColor(t.on_accent), 4, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPolyline([QPointF(9, 18.5), QPointF(15, 24.5), QPointF(27, 11.5)])
        painter.end()
        path = root / f"{t.name}-{name}.png"
        pm.save(str(path), "PNG")
        return path.as_posix()

    chevron = root / f"{t.name}-chevron.png"
    icons.pixmap("chevron_down", t.muted, 14, 2.4).save(str(chevron), "PNG")
    up = root / f"{t.name}-chevron-up.png"
    icons.pixmap("chevron_up", t.muted, 10, 2.4).save(str(up), "PNG")
    return {
        "img_chevron_up": up.as_posix(),
        "img_check_off": box("off", None, t.input_border, False),
        "img_check_off_hover": box("off-h", t.hover_bg, t.accent, False),
        "img_check_on": box("on", t.accent_fill, t.accent_fill, True),
        "img_check_on_hover": box("on-h", t.accent_fill_hover, t.accent_fill_hover, True),
        "img_check_off_disabled": box("off-d", None, t.border, False),
        "img_chevron": chevron.as_posix(),
    }


# ── scheme selection and application ─────────────────────────────────────────

_INITIAL_DARK = "tidemark_initial_dark"
_HOOKED = "tidemark_scheme_hooked"


def _resolve_scheme(app: QApplication) -> str:
    forced = os.environ.get(ENV_OVERRIDE, "").strip().lower()
    if forced in ("light", "dark"):
        return forced
    hints = app.styleHints()
    scheme = getattr(hints, "colorScheme", lambda: Qt.ColorScheme.Unknown)()
    if scheme == Qt.ColorScheme.Dark:
        return "dark"
    if scheme == Qt.ColorScheme.Light:
        return "light"
    return "dark" if app.property(_INITIAL_DARK) else "light"


def apply_theme(app: QApplication, scheme: str | None = None) -> None:
    """Apply tokens, palette and stylesheet; safe to call repeatedly."""
    global _active
    if app.property(_INITIAL_DARK) is None:
        # Read before we replace the palette: it is the only system signal on
        # platforms whose Qt build does not report a colour scheme.
        window = app.palette().color(QPalette.ColorRole.Window)
        app.setProperty(_INITIAL_DARK, window.lightness() < 128)
    mode = scheme or _resolve_scheme(app)
    tokens = DARK if mode == "dark" else LIGHT
    if app.style().objectName().lower() != "fusion":
        app.setStyle("Fusion")
    app.setPalette(_palette(tokens))
    app.setStyleSheet(build_qss(tokens))
    _active = tokens
    if not app.property(_HOOKED):
        app.setProperty(_HOOKED, True)
        signal = getattr(app.styleHints(), "colorSchemeChanged", None)
        if signal is not None:
            signal.connect(lambda *_: apply_theme(app))
    notifier().changed.emit()


def diff_colors(app: QApplication | None = None) -> tuple[QColor, QColor]:
    """Return ``(add_colour, remove_colour)`` tuned for the active theme."""
    if _active.dark:
        return QColor("#2e5d34"), QColor("#6b2f2f")
    return QColor("#d7f5d7"), QColor("#f7d7d7")
