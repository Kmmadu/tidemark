"""A summary card: label, big value, muted sub-label and an optional icon chip."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout

from tidemark.gui.widgets.badge import repolish


class StatCard(QFrame):
    def __init__(self, label: str, sub: str = "", icon: str | None = None) -> None:
        super().__init__()
        self.setObjectName("card")
        self.setMinimumWidth(160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._label = QLabel(label)
        self._label.setObjectName("statLabel")
        self._value = QLabel("—")
        self._value.setObjectName("statValue")
        self._value.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._sub = QLabel(sub)
        self._sub.setObjectName("statSub")
        self._sub.setWordWrap(True)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self._label, 1)
        if icon:
            chip = QFrame()
            chip.setObjectName("statIcon")
            chip.setFixedSize(32, 32)
            glyph = QLabel()
            glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chip_lay = QVBoxLayout(chip)
            chip_lay.setContentsMargins(0, 0, 0, 0)
            chip_lay.addWidget(glyph)
            self._glyph = glyph
            self._glyph_name = icon
            self._paint_glyph()
            from tidemark.gui.theme import notifier
            notifier().changed.connect(self._paint_glyph)
            top.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(4)
        layout.addLayout(top)
        layout.addWidget(self._value)
        layout.addWidget(self._sub)

    def _paint_glyph(self) -> None:
        from tidemark.gui import icons
        from tidemark.gui.theme import active_tokens, notifier
        try:
            self._glyph.setPixmap(
                icons.pixmap(self._glyph_name, active_tokens().accent_text, 18))
        except RuntimeError:
            notifier().changed.disconnect(self._paint_glyph)

    def set_value(self, value: str) -> None:
        self._value.setText(value)
        # Long values (dates, "Needs attention") use a smaller size so they fit.
        self._value.setProperty("compact", "true" if len(value) > 10 else "")
        repolish(self._value)

    def set_sub(self, sub: str) -> None:
        self._sub.setText(sub)

    def set_tone(self, tone: str | None) -> None:
        """Colour the value: ``success``, ``warning``, ``danger`` or None."""
        self._value.setProperty("tone", tone or "")
        repolish(self._value)

    def value_text(self) -> str:
        return self._value.text()
