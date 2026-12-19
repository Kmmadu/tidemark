"""A slim segmented bar: how many devices are ok / failing / not yet backed up."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from tidemark.gui.theme import active_tokens


class HealthBar(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._ok = self._failed = self._never = 0
        self.setFixedHeight(10)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_counts(self, ok: int, failed: int, never: int) -> None:
        self._ok, self._failed, self._never = ok, failed, never
        self.update()

    def counts(self) -> tuple[int, int, int]:
        return self._ok, self._failed, self._never

    def paintEvent(self, _event) -> None:  # noqa: N802, ANN001 - Qt override
        t = active_tokens()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        rect = QRectF(self.rect())
        painter.setBrush(QColor(t.border))
        painter.drawRoundedRect(rect, 5, 5)
        total = self._ok + self._failed + self._never
        if total == 0:
            return
        painter.setClipPath(self._rounded(rect))
        x = rect.left()
        for count, colour in (
            (self._ok, t.badges["success"][0] if t.dark else "#16A34A"),
            (self._failed, "#EF4444" if t.dark else "#DC2626"),
            (self._never, t.input_border),
        ):
            if not count:
                continue
            w = rect.width() * count / total
            painter.setBrush(QColor(colour))
            painter.drawRect(QRectF(x, rect.top(), w, rect.height()))
            x += w

    @staticmethod
    def _rounded(rect: QRectF):  # noqa: ANN205
        from PySide6.QtGui import QPainterPath

        path = QPainterPath()
        path.addRoundedRect(rect, 5, 5)
        return path
