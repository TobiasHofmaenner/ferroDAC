"""The status-bar summary of the charts' completeness (DESIGN §22 I-16).

One flat button in the status bar, fed by ChartCompleteness.on_summary: "✓ All chart
curves loaded" ("✓ Stored chart curves loaded · 2 not checked" when charts hold
curves the check does not count: processor outputs), "Loading chart data 73 %" or
"⚠ 2 charts incomplete — click to retry" (clicking reads the missing data of every
incomplete chart again). Hidden while there is nothing to load: LIVE with every
chart following the live edge (a live chart the user zoomed or panned counts),
playing, no chart with a stored curve. Waterfalls and spectra are not checked (it
says "chart curves").
"""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import QPushButton

from ._common import FLAG_COLOR
from .chartcomplete import COMPLETE, INCOMPLETE

_TIPS = {
    COMPLETE: "Every chart curve drawn from stored data shows all the data this PC "
              "(and the hub, when one is connected) holds for its view, checked "
              "against the list of stretches they hold data for. Not checked: "
              "curves a processor computes while the window replays (each chart's "
              "badge names them), waterfalls and spectra.",
    INCOMPLETE: "Some charts miss data, or could not check it: a read failed and its "
                "retries ran out, or the hub did not answer. Click to read the "
                "missing data again; each chart's badge under its time axis says "
                "which.",
}
_LOADING_TIP = ("The charts are still reading their data: the share of the time "
                "their views hold data for that is drawn so far.")


def _colors(widget) -> dict:
    """The state colours for the status bar's background (the app's dark theme;
    darker ones on a light palette so the text stays readable). Loading takes the
    status bar's own text colour (None)."""
    light = widget.palette().color(QPalette.ColorRole.Window).lightness() > 128
    return {COMPLETE: "#1a7f37" if light else "#3fb950",
            INCOMPLETE: "#b35900" if light else FLAG_COLOR}


class ChartDataStatus(QPushButton):
    """The status bar's chart-data summary; `on_retry()` runs on a click while some
    chart is incomplete."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFlat(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.on_retry = None                      # callback() — set by the app
        self._summary = None
        self._look = None                         # the state its look was set for
        self.clicked.connect(self._clicked)
        self.hide()

    def set_summary(self, summary) -> None:
        """ChartCompleteness.on_summary: (state, percent, incomplete charts[, curves
        not checked]) or None. The look changes with the state only; a new percent
        changes the text."""
        self._summary = summary
        if summary is None:
            self.hide()
            return
        state, pct, bad = summary[:3]
        unchecked = int(summary[3]) if len(summary) > 3 else 0
        if state == COMPLETE and unchecked:
            text = f"✓ Stored chart curves loaded · {unchecked} not checked"
        elif state == COMPLETE:
            text = "✓ All chart curves loaded"
        elif state == INCOMPLETE:
            text = f"⚠ {bad} chart{'s' if bad != 1 else ''} incomplete — click to retry"
        else:
            text = f"Loading chart data {pct} %"
        if self._look != state:
            self._look = state
            color = _colors(self).get(state)
            self.setToolTip(_TIPS.get(state, _LOADING_TIP))
            self.setCursor(Qt.CursorShape.PointingHandCursor if state == INCOMPLETE
                           else Qt.CursorShape.ArrowCursor)
            self.setStyleSheet("QPushButton { border: none; padding: 0 6px;"
                               + (f" color: {color};" if color else "") + " }")
        if self.text() != text:
            self.setText(text)
        self.show()

    def _clicked(self) -> None:
        if self._summary is None or self._summary[0] != INCOMPLETE:
            return
        if self.on_retry is not None:
            self.on_retry()
