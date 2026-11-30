"""A minimal, dockable transport for the shared replay head (DESIGN §7.4).

The Timeline window is the full scrubber; this is the always-available player in
the main dashboard, so the head is controllable (play / pause / step / jump to
now) without opening the Timeline. It's a pure controller + view of the shared
`TimeContext` — the app owns the heartbeat that ticks the clock, so this never
double-drives it.
"""

from __future__ import annotations

import time

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy import QtWidgets

_MUTED = "#7f8a99"


class PlayerBar(QtWidgets.QWidget):
    """⏮ step back · ▶/⏸ · ⏭ step forward · ● Now · speed · position readout."""

    def __init__(self, time_context, parent=None):
        super().__init__(parent)
        self.tc = time_context
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(6)
        mk = lambda t, fn, tip="": (b := QtWidgets.QToolButton(text=t),
                                    b.setToolTip(tip), b.clicked.connect(fn), b)[0]
        lay.addWidget(mk("⏮", self._back, "Step back"))
        self._play_btn = mk("▶ Play", self._toggle_play, "Play / pause")
        self._play_btn.setCheckable(True)              # lit while moving (live or replay)
        lay.addWidget(self._play_btn)
        lay.addWidget(mk("⏭", self._fwd, "Step forward"))
        self._now_btn = QtWidgets.QToolButton(text="⦿ Live", checkable=True)
        self._now_btn.setToolTip("Jump to the live edge and follow it")
        self._now_btn.clicked.connect(self._go_live)   # always goes live (never parks)
        lay.addWidget(self._now_btn)
        self._speed = QtWidgets.QComboBox()
        self._speed.addItems(["1×", "4×", "30×", "120×"])
        self._speed.setCurrentText("30×")
        self._speed.currentTextChanged.connect(
            lambda t: setattr(self.tc, "speed", float(t.rstrip("×"))))
        lay.addWidget(self._speed)
        self._slide_btn = QtWidgets.QToolButton(text="⇉ Slide", checkable=True)
        self._slide_btn.setChecked(not self.tc.grow)
        self._slide_btn.setToolTip("Fixed-width window that slides (on) vs grow "
                                   "from a pinned start (off)")
        self._slide_btn.clicked.connect(
            lambda: self.tc.set_grow(not self._slide_btn.isChecked()))
        lay.addWidget(self._slide_btn)
        lay.addStretch(1)
        self._readout = QtWidgets.QLabel("")
        self._readout.setStyleSheet(f"color:{_MUTED};")
        lay.addWidget(self._readout)
        self._tc_unsub = self.tc.subscribe(self._sync)
        self._sync()

    # -- controls (drive the shared head) ------------------------------------
    # Step = half the slide width; shift_to translates the window (keeps its
    # width — in grow mode the anchor moves too) and clamps the front to now.
    def _back(self):
        self.tc.shift_to(self.tc.head - self.tc.width / 2)

    def _fwd(self):
        self.tc.shift_to(self.tc.head + self.tc.width / 2)

    def _toggle_play(self):
        self.tc.pause() if self.tc.moving else self.tc.play()
        self._sync()

    def _go_live(self):
        self.tc.follow_now()          # ⦿ Live is an action: always jump to + follow now
        self._sync()

    # -- view (reflect the shared head) --------------------------------------
    def _sync(self):
        moving = self.tc.moving                          # live counts as playing
        self._play_btn.setText("⏸ Pause" if moving else "▶ Play")
        self._play_btn.setChecked(moving)                # lit while moving
        self._now_btn.blockSignals(True)
        self._now_btn.setChecked(self.tc.following)
        self._now_btn.blockSignals(False)
        txt = f"{self.tc.speed:.0f}×"
        if self._speed.currentText() != txt:
            i = self._speed.findText(txt)
            if i >= 0:
                self._speed.blockSignals(True)
                self._speed.setCurrentIndex(i)
                self._speed.blockSignals(False)
        self._slide_btn.blockSignals(True)
        self._slide_btn.setChecked(not self.tc.grow)
        self._slide_btn.blockSignals(False)
        if self.tc.following:
            self._readout.setText("● LIVE")
            self._readout.setStyleSheet("color:#69db7c; font-weight:600;")
        else:
            dt = time.time() - self.tc.head
            ago = f"−{dt / 60:.1f} min" if dt > 60 else f"−{dt:.0f} s"
            if self.tc.playing:
                self._readout.setText(f"▶ replay {self.tc.speed:.0f}×  ·  {ago}")
            else:
                self._readout.setText(f"⏸ paused  ·  {ago}")
            self._readout.setStyleSheet(f"color:{_MUTED};")

    def closeEvent(self, ev):
        try:
            self._tc_unsub()
        except Exception:
            pass
        super().closeEvent(ev)
