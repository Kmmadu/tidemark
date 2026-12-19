"""Page header and empty-state components."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from tidemark.gui import icons
from tidemark.gui.theme import active_tokens, notifier


class PageHeader(QWidget):
    """Large title, one-line description and the page's contextual action(s)."""

    def __init__(self, title: str, subtitle: str = "", actions: list[QWidget] | None = None):
        super().__init__()
        self.title_label = QLabel(title)
        self.title_label.setObjectName("pageTitle")
        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("pageSubtitle")
        self.subtitle_label.setWordWrap(True)

        text = QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(self.title_label)
        text.addWidget(self.subtitle_label)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        row.addLayout(text, 1)
        for a in actions or []:
            row.addWidget(a, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)


class EmptyState(QWidget):
    """Centered icon, headline, explanation and an optional call to action."""

    action_clicked = Signal()

    def __init__(self, icon_name: str = "archive") -> None:
        super().__init__()
        self._icon_name = icon_name
        self._glyph = QLabel()
        self._glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chip = QFrame()
        chip.setObjectName("emptyIcon")
        chip.setFixedSize(56, 56)
        chip_lay = QVBoxLayout(chip)
        chip_lay.setContentsMargins(0, 0, 0, 0)
        chip_lay.addWidget(self._glyph)

        self._title = QLabel("")
        self._title.setObjectName("sectionTitle")
        self._title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body = QLabel("")
        self._body.setObjectName("muted")
        self._body.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body.setWordWrap(True)
        self._body.setFixedWidth(360)
        self._button = QPushButton("")
        self._button.setObjectName("primary")
        self._button.clicked.connect(self.action_clicked)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 32, 24, 32)
        lay.setSpacing(12)
        lay.addStretch(1)
        lay.addWidget(chip, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addSpacing(4)
        lay.addWidget(self._title)
        lay.addWidget(self._body, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addSpacing(4)
        lay.addWidget(self._button, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)

        self._paint_glyph()
        notifier().changed.connect(self._paint_glyph)
        self.set_content("", "")

    def _paint_glyph(self) -> None:
        try:
            pm: QPixmap = icons.pixmap(self._icon_name, active_tokens().accent_text, 26)
            self._glyph.setPixmap(pm)
        except RuntimeError:
            notifier().changed.disconnect(self._paint_glyph)

    def set_content(self, title: str, body: str, action: str | None = None) -> None:
        self._title.setText(title)
        self._body.setText(body)
        self._body.setMinimumHeight(self._body.heightForWidth(360) if body else 0)
        self._body.setVisible(bool(body))
        self._button.setText(action or "")
        self._button.setVisible(bool(action))

    def action_button(self) -> QPushButton:
        return self._button
