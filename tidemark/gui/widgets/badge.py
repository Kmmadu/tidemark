"""Badges, notices and an eliding label, plus the status vocabulary."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QWidget

from tidemark.gui.theme import active_tokens

# status value -> (label, badge kind)
RUN_STATUS: dict[str, tuple[str, str]] = {
    "success": ("Success", "success"),
    "unchanged": ("Unchanged", "neutral"),
    "failed": ("Failed", "danger"),
}
NEVER_RUN: tuple[str, str] = ("Never run", "neutral")

SNAPSHOT_KIND: dict[str, tuple[str, str]] = {
    "normal": ("Backup", "info"),
    "pre_restore": ("Pre-restore", "warning"),
}
REDACTED: tuple[str, str] = ("Redacted", "warning")


def run_status_pill(status: str | None) -> tuple[str, str]:
    return RUN_STATUS.get(status or "", NEVER_RUN)


def snapshot_pills(kind: str, redacted: bool) -> list[tuple[str, str]]:
    pills = [SNAPSHOT_KIND.get(kind, (kind.replace("_", " ").title(), "neutral"))]
    if redacted:
        pills.append(REDACTED)
    return pills


def repolish(widget: QWidget) -> None:
    """Re-evaluate QSS after a dynamic property changed."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


class Badge(QLabel):
    """A small coloured pill, painted from the active theme tokens (QSS cannot
    reliably round a QLabel's background)."""

    def __init__(self, text: str = "", kind: str = "neutral") -> None:
        super().__init__(text)
        self.setObjectName("badge")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._kind = kind
        self.setProperty("kind", kind)

    def kind(self) -> str:
        return self._kind

    def set_kind(self, kind: str) -> None:
        self._kind = kind
        self.setProperty("kind", kind)
        self.update()

    def set_pill(self, pill: tuple[str, str]) -> None:
        self.setText(pill[0])
        self.set_kind(pill[1])
        self.updateGeometry()

    def _font(self):  # noqa: ANN202
        font = self.font()
        font.setPixelSize(12)
        font.setWeight(font.Weight.DemiBold)
        return font

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(QFontMetrics(self._font()).horizontalAdvance(self.text()) + 20, 24)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return self.sizeHint()

    def paintEvent(self, _event) -> None:  # noqa: N802, ANN001 - Qt override
        t = active_tokens()
        fg, bg = t.badges.get(self._kind, t.badges["neutral"])
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(self.rect(), self.height() / 2, self.height() / 2)
        painter.setPen(QColor(fg))
        painter.setFont(self._font())
        painter.drawText(self.rect(), int(Qt.AlignmentFlag.AlignCenter), self.text())


class ElidedLabel(QLabel):
    """Single-line label that shows ``…`` instead of forcing the layout wider."""

    def __init__(self, text: str = "", object_name: str | None = None) -> None:
        super().__init__()
        if object_name:
            self.setObjectName(object_name)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt override
        self._full = text
        self.setToolTip(text)
        super().setText(text)
        self.updateGeometry()

    def text(self) -> str:
        return self._full

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, _event) -> None:  # noqa: N802, ANN001 - Qt override
        painter = QPainter(self)
        fm = QFontMetrics(self.font())
        shown = fm.elidedText(self._full, Qt.TextElideMode.ElideRight, self.width())
        painter.setPen(self.palette().windowText().color())
        painter.setFont(self.font())
        painter.drawText(self.rect(), int(self.alignment()), shown)


class Notice(QFrame):
    """An inline message strip (info / warning / danger). Hidden until shown."""

    def __init__(self, kind: str = "info") -> None:
        super().__init__()
        self.setObjectName("notice")
        self._label = QLabel("")
        self._label.setWordWrap(True)
        self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.addWidget(self._label, 1)
        self.set_kind(kind)
        self.setVisible(False)

    def set_kind(self, kind: str) -> None:
        self.setProperty("kind", kind)
        repolish(self)
        repolish(self._label)

    def setText(self, text: str) -> None:  # noqa: N802 - mirrors QLabel
        self._label.setText(text)

    def text(self) -> str:
        return self._label.text()
