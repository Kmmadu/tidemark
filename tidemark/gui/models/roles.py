"""Custom item-data roles shared by the table models and delegates."""

from PySide6.QtCore import Qt

# list[tuple[str, str]] of (label, badge kind) drawn as pills in a cell.
# DisplayRole keeps the plain text so tests, copy and screen readers still work.
PILLS_ROLE = Qt.ItemDataRole.UserRole + 10
