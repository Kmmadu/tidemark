"""Table view and delegates for the redesigned lists.

``TidemarkTable`` turns off grid lines, uses tall rows and tracks the hovered
row. ``PillDelegate`` draws status badges from ``PILLS_ROLE`` while the model's
DisplayRole text stays plain. The QSS item rules still draw the row separator
and selection, because every cell goes through ``CE_ItemViewItem``.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
)

from tidemark.gui.models.roles import PILLS_ROLE
from tidemark.gui.theme import active_tokens

ROW_HEIGHT = 52
PILL_HEIGHT = 24
PILL_GAP = 6
CELL_PAD = 12


class TidemarkTable(QTableView):
    def __init__(self) -> None:
        super().__init__()
        self.hover_row = -1
        self.setMouseTracking(True)
        self.setShowGrid(False)
        self.setAlternatingRowColors(False)
        self.setFrameShape(QTableView.Shape.NoFrame)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header = self.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(48)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setItemDelegate(RowDelegate(self))

    def set_columns(self, spec: dict[int, int | str]) -> None:
        """``{column: width_px | "stretch" | "fit"}``."""
        header = self.horizontalHeader()
        for col, how in spec.items():
            if how == "stretch":
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
            elif how == "fit":
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
            else:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                header.resizeSection(col, int(how))

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        row = self.rowAt(int(event.position().y()))
        if row != self.hover_row:
            self.hover_row = row
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if self.hover_row != -1:
            self.hover_row = -1
            self.viewport().update()
        super().leaveEvent(event)


class RowDelegate(QStyledItemDelegate):
    """Default cell: hover fill, then the normal styled item (text, selection,
    separator)."""

    def _prepared(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> QStyleOptionViewItem:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        view = option.widget
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        if not selected and getattr(view, "hover_row", -1) == index.row():
            painter.fillRect(option.rect, QColor(active_tokens().hover_bg))
        return opt

    @staticmethod
    def _draw_item(painter: QPainter, opt: QStyleOptionViewItem) -> None:
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

    def paint(self, painter, option, index) -> None:  # noqa: ANN001
        self._draw_item(painter, self._prepared(painter, option, index))


def _pill_font(base):  # noqa: ANN001, ANN202
    font = type(base)(base)
    font.setPixelSize(12)
    font.setWeight(font.Weight.DemiBold)
    return font


def pill_rects(
    option_rect: QRect, pills: list[tuple[str, str]], font
) -> list[tuple[QRect, str, str]]:  # noqa: ANN001
    fm = QFontMetrics(font)
    out: list[tuple[QRect, str, str]] = []
    x = option_rect.left() + CELL_PAD
    y = option_rect.top() + (option_rect.height() - PILL_HEIGHT) // 2
    for text, kind in pills:
        w = fm.horizontalAdvance(text) + 20
        out.append((QRect(x, y, w, PILL_HEIGHT), text, kind))
        x += w + PILL_GAP
    return out


class PillDelegate(RowDelegate):
    def paint(self, painter, option, index) -> None:  # noqa: ANN001
        pills = index.data(PILLS_ROLE)
        opt = self._prepared(painter, option, index)
        if not pills:
            self._draw_item(painter, opt)
            return
        opt.text = ""
        opt.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        self._draw_item(painter, opt)

        t = active_tokens()
        font = _pill_font(opt.font)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(option.rect)
        painter.setFont(font)
        for rect, text, kind in pill_rects(option.rect, pills, font):
            fg, bg = t.badges.get(kind, t.badges["neutral"])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(bg))
            painter.drawRoundedRect(rect, PILL_HEIGHT / 2, PILL_HEIGHT / 2)
            painter.setPen(QColor(fg))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.restore()

    def sizeHint(self, option, index) -> QSize:  # noqa: ANN001
        pills = index.data(PILLS_ROLE)
        if not pills:
            return super().sizeHint(option, index)
        rects = pill_rects(QRect(0, 0, 0, ROW_HEIGHT), pills, _pill_font(option.font))
        return QSize(rects[-1][0].right() + CELL_PAD, ROW_HEIGHT)


class ToggleDelegate(PillDelegate):
    """A pill that flips the cell's check state when clicked."""

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: ANN001, N802
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.LeftButton
        ):
            pills = index.data(PILLS_ROLE) or []
            rects = pill_rects(option.rect, pills, _pill_font(option.font))
            if any(r.contains(event.position().toPoint()) for r, _t, _k in rects):
                checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
                new = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
                model.setData(index, new, Qt.ItemDataRole.CheckStateRole)
                return True
        return False
