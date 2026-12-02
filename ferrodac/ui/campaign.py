"""The campaign dialog (DESIGN §8.3): WHEN did this project's measurements happen?

A project is a lens over the global store; its campaign span says which stretch of
that store is this experiment. Start, and either "still measuring" or an end. Qt
only — the model is ``Project.span`` / ``set_span`` (core, Qt-free)."""

from __future__ import annotations

import time

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QDateTime
from qtpy.QtWidgets import (
    QCheckBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from ..core.projects import SPAN_MAX, SPAN_MIN, span_text

_FMT = "yyyy-MM-dd HH:mm"


def _qdt(t: float) -> QDateTime:
    return QDateTime.fromSecsSinceEpoch(int(round(float(t))))     # local time


class CampaignDialog(QDialog):
    """Edit a project's campaign span. ``window_fn`` (optional) returns the current
    timeline window (t0, t1) for the "Use timeline window" button."""

    def __init__(self, name: str, t0=None, t1=None, parent=None, window_fn=None):
        super().__init__(parent)
        self.setWindowTitle(f"Campaign — {name}")
        self.setMinimumWidth(400)
        self._window_fn = window_fn
        now = time.time()
        lay = QVBoxLayout(self)
        intro = QLabel("When did this project's measurements happen? The span is what "
                       "the project remembers of the store's history: switching to a "
                       "finished campaign lands the timeline on it, and an export takes "
                       "exactly this stretch.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#8b95a4;")
        lay.addWidget(intro)

        form = QFormLayout()
        self._start = QDateTimeEdit(_qdt(t0 if t0 else now))
        self._end = QDateTimeEdit(_qdt(t1 if t1 else now))
        for e in (self._start, self._end):
            e.setCalendarPopup(True)
            e.setDisplayFormat(_FMT)
            # only times Project.set_span accepts (core.projects.span_time)
            e.setDateTimeRange(_qdt(SPAN_MIN), _qdt(SPAN_MAX))
        self._open = QCheckBox("Still measuring (no end yet)")
        self._open.setChecked(t1 is None)
        self._end.setEnabled(t1 is not None)
        self._open.toggled.connect(lambda on: self._end.setEnabled(not on))
        form.addRow("Start", self._start)
        form.addRow("End", self._end)
        form.addRow("", self._open)
        lay.addLayout(form)

        row = QHBoxLayout()
        if window_fn is not None:
            b = QPushButton("Use timeline window")
            b.setToolTip("Take the span from the timeline's current window")
            b.clicked.connect(self._from_window)
            row.addWidget(b)
        row.addStretch(1)
        self._preview = QLabel()
        self._preview.setStyleSheet("color:#c7d0db; font-weight:600;")
        row.addWidget(self._preview)
        lay.addLayout(row)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        for e in (self._start, self._end):
            e.dateTimeChanged.connect(self._refresh)
        self._open.toggled.connect(self._refresh)
        self._refresh()

    def _from_window(self) -> None:
        if self._window_fn is None:
            return
        a, b = self._window_fn()
        self._start.setDateTime(_qdt(a))
        self._end.setDateTime(_qdt(b))
        self._open.setChecked(False)

    def values(self) -> tuple:
        """(t0, t1) in epoch seconds; t1 None = still measuring. Reversed → swapped."""
        t0 = float(self._start.dateTime().toSecsSinceEpoch())
        if self._open.isChecked():
            return t0, None
        t1 = float(self._end.dateTime().toSecsSinceEpoch())
        if t1 < t0:
            t0, t1 = t1, t0
        return t0, t1

    def _refresh(self, *_) -> None:
        self._preview.setText(span_text(*self.values()))
