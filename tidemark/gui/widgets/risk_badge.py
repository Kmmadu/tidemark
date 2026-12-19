"""Colour-coded badge for a RiskFlag."""

from __future__ import annotations

from tidemark.core.restore_risk_ios import RiskFlag, Severity
from tidemark.gui.widgets.badge import Badge


class RiskBadge(Badge):
    def __init__(self, flag: RiskFlag) -> None:
        super().__init__(flag.code, "danger" if flag.severity is Severity.HIGH else "warning")
        self.setToolTip(flag.message)
