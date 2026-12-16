"""The status-bar summary of the charts' completeness (DESIGN §22 I-16).

One flat button in the status bar, fed by ChartCompleteness.on_summary: "✓ All chart
data loaded", "Loading chart data 73 %" or "2 charts incomplete — click to retry"
(clicking reads the missing data of every incomplete chart again). Hidden while
there is nothing to load: LIVE, playing, no chart with a stored curve.
"""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QPushButton

from ._common import FLAG_COLOR
from .chartcomplete import COMPLETE, INCOMPLETE

_TIPS = {
    COMPLETE: "Every chart shows all the data the hub and this PC hold for its view "
              "(checked against their coverage).",
    INCOMPLETE: "Some charts miss data the hub or this PC holds: a read failed and "
                "its retries ran out. Click to read the missing data again; each "
                "chart's corner says which.",
}
_LOADING_TIP = ("The charts are still reading their data: the share of the time "
                "their views hold data for that is drawn so far.")


class ChartDataStatus(QPushButton):
    """The status bar's chart-data summary; `on_retry()` runs on a click while some
    chart is incomplete."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFlat(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.on_retry = None                      # callback() — set by the app
        self._summary = None
        self.clicked.connect(self._clicked)
        self.hide()

    def set_summary(self, summary) -> None:
        """ChartCompleteness.on_summary: (state, percent, incomplete charts) or None."""
        self._summary = summary
        if summary is None:
            self.hide()
            return
        state, pct, bad = summary
        if state == COMPLETE:
            text, color = "✓ All chart data loaded", "#3fb950"
        elif state == INCOMPLETE:
            text = f"⚠ {bad} chart{'s' if bad != 1 else ''} incomplete — click to retry"
            color = FLAG_COLOR
        else:
            text, color = f"Loading chart data {pct} %", "#8b949e"
        self.setText(text)
        self.setToolTip(_TIPS.get(state, _LOADING_TIP))
        self.setCursor(Qt.CursorShape.PointingHandCursor if state == INCOMPLETE
                       else Qt.CursorShape.ArrowCursor)
        self.setStyleSheet(f"QPushButton {{ color: {color}; border: none;"
                           " padding: 0 6px; }")
        self.show()

    def _clicked(self) -> None:
        if self._summary is None or self._summary[0] != INCOMPLETE:
            return
        if self.on_retry is not None:
            self.on_retry()
