"""Timeline view — the video-editor history browser on real data (DESIGN §7.4).

An additive window (doesn't touch the live dashboard): a left source list, a
coverage **finder ribbon** with a draggable window + playhead, query-driven
charts, and a transport. Everything reads through the **resolver** (live RAM ring
+ durable store), so browse → play → live is one continuum on real acquired data.

Scalar sources for now; the prototype proved the rest of the modalities.
"""

from __future__ import annotations

import html
import json
import logging
import math
import time
from collections.abc import Callable

import numpy as np
import pyqtgraph as pg
from qtpy import QtCore, QtGui, QtWidgets

from ._common import app_settings, clock_text, color_for, recording_entry
from ._common import fit_name as _fit_name

log = logging.getLogger("ferrodac.timeline")

_BG = "#161620"
_PANEL = "#1e1e2a"
_FG = "#c7d0db"
_MUTED = "#7f8a99"
_ACCENT = "#4dabf7"


def _label(key: str) -> str:
    return key.rsplit("/", 1)[-1]            # show the source id, not the full path


def _wf_cmap():
    return pg.ColorMap([0.0, 0.5, 1.0],
                       [(12, 10, 40), (190, 50, 90), (255, 235, 130)])


# the ~30 px navigation ribbon is the ONE legitimate midline consumer — see the
# shared decimation policy (store/decimate.py, §22 I-10) for why charts never use it
from ..store.decimate import envelope_midline as _envelope_midline  # noqa: E402


def _alive(widget) -> bool:
    """False once a widget's underlying C++ object is gone. Async ReadService
    results deliver on the GUI thread but AFTER an arbitrary delay — the Timeline
    may have been torn down or its rows rebuilt meanwhile, and touching a dead
    QGraphics object raises 'Internal C++ object already deleted'. Every async
    callback here must check its target first and drop stale deliveries."""
    if widget is None:
        return False
    try:
        from shiboken6 import isValid                # PySide6
        return bool(isValid(widget))
    except ImportError:
        pass
    for mod in ("PyQt6.sip", "PyQt5.sip", "sip"):    # PyQt variants
        try:
            import importlib
            sip = importlib.import_module(mod)
            return not sip.isdeleted(widget)
        except Exception:                            # noqa: BLE001
            continue
    return True                                      # unknown binding → assume alive


def _over_time(plot, scene_pos) -> bool:
    """True when a scene point lies over the plot's time span (horizontally inside
    its data area), not over the name or value column at its left or right — a
    time read there would be one off the visible span."""
    r = plot.getPlotItem().getViewBox().sceneBoundingRect()
    return r.left() <= scene_pos.x() <= r.right()


def _tail_of(name: str, tails) -> str:
    """The end of ``name`` that tells its device from another of the same name."""
    return max((t for t in tails if name.endswith(t)), key=len, default="")


class _NameDelegate(QtWidgets.QStyledItemDelegate):
    """Draws the channel list's names. One that ends in what tells its device from
    another of the same name ("… (COM6)") is shortened to the list's width before that
    end: cut off at the list's edge, the two devices' rows would read alike. When the
    channel's own name does not fit beside it, it goes on a second line. Any other name
    is drawn as it always was."""

    def __init__(self, view, tails: Callable[[], "set[str]"]):
        super().__init__(view)
        self._view = view
        self._tails = tails

    def initStyleOption(self, option, index):  # noqa: N802 — Qt override
        super().initStyleOption(option, index)
        name, tail = option.text, _tail_of(option.text, self._tails())
        if not tail:
            return
        fm = option.fontMetrics
        beside = (self._view.style().sizeFromContents(      # check box and padding
            QtWidgets.QStyle.ContentsType.CT_ItemViewItem, option, QtCore.QSize(),
            self._view).width() - fm.horizontalAdvance(name))
        room = max(1, self._view.viewport().width() - beside)
        channel = name.removesuffix(tail).partition(" · ")[0]
        if fm.horizontalAdvance(channel + tail) <= room:
            option.text = _fit_name(fm, name, room, (tail,))
        else:
            option.text = "\u2028".join((              # Qt's line separator
                _fit_name(fm, name.removesuffix(tail), room),
                _fit_name(fm, tail.strip(), room)))


class CpuBars(QtWidgets.QWidget):
    """One mini bar per logical core (green/amber/red by load)."""

    def __init__(self):
        super().__init__()
        self._vals = []
        self.setFixedSize(200, 22)

    def set_vals(self, vals):
        self._vals = list(vals)
        self.update()

    def paintEvent(self, _e):
        p = QtGui.QPainter(self)
        n = max(1, len(self._vals))
        w = self.width() / n
        for i, v in enumerate(self._vals):
            h = self.height() * min(100.0, v) / 100.0
            col = "#69db7c" if v < 60 else "#ffa94d" if v < 88 else "#ff6b6b"
            p.fillRect(QtCore.QRectF(i * w + 0.5, self.height() - h, w - 1, h),
                       QtGui.QColor(col))
        p.end()


class PerfStrip(QtWidgets.QWidget):
    """Always-on HUD: per-core CPU, RAM (+free), this app's own usage, and the
    live playback rate — requested vs *actually achieved* (the 'can I replay
    this in realtime?' readout that matters once tracks get dense)."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(28)
        self.setStyleSheet(f"background:{_PANEL};")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(10, 2, 10, 2)
        lay.setSpacing(14)
        self._ps = None
        try:
            import psutil
            self._ps = psutil
            self._proc = psutil.Process()
            psutil.cpu_percent(percpu=True)          # prime the deltas
            self._proc.cpu_percent()
        except Exception:
            pass
        lay.addWidget(self._lbl("CPU"))
        self.bars = CpuBars()
        lay.addWidget(self.bars)
        self.ram = self._lbl("RAM —")
        lay.addWidget(self.ram)
        self.app = self._lbl("app —")
        lay.addWidget(self.app)
        lay.addStretch(1)
        self.play = self._lbl("● live")
        self.play.setStyleSheet(f"color:{_ACCENT}; font-weight:600;")
        lay.addWidget(self.play)
        self._timer = QtCore.QTimer(self, interval=1000)
        self._timer.timeout.connect(self.refresh_res)
        self._timer.start()
        self.refresh_res()

    def _lbl(self, t):
        l = QtWidgets.QLabel(t)
        l.setStyleSheet(f"color:{_MUTED};")
        return l

    def refresh_res(self):
        if self._ps is None:
            self.ram.setText("RAM — (pip install psutil)")
            return
        self.bars.set_vals(self._ps.cpu_percent(percpu=True))
        vm = self._ps.virtual_memory()
        self.ram.setText(f"RAM {vm.used/1e9:.1f}/{vm.total/1e9:.0f} GB "
                         f"({vm.percent:.0f}%) · {vm.available/1e9:.1f} free")
        self.app.setText(f"app {self._proc.cpu_percent():.0f}% cpu · "
                         f"{self._proc.memory_info().rss/1e6:.0f} MB")

    def set_play(self, text):
        self.play.setText(text)


class DateJumpDialog(QtWidgets.QDialog):
    """Pick a day or a From–To range; days with recordings are tinted (GitHub-
    contribution style). Apply → the caller jumps the head there."""

    def __init__(self, earliest, latest, densities, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jump to date")
        import datetime as _dt
        lay = QtWidgets.QVBoxLayout(self)
        self.cal = QtWidgets.QCalendarWidget()
        self.cal.setGridVisible(True)
        y0 = _dt.date.fromtimestamp(earliest)
        today = _dt.date.fromtimestamp(latest)
        self.cal.setMinimumDate(QtCore.QDate(y0.year, y0.month, y0.day))
        self.cal.setMaximumDate(QtCore.QDate(today.year, today.month, today.day))
        for d, inten in densities.items():                   # tint recording-days
            fmt = QtGui.QTextCharFormat()
            fmt.setBackground(QtGui.QColor(40, int(70 + 150 * inten), 95))
            fmt.setForeground(QtGui.QColor("#ffffff"))
            self.cal.setDateTextFormat(QtCore.QDate(d.year, d.month, d.day), fmt)
        lay.addWidget(self.cal)
        row = QtWidgets.QHBoxLayout()
        self.frm = QtWidgets.QDateEdit(calendarPopup=True)
        self.to = QtWidgets.QDateEdit(calendarPopup=True)
        for e in (self.frm, self.to):
            e.setDisplayFormat("yyyy-MM-dd")
            e.setDateRange(self.cal.minimumDate(), self.cal.maximumDate())
        row.addWidget(QtWidgets.QLabel("From"))
        row.addWidget(self.frm)
        row.addWidget(QtWidgets.QLabel("To"))
        row.addWidget(self.to)
        row.addStretch(1)
        lay.addLayout(row)
        self.cal.clicked.connect(lambda d: (self.frm.setDate(d), self.to.setDate(d)))
        sel = self.cal.selectedDate()
        self.frm.setDate(sel); self.to.setDate(sel)
        bb = QtWidgets.QDialogButtonBox()
        bb.addButton("Apply", QtWidgets.QDialogButtonBox.AcceptRole)
        bb.addButton(QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def epoch_range(self):
        d0, d1 = self.frm.date(), self.to.date()
        if d1 < d0:
            d0, d1 = d1, d0
        t0 = QtCore.QDateTime(d0, QtCore.QTime(0, 0)).toSecsSinceEpoch()
        t1 = QtCore.QDateTime(d1.addDays(1), QtCore.QTime(0, 0)).toSecsSinceEpoch()
        return float(t0), float(t1)


class _TagMenu(QtCore.QObject):
    """*Add tag at <time>…* and *Add recording at <time>…* on a right-click over a
    Timeline plot (the ribbon, a preview): their ViewBox menus are off, so the
    click is taken from the scene and a small menu is shown for the x under the
    cursor. The entries call ``owner.on_add_tag(t)`` — the app's tag dialog — and
    ``owner.on_add_recording(t, visible)`` — its recording dialog, ``visible`` the
    time span this plot shows; each is left out until the app wires it (the window
    is also built in tests without an app)."""

    def __init__(self, plot, owner):
        super().__init__(plot)
        self.plot = plot
        self.owner = owner
        plot.scene().sigMouseClicked.connect(self._click)

    def time_at(self, scene_pos) -> float:
        return float(self.plot.getPlotItem().getViewBox().mapSceneToView(scene_pos).x())

    def visible(self) -> "float | None":
        """The time span the plot shows (None without one)."""
        try:
            lo, hi = self.plot.getPlotItem().getViewBox().viewRange()[0]
        except (AttributeError, IndexError, TypeError, ValueError):
            return None
        span = float(hi) - float(lo)
        return span if span > 0 else None

    def menu(self, t: float):
        """The menu for data time ``t`` (None while unwired)."""
        cb = getattr(self.owner, "on_add_tag", None)
        rec_cb = getattr(self.owner, "on_add_recording", None)
        if cb is None and rec_cb is None:
            return None
        menu = QtWidgets.QMenu(self.plot)
        menu.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setToolTipsVisible(True)
        if cb is not None:
            act = menu.addAction(f"Add tag at {clock_text(t)}…")
            if act is not None:
                act.triggered.connect(lambda _=False: cb(float(t)))
        if rec_cb is not None:
            visible = self.visible()
            text, enabled, tip = recording_entry(float(t), visible)
            rec = menu.addAction(text)
            if rec is not None:
                rec.setEnabled(enabled)
                rec.setToolTip(tip)
                rec.triggered.connect(lambda _=False: rec_cb(float(t), visible))
        return menu

    def _click(self, ev):
        if ev.button() != QtCore.Qt.MouseButton.RightButton or ev.double():
            return
        if not _over_time(self.plot, ev.scenePos()):   # a name or value column
            return
        try:
            t = self.time_at(ev.scenePos())
        except (AttributeError, TypeError, ValueError):
            return
        menu = self.menu(t)
        if menu is None:
            return
        ev.accept()
        menu.popup(ev.screenPos().toPoint())


class _RowGutter(pg.AxisItem):
    """The ribbon's left label column (request #21): each row's name beside its
    bars, never over them, in the row's colour and cut with "…" to the column's
    width (`_fit_name`: the device part first). Hovering a name shows it in full
    with its source id; an up/down wheel turn over the names scrolls the rows
    (over the bars the wheel still zooms time). It is the plot's left axis, so it
    follows the rows' y range by itself."""

    _PAD = 6                                  # px of air left and right of a name

    def __init__(self):
        super().__init__("left")
        self._rows: list = []                 # (y centre, text, colour, tip)
        self.tails: "set[str]" = set()        # name ends that are never cut (fit_name)
        self.on_wheel: "Callable[[float], object] | None" = None   # set by the ribbon
        self.setStyle(tickLength=0)           # no ticks: nothing reaches into the plot
        self.setAcceptHoverEvents(True)

    def set_rows(self, rows) -> None:
        self._rows = list(rows)
        self.update()

    def _frame(self):
        """(local rect, y range low, high), or None while it has no size/range."""
        b = self.mapRectFromParent(self.geometry())
        lo, hi = (float(v) for v in self.range)
        if b.height() <= 0 or hi <= lo:
            return None
        return b, lo, hi

    def row_at(self, y_local: float):
        """The (y, text, colour, tip) row under local y, or None."""
        fr = self._frame()
        if fr is None:
            return None
        b, lo, hi = fr
        v = hi - (y_local - b.top()) / b.height() * (hi - lo)
        for row in self._rows:
            if row[0] - 0.5 <= v < row[0] + 0.5:
                return row
        return None

    def shown(self) -> list:
        """The names drawn now, top to bottom, as painted (cut to the width)."""
        fr = self._frame()
        if fr is None:
            return []
        b, lo, hi = fr
        fm = QtGui.QFontMetrics(self.font())
        w = max(1, int(b.width()) - 2 * self._PAD)
        return [_fit_name(fm, text, w, self.tails)
                for y, text, _c, _t in sorted(self._rows, key=lambda r: -r[0])
                if lo <= y <= hi]

    def paint(self, p, opt, widget):
        fr = self._frame()
        if fr is None:
            return
        b, lo, hi = fr
        p.setClipRect(b)
        p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
        p.setPen(QtGui.QColor("#2c2c3a"))                 # the column's right edge
        x = b.right() - 1.0
        p.drawLine(QtCore.QPointF(x, b.top()), QtCore.QPointF(x, b.bottom()))
        p.setFont(self.font())
        fm = QtGui.QFontMetrics(self.font())
        w = max(1, int(b.width()) - 2 * self._PAD)
        h = float(fm.height())
        for y, text, colour, _tip in self._rows:
            if y < lo - 1 or y > hi + 1:
                continue
            py = b.top() + (hi - y) / (hi - lo) * b.height()
            p.setPen(QtGui.QColor(colour))
            p.drawText(QtCore.QRectF(b.left() + self._PAD, py - h, w, 2 * h),
                       int(QtCore.Qt.AlignmentFlag.AlignLeft
                           | QtCore.Qt.AlignmentFlag.AlignVCenter),
                       _fit_name(fm, text, w, self.tails))

    def hoverEvent(self, ev):
        if ev.isExit():
            self.setToolTip("")
            return
        row = self.row_at(ev.pos().y())
        self.setToolTip(row[3] if row is not None else "")

    def wheelEvent(self, event):
        if (self.on_wheel is None                     # a sideways swipe (tilt wheel,
                or event.orientation() != QtCore.Qt.Orientation.Vertical):  # touchpad)
            event.ignore()                            # scrolls no rows
            return
        self.on_wheel(float(event.delta()))
        event.accept()

    def mouseDragEvent(self, event):
        event.ignore()                        # the rows' y range is the scroll bar's

    def mouseClickEvent(self, event):
        event.ignore()


class Ribbon(pg.PlotWidget):
    """Per-source coverage tracks + a draggable window region + playhead.

    Every row keeps a fixed height (`row_px`) however many there are: the y range
    is derived from the plot's pixel height, the rows sit at the top, and when they
    do not fit, `vbar` (a scroll bar the window places beside the ribbon, in
    `scroll_column()`) and the wheel over the names scroll them. The names live in
    a left column (`_RowGutter`), so they never cover the bars."""

    ROW_PX = 22                    # a row's least height in px: rows never squeeze
    _ROW_AIR = 4                   # px a row is taller than a name (larger fonts)
    _GUTTER_MIN, _GUTTER_MAX = 90, 200       # the name column's width bounds (px)
    _GUTTER_TAIL = 100                       # … and what " (COM6)" ends may add to it
    _WHEEL_ROWS = 3                # rows scrolled per wheel notch over the names

    windowPreview = QtCore.Signal(float, float)         # live, during a drag (cheap)
    windowChanged = QtCore.Signal(float, float, str)    # release: mode front|back|move
    recenter = QtCore.Signal(float)

    # the window can't be dragged narrower than this fraction of the VISIBLE span,
    # so head & tail never collapse onto one line — but it's zoom-relative, so
    # zooming in shrinks the floor and you can always make a finer window.
    _MIN_WIN_FRAC = 0.03

    # ambient-video coverage lane style (§9.3 phase 2): one violet, translucent
    # hatch-like band per camera BELOW the scalar rows, visually distinct from the
    # source-coloured scalar data-coverage bars.
    _VIDEO_HUE = (151, 117, 250)         # violet — "video exists here"

    def __init__(self, sources, cover, t0, t1, names=None,
                 cameras=None, video_cover=None, tails=()):
        gutter = _RowGutter()
        super().__init__(axisItems={"bottom": pg.DateAxisItem(orientation="bottom"),
                                    "left": gutter})
        self.setBackground(_PANEL)
        self.setMenuEnabled(False)
        self.setMouseEnabled(x=True, y=False)
        self.hideButtons()
        self._gutter = gutter
        gutter.tails = set(tails)
        gutter.on_wheel = self._wheel_rows
        # one row's height: 22 px, more where a large (accessibility) font would
        # make neighbouring names touch
        self.row_px = max(self.ROW_PX, QtGui.QFontMetrics(gutter.font()).height()
                          + self._ROW_AIR)
        # rows scroll by y range; the window lays this bar out beside the ribbon
        # (a child until then, so showing it never opens a window of its own)
        self.vbar = QtWidgets.QScrollBar(QtCore.Qt.Orientation.Vertical, self)
        self.vbar.setToolTip("Scroll the channel rows (or turn the mouse wheel "
                             "over the channel names)")
        self.vbar.setSingleStep(self.row_px)
        self.vbar.hide()
        self.vbar.valueChanged.connect(self._on_vbar)
        self._vbar_col = None                # its column, once the window asks
        self._scroll_px = 0.0                # how far the rows are scrolled down
        # a short note over the rows when there are none to show (a search that
        # matches nothing must not read as "no data"); clicks pass through it
        self._hint = QtWidgets.QLabel(self)
        self._hint.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._hint.setWordWrap(True)
        self._hint.setStyleSheet(f"color:{_MUTED}; background:transparent;")
        self._hint.setAttribute(
            QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._hint.hide()
        self._names = names or {}
        self._labels = []                    # (text, y, colour, tip) per source row
        self._bars = {}                      # source key -> its ONE BarGraphItem
        self._bar_state = {}                 # source key -> (y, intervals) last drawn
        self._region_ref = (t0, t1)          # last-set region (for edge detection)
        self._rows = list(sources)
        # video lanes (cameras) live in a band at NEGATIVE y below the scalar rows
        self._video_rows = list(cameras or [])
        self._video_cover = dict(video_cover or {})
        self._video_bars = {}                # camera -> its ONE BarGraphItem
        self._video_bar_state = {}           # camera -> (y, intervals) last drawn
        self._video_labels = []
        # the active project's campaign span (DESIGN §8.3): a faint labelled band
        # behind the window region, so the scrubber shows where this experiment
        # lives in the store's history. (t0, t1|None, label) or None.
        self._campaign = None
        self._campaign_item = None
        self._campaign_label = None
        self._label_rows()
        self._draw_bars(cover)
        self._draw_video_lanes()
        self._apply_yrange()
        self.region = pg.LinearRegionItem(brush=(77, 171, 247, 40),
                                           hoverBrush=(77, 171, 247, 70))
        self.region.setZValue(10)
        self.addItem(self.region)
        self.region.sigRegionChanged.connect(self._on_region)
        self.region.sigRegionChangeFinished.connect(self._on_region_done)
        self.head = pg.InfiniteLine(angle=90, movable=False,
                                    pen=pg.mkPen("#ff6b6b", width=2))
        self.head.setZValue(20)
        self.addItem(self.head)
        self.now_line = pg.InfiniteLine(                  # the live edge
            angle=90, movable=False, pen=pg.mkPen("#69db7c", width=1,
            style=QtCore.Qt.DashLine), label="live",
            labelOpts={"position": 0.04, "color": "#69db7c"})
        self.now_line.setZValue(15)
        self.addItem(self.now_line)
        self._now_t = t1
        self.setXRange(t0, t1, padding=0.02)
        self.set_now(t1)
        self.set_window(t0, t1)
        self.scene().sigMouseClicked.connect(self._click)
        vb = self.getPlotItem().getViewBox()
        vb.sigXRangeChanged.connect(self._reflow)
        vb.sigYRangeChanged.connect(self._reflow)   # the campaign label pins to the top
        vb.sigResized.connect(self._apply_yrange)   # a taller plot shows more rows
        vb.sigResized.connect(self._fit_overlays)   # scroll bar + note follow it
        self._reflow()

    def _sync_bar_rows(self, rows, cover, items, state, y_of, style) -> None:
        """Bring one BarGraphItem per row in line with `cover` (row -> [(a, b)]).
        Each row's intervals live in ONE item as arrays, never one item per
        interval (20 rows x 1000 intervals rebuilt as 20k items took about a
        minute per change). Rows that left `rows` lose their item; a row whose
        (y, intervals) is unchanged is skipped; otherwise its item is created
        once (`style(row)` gives its brush/pen) or updated in place via setOpts.
        A row with no intervals keeps a hidden item: an empty BarGraphItem has a
        (0,0) bounding rect."""
        keep = set(rows)
        for gone in [k for k in items if k not in keep]:
            self.removeItem(items.pop(gone))
            state.pop(gone, None)
        for i, row in enumerate(rows):
            y = y_of(i)
            ivs = tuple((float(a), float(b)) for a, b in cover.get(row, ()))
            if row in items and state.get(row) == (y, ivs):
                continue
            arr = np.asarray(ivs, dtype=float).reshape(-1, 2)
            opts = dict(x0=arr[:, 0], width=np.maximum(arr[:, 1] - arr[:, 0], 1.0),
                        y0=np.full(len(ivs), y + 0.15), height=0.5)
            item = items.get(row)
            if item is None:
                item = pg.BarGraphItem(**opts, **style(row))
                self.addItem(item)
                items[row] = item
            else:
                item.setOpts(**opts)
            item.setVisible(bool(ivs))
            state[row] = (y, ivs)

    def _draw_bars(self, cover):
        """Sync the per-source coverage bars (one item per source row) — called
        on open, whenever live data extends coverage (so the tracks grow with
        the data) and when the rows change."""
        n = len(self._rows)
        self._sync_bar_rows(self._rows, cover, self._bars, self._bar_state,
                            lambda i: n - 1 - i,
                            lambda key: {"brush": color_for(key),  # its source colour
                                         "pen": None})

    def set_coverage(self, cover):
        self._draw_bars(cover)

    # -- video lanes (§9.3 phase 2) -------------------------------------------
    def _video_y(self, j: int) -> float:
        """y of video lane j — a band directly below the scalar rows (negative)."""
        return -1.0 - j

    def _plot_px(self) -> float:
        """The plot area's height in pixels (0 before it is laid out)."""
        return float(self.getPlotItem().getViewBox().height())

    def _apply_yrange(self, *_) -> None:
        """Show the rows at `row_px` each, top-aligned, scrolled down by
        `_scroll_px`; size the scroll bar (hidden while every row fits). Rows
        occupy [y, y+1): source rows y = n-1 .. 0, camera lanes y = -1, -2, ...
        Before the plot has a height (not laid out yet) every row is shown."""
        top = float(len(self._rows))
        total = len(self._rows) + len(self._video_rows)
        px = self._plot_px()
        if px <= 1.0:                                # not laid out: show them all
            self._scroll_px = overflow = 0.0
            hi, span = top, float(max(1, total))
        else:
            overflow = max(0.0, total * self.row_px - px)
            self._scroll_px = min(max(0.0, self._scroll_px), overflow)
            hi, span = top - self._scroll_px / self.row_px, px / self.row_px
        self.setYRange(hi - span, hi, padding=0)
        self._sync_vbar(overflow, px)

    def _sync_vbar(self, overflow: float, page: float) -> None:
        bar = self.vbar
        bar.blockSignals(True)
        bar.setRange(0, int(np.ceil(overflow)))
        bar.setPageStep(max(1, int(page)))
        bar.setValue(int(round(self._scroll_px)))
        bar.blockSignals(False)
        bar.setVisible(overflow > 0.5)

    def scroll_column(self) -> QtWidgets.QVBoxLayout:
        """`vbar` in a column for the window to lay out beside the ribbon; its
        margins keep the bar level with the rows (not the time axis below them)."""
        if self._vbar_col is None:
            col = QtWidgets.QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(0)
            col.addWidget(self.vbar)
            self._vbar_col = col
            self._fit_overlays()
        return self._vbar_col

    def _plot_rect(self) -> QtCore.QRect:
        """The rows' area (the plot, without the name column and time axis) in
        this widget's pixels."""
        pi = self.getPlotItem()
        if pi is None:                       # torn down
            return QtCore.QRect()
        r = pi.getViewBox().sceneBoundingRect()
        a = self.mapFromScene(r.topLeft())
        b = self.mapFromScene(r.bottomRight())
        return QtCore.QRect(a, b - QtCore.QPoint(1, 1))

    def _fit_overlays(self, *_) -> None:
        """Line the scroll bar's column and the note up with the rows' area."""
        r = self._plot_rect()
        if self._vbar_col is not None:
            top, bottom = max(0, r.top()), max(0, self.height() - r.bottom() - 1)
            m = self._vbar_col.contentsMargins()
            if (m.top(), m.bottom()) != (top, bottom):
                self._vbar_col.setContentsMargins(0, top, 0, bottom)
        self._hint.setGeometry(r.adjusted(12, 0, -12, 0))

    def set_hint(self, text: str) -> None:
        """Show `text` over the rows' area ("" hides it)."""
        self._hint.setText(text)
        self._hint.setVisible(bool(text))
        self._fit_overlays()

    def hint(self) -> str:
        """The note shown over the rows now ("" if none)."""
        return self._hint.text() if not self._hint.isHidden() else ""

    def _on_vbar(self, value) -> None:
        self._scroll_px = float(value)
        self._apply_yrange()

    def _wheel_rows(self, delta: float) -> None:
        """A wheel turn over the names: `_WHEEL_ROWS` rows per notch (120)."""
        self.scroll_by(-delta / 120.0 * self._WHEEL_ROWS * self.row_px)

    def scroll_by(self, px: float) -> None:
        """Scroll the rows down by `px` pixels (up if negative), clamped."""
        self._scroll_px += float(px)
        self._apply_yrange()

    def scroll_to_top(self) -> None:
        self._scroll_px = 0.0
        self._apply_yrange()

    # -- the name column ------------------------------------------------------
    def _label_rows(self) -> None:
        """One name per source row (text, y, colour, tip) for the gutter."""
        n = len(self._rows)
        self._labels = []
        for i, key in enumerate(self._rows):
            text = self._names.get(key) or _label(key)
            self._labels.append((text, n - 1 - i + 0.4, color_for(key),
                                 f"{text}\n{key}"))
        self._update_gutter()

    def _update_gutter(self) -> None:
        """Hand the names to the gutter (aligned with the bars' centres) and size
        it to the longest name known, so filtering the rows doesn't shift the time
        axis sideways while you type."""
        self._gutter.set_rows([(y, text, colour, tip)
                               for text, y, colour, tip
                               in self._labels + self._video_labels])
        fm = QtGui.QFontMetrics(self._gutter.font())
        texts = [r[0] for r in self._labels + self._video_labels]
        texts += [str(v) for v in self._names.values()]
        widest = max((fm.horizontalAdvance(t) for t in texts), default=0)
        # room for what tells same-named devices apart, beside the channel's name
        tail = max((fm.horizontalAdvance(t) for t in self._gutter.tails), default=0)
        width = int(min(self._GUTTER_MAX + min(tail, self._GUTTER_TAIL),
                        max(self._GUTTER_MIN, widest + 2 * _RowGutter._PAD + 2)))
        if self._gutter.fixedWidth != width:
            self._gutter.setWidth(width)

    def gutter_names(self) -> list:
        """The names the gutter shows now, top to bottom (as cut to its width)."""
        return self._gutter.shown()

    def _video_label(self, cam: str) -> str:
        return "📷 " + (self._names.get(f"{cam}/frame") or _label(cam))

    def _draw_video_lanes(self) -> None:
        col = pg.mkColor(*self._VIDEO_HUE).name()
        self._video_labels = [(self._video_label(cam), self._video_y(j) + 0.4, col,
                               f"{self._video_label(cam)}\ncamera {cam}")
                              for j, cam in enumerate(self._video_rows)]
        self._update_gutter()
        self._draw_video_bars()

    def _draw_video_bars(self) -> None:
        """Sync the video lanes' bars — one item per camera, like the scalar rows."""
        r, g, b = self._VIDEO_HUE
        self._sync_bar_rows(self._video_rows, self._video_cover, self._video_bars,
                            self._video_bar_state, self._video_y,
                            lambda _cam: {"brush": (r, g, b, 130),
                                          "pen": pg.mkPen(r, g, b, 220)})

    def set_video_coverage(self, cover: dict) -> None:
        """Refresh the video lanes' bars (async delivery — the window guards
        _alive before calling). New cameras extend the lane band."""
        self._video_cover = dict(cover or {})
        cams = list(self._video_cover)
        if cams != self._video_rows:            # a camera appeared → relabel + resize
            self._video_rows = cams
            self._draw_video_lanes()
            self._apply_yrange()
            self._reflow()
        else:
            self._draw_video_bars()

    def set_sources(self, rows, cover, names=None, tails=()):
        """Rebuild the track rows (labels + bars) for a new source set — used when
        sources appear live (e.g. a device joins the hub) while the Timeline is
        open. The region/head/now markers are independent and stay put."""
        if names is not None:
            self._names = names
            self._gutter.tails = set(tails)
        self._rows = list(rows)
        self._label_rows()
        self._apply_yrange()              # scalar + video band; keeps the scroll
        self._draw_bars(cover)
        self._reflow()

    def set_now(self, now):
        """Move the live marker to `now` and clamp the view so you can't pan/zoom
        into the future — leaving a small margin so the marker isn't flush right."""
        self._now_t = now
        self.now_line.setPos(now)
        vb = self.getPlotItem().getViewBox()
        (x0, x1), _ = vb.viewRange()
        margin = 0.12 * max(1.0, x1 - x0)
        vb.setLimits(xMin=None, xMax=now + margin)
        if self._campaign is not None and self._campaign[1] is None:
            self._place_campaign()        # an open campaign's right edge follows now

    # -- campaign band (DESIGN §8.3) ----------------------------------------
    _CAMPAIGN_HUE = (255, 212, 59)        # amber — "this project's stretch"

    def set_campaign(self, span) -> None:
        """Show (or clear, with None) the active project's campaign span:
        ``(t0, t1 | None, label)``; an open span's right edge follows now."""
        if span is None or not span[0]:
            if self._campaign_item is not None:
                self.removeItem(self._campaign_item)
                self.removeItem(self._campaign_label)
                self._campaign_item = self._campaign_label = None
            self._campaign = None
            return
        t0, t1, label = span
        self._campaign = (float(t0), float(t1) if t1 else None, str(label))
        lab = self._campaign_label
        if self._campaign_item is None or lab is None:
            r, g, b = self._CAMPAIGN_HUE
            band = pg.LinearRegionItem(
                movable=False, brush=(r, g, b, 22),
                pen=pg.mkPen((r, g, b, 110), width=1, style=QtCore.Qt.PenStyle.DotLine))
            band.setZValue(5)                         # behind the window region (10)
            self.addItem(band)
            lab = pg.TextItem(anchor=(0, 0), color=self._CAMPAIGN_HUE,
                              fill=pg.mkBrush(18, 20, 30, 200))
            lab.setZValue(26)                         # above the row labels (25)
            self.addItem(lab)
            self._campaign_item, self._campaign_label = band, lab
        lab.setText(f"campaign · {label}" + ("" if t1 else " · ongoing"))
        self._place_campaign()

    def _place_campaign(self) -> None:
        """Lay the band over [t0, t1 or now] and pin its label to the band's left
        edge, clamped into view so it stays readable when t0 is off-screen."""
        if self._campaign is None or self._campaign_item is None:
            return
        t0, t1, _label = self._campaign
        b = t1 if t1 is not None else max(self._now_t, t0)
        self._campaign_item.setRegion((t0, b))
        pi, lab = self.getPlotItem(), self._campaign_label
        if pi is None or lab is None:
            return
        (x0, x1), (_y0, y1) = pi.getViewBox().viewRange()
        lab.setVisible(b >= x0 and t0 <= x1)
        lab.setPos(max(t0, x0 + (x1 - x0) * 0.006), y1)

    def follow_view(self, head):
        """While following live, pan the view to keep the head near the right
        edge (preserving the user's zoom width); no-op if it's already in view."""
        vb = self.getPlotItem().getViewBox()
        (x0, x1), _ = vb.viewRange()
        w = max(1.0, x1 - x0)
        if head > x1 - w * 0.08 or head < x0:
            vb.setXRange(head - w * 0.9, head + w * 0.1, padding=0)

    def _min_window(self):
        """Floor on the window width — a fraction of the VISIBLE span (zoom level),
        not the data — so the gap is kept relative to what's on screen."""
        (x0, x1), _ = self.getPlotItem().getViewBox().viewRange()
        return self._MIN_WIN_FRAC * max(1e-12, x1 - x0)

    def _on_region(self):
        # continuous (dragging): cheap live preview only — never the heavy commit
        a, b = self.region.getRegion()
        min_w = self._min_window()
        if b - a < min_w:                  # collapsing past the floor → hold the moved edge
            pa, pb = self._region_ref      # the region at drag start
            if abs(a - pa) >= abs(b - pb): # the tail (left) is the one being dragged in
                a = b - min_w
            else:                          # the head (right) is being dragged in
                b = a + min_w
            self.region.blockSignals(True)
            self.region.setRegion((a, b))
            self.region.blockSignals(False)
        self.head.setPos(b)
        self.windowPreview.emit(a, b)

    def _on_region_done(self):
        # released: classify the drag so the commit is right. Dragging the WHOLE
        # region keeps its width (both edges move together) → "move" the window;
        # dragging one edge changes the width → "front" (head) or "back" (tail).
        a, b = self.region.getRegion()
        pa, pb = self._region_ref
        tol = 1e-6 * max(1.0, abs(pb - pa))
        moved = abs(a - pa) > tol or abs(b - pb) > tol
        if moved and abs((b - a) - (pb - pa)) <= tol:
            mode = "move"
        elif abs(b - pb) >= abs(a - pa):
            mode = "front"
        else:
            mode = "back"
        self._region_ref = (a, b)
        self.windowChanged.emit(a, b, mode)

    def set_window(self, a, b):
        self.region.blockSignals(True)
        self.region.setRegion((a, b))
        self.region.blockSignals(False)
        self.head.setPos(b)
        self._region_ref = (a, b)

    def _click(self, ev):
        if ev.double() and _over_time(self, ev.scenePos()):   # not on the names
            t = self.getPlotItem().getViewBox().mapSceneToView(ev.scenePos()).x()
            self.recenter.emit(float(t))
            ev.accept()

    def _reflow(self, *_):
        self._place_campaign()


class _PreviewPlot(pg.PlotWidget):
    """A read-only Timeline preview chart: the finder/ribbon owns the data window,
    so the plot itself never zooms/pans — and a wheel over it scrolls the preview
    LIST (it bubbles to the enclosing QScrollArea) instead of zooming the curve."""

    def wheelEvent(self, ev):
        ev.ignore()                          # don't consume → QScrollArea scrolls


# -- the window's own size, place and split, per computer (DESIGN §8.5.2 "Mine") --
#: Kept apart from "timeline/state" (the ticked channels and the speed), which 1.4.2
#: and older rewrite whole at every close: they never touch these two keys, so a
#: downgrade and a later upgrade keep them.
GEOMETRY_KEY = "timeline/geometry"     # base64 of QWidget.saveGeometry()
SPLIT_KEY = "timeline/split"           # JSON {"charts+ribbon": [0.7, 0.3], ...}
_SPLIT_DIGITS = 6                      # a share to 1 ppm: whole pixels round-trip
_SPLIT_SCALE = 1_000_000               # setSizes() units before the first layout
_SPLIT_SETTLE_MS = 1000                # the saved split follows the window's first sizes


def _setting_bytes(v) -> "bytes | None":
    """A setting read without a type, as bytes when it is a byte string (QSettings
    gives a QByteArray for one), else None."""
    if isinstance(v, QtCore.QByteArray):
        return bytes(v.data())
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    return None


def _setting_text(key: str) -> str:
    """A text setting of the Timeline's own, "" when it is missing or not text (a
    byte string that is not UTF-8, a number, a list …). Read without a type: a
    QSettings type=str conversion raises on bytes that are not UTF-8."""
    v = app_settings().value(key, None)
    if isinstance(v, str):
        return v
    raw = _setting_bytes(v)
    if raw is None:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeError:                       # not text
        return ""


def _saved_splits() -> dict:
    """Every saved split, ``{"charts+ribbon": [shares], ...}`` (one per set of
    shown panes); {} when none is saved or the value is unreadable."""
    raw = _setting_text(SPLIT_KEY)
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:                         # not JSON
        return {}
    return saved if isinstance(saved, dict) else {}


def load_split_shares(panes) -> "list | None":
    """The saved shares of the Timeline's vertical split for this set of shown panes
    (their names, top first: ``("charts", "ribbon")`` or ``("charts", "video",
    "ribbon")``), as positive fractions summing to 1; None when none is saved for
    these panes or the value is unreadable."""
    vals = _saved_splits().get("+".join(panes))
    if not isinstance(vals, list) or len(vals) != len(panes):
        return None
    try:
        vals = [float(v) for v in vals]
    except (TypeError, ValueError):            # not a list of numbers
        return None
    if not all(math.isfinite(v) and v > 0 for v in vals):
        return None
    total = sum(vals)
    return [v / total for v in vals]


def _apportion(shares, total: int) -> list:
    """Split `total` pixels by `shares` (summing to 1) into whole pixels that add up
    to `total`: the floors, plus one pixel each for the largest remainders. Shares
    taken from whole pixels give the same pixels back at the same total."""
    raw = [s * total for s in shares]
    px = [int(math.floor(r)) for r in raw]
    order = sorted(range(len(raw)), key=lambda i: raw[i] - px[i], reverse=True)
    for i in order[:max(0, total - sum(px))]:
        px[i] += 1
    return px


class _VSplit(QtWidgets.QSplitter):
    """The Timeline's vertical split (charts, video preview, ribbon). `resized` is
    emitted after each resize, once the panes have their new heights, so the window
    can lay its saved split over the height the split settles to (a window reopened
    maximised gets its full size only after it is shown)."""
    resized = QtCore.Signal()  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self.resized.emit()


class TimelineWindow(QtWidgets.QMainWindow):
    """The video-editor scrubber. Its playhead **is** the app's head: it drives
    the shared `TimeContext`, so parking it here re-streams the historic slice
    into the live dashboard (the ReplayController, subscribed to the same `tc`).
    Live is just the head at now. Its own charts are a preview of the resolver."""

    _PREVIEW_H = 150           # a preview plot's least height (px)

    def __init__(self, resolver, store, time_context, parent=None, names=None,
                 sources_fn=None, lens_fn=None, reads=None, markers=None,
                 video_store=None, tails_fn=None):
        super().__init__(parent)
        self._markers = markers              # MarkerModel | None — media tags on
        #                                      the ribbon (scrub-to-photo, §9b)
        self._video_store = video_store      # VideoStore | None — §9.3 phase 2:
        #                                      per-camera coverage lane + scrub preview
        self._video_cover = {}
        self._video_backfill = None          # hub pull engine (§9.3 ph3), set by app
        self._pin_fn = None                  # (t0,t1) -> pin the window to local (§12.1)
        self._campaign = None                # the active project's span band (§8.3)
        self._reads = reads                  # async resolver facade (§21.3); the
        #                                      coverage reads, the store's catalog
        #                                      listing and preview queries go
        #                                      through it so they never block paint.
        #                                      None → synchronous (headless/tests).
        self._names = dict(names or {})      # key -> human display name (accumulated)
        self._sources_fn = sources_fn        # callable → {key: name} of LIVE sources
        #                                      (so sources that join the hub appear)
        self._tails_fn = tails_fn            # callable → the name ends that tell
        self._tails: "set[str]" = set()      # same-named devices apart: never cut off
        self._lens_fn = lens_fn              # callable → the active project's curated
        #                                      channel keys (None/empty = no curation)
        self._show_all = False               # off = the project's channel lens (mirrors
        #                                      the Sources panel's "All" toggle)
        self.setWindowTitle("ferroDAC — Timeline")
        self.setAttribute(QtCore.Qt.WA_DeleteOnClose, True)   # fresh tc link per open
        self.resize(1100, 720)               # the first open on this computer
        self._restore_geometry()             # … then as it was last closed here
        self.setStyleSheet(
            f"QMainWindow,QWidget{{background:{_BG};color:{_FG};}}"
            f"QListWidget{{background:{_PANEL};border:none;outline:0;}}"
            f"QListWidget::item{{padding:5px 8px;}}"
            f"QListWidget::item:selected{{background:{_ACCENT};color:#0b0b10;}}"
            f"QToolButton,QPushButton{{background:{_PANEL};border:1px solid #2c2c3a;"
            f"border-radius:6px;padding:5px 10px;}}"
            f"QToolButton:checked{{background:{_ACCENT};color:#0b0b10;}}"
            f"QComboBox{{background:{_PANEL};border:1px solid #2c2c3a;"
            f"border-radius:6px;padding:3px 8px;}}")
        self.resolver = resolver
        self.store = store
        self.tc = time_context
        self.speed = 30.0
        self._charts: dict = {}
        self.on_add_tag: "Callable[[float], object] | None" = None   # set by the app
        self.on_add_recording: "Callable[[float, float | None], object] | None" = None
        # (key) -> the source port's dtype or None (set by the app): a track's
        # evidence while the hub has not named the source (its catalog not in yet)
        self.port_dtype: "Callable[[str], object] | None" = None
        self._tag_menus: list = []           # one _TagMenu per preview plot
        self._syncing = False                           # guard tc⇄ribbon feedback

        # The durable store's catalog, as last listed. Listing it is store I/O, so
        # it runs on the read pool (_sync_sources) and lands here; until the first
        # listing arrives the rows are the in-memory (live) names only. Headless
        # (no ReadService) lists it synchronously, here and on every sync.
        self._store_keys: list = ([] if reads is not None
                                  else list(store.sources() or []))
        self._listed = False                 # the catalog has landed once (rows
        #                                      complete, saved checks re-applied)
        self._saved_checks: set = set()
        self._sources, self._names = self._available()
        # No coverage I/O at open: this runs on the GUI thread, and a scan per
        # source (a hub GetCoverage gRPC each, or a full-history zarr walk) froze
        # it for seconds on a big or hub-backed project. Seed from whatever the
        # ReadService already caches (empty rows otherwise); the async refresh
        # scheduled below fills the bars moments after the window is up. Headless
        # (no ReadService): a synchronous seed from the LOCAL tiers.
        self._cover = self._seed_coverage(self._sources)
        # video coverage seed — LOCAL disk (json/os) read inline, no network; the
        # periodic refresh runs off the paint thread
        if self._video_store is not None:
            try:
                self._video_cover = {c: self._video_store.coverage(c)
                                     for c in self._video_store.cameras()}
            except Exception:                # noqa: BLE001 — video optional
                self._video_cover = {}
        self.now = time.time()
        if self.tc.following:
            self.tc.follow_now()             # opened LIVE: snap the head to now
        lo = self._cover_start()
        self._frame_initial(self.now - 600 if lo is None else lo)
        # The seed may know little or nothing of the data's extent (cold cache),
        # so an open LIVE is framed again once real coverage arrives — unless the
        # user moved the ribbon or the live window first (_maybe_reframe).
        self._frame_lo = lo
        self._frame_width = self.tc.width
        self._frame_pending = bool(self.tc.following)
        self._manual_range = False           # the user panned/zoomed or dragged

        self._build_ui()
        self._restore_state()                  # speed now; checked sources with the catalog
        self._refresh()

        self._cov_ticks = 0
        self._dragging = False
        self._preview_win = None
        self._tc_unsub = self.tc.subscribe(self._on_tc)
        # view-refresh timer only (the app owns the clock heartbeat that ticks tc)
        self._live_timer = QtCore.QTimer(self, interval=500)
        self._live_timer.timeout.connect(self._live_tick)
        self._live_timer.start()
        self._marker_unsub = None
        if self._markers is not None:
            self._markers.changed.connect(self._sync_media_marks)
            self._marker_unsub = lambda: self._markers.changed.disconnect(
                self._sync_media_marks)
            self._sync_media_marks()
        # debounce the live PREVIEW during a drag (cheap downsampled query); the
        # heavy main re-stream only fires on release (windowChanged).
        self._preview_timer = QtCore.QTimer(self, interval=40, singleShot=True)
        self._preview_timer.timeout.connect(self._do_preview)
        # COALESCE the preview re-query during playback + prefetch fills: the head
        # moves every ~50 ms and the prefetcher lands data back-to-back, but a full
        # per-source query+redraw at that rate is what made replay crawl with the
        # Timeline open (each _on_tc / on_data_prefetched fired _refresh). ~6 Hz.
        self._refresh_timer = QtCore.QTimer(self, interval=160, singleShot=True)
        self._refresh_timer.timeout.connect(self._refresh)
        self._cov_timer = QtCore.QTimer(self, interval=500, singleShot=True)
        self._cov_timer.timeout.connect(self._refresh_coverage)
        # the store's catalog (rows + the checked restore) and the coverage bars
        # both arrive async — the seed above did no I/O. Last, so a synchronous
        # (headless) delivery finds every timer and handler in place.
        self._sync_sources()
        QtCore.QTimer.singleShot(0, self._refresh_coverage)

    def _sync_media_marks(self) -> None:
        """Media tags (kind="media") as thin photo marks on the ribbon, so a
        scrubbing user sees WHERE photos exist; the photo tile panel shows the
        image for the head position. Diff-free redraw — media tags are few."""
        if not _alive(self.ribbon):
            return
        from ..core.tag import MEDIA
        for ln in getattr(self.ribbon, "_media_lines", ()):
            try:
                self.ribbon.removeItem(ln)
            except Exception:                # noqa: BLE001 — teardown race
                pass
        lines = []
        for m in self._markers.visible():
            if m.kind != MEDIA:
                continue
            ln = pg.InfiniteLine(pos=m.t, angle=90, movable=False,
                                 pen=pg.mkPen("#4dabf7", width=1,
                                              style=QtCore.Qt.DotLine),
                                 label="📷", labelOpts={"position": 0.94,
                                                        "color": "#4dabf7"})
            ln.setZValue(15)
            self.ribbon.addItem(ln)
            lines.append(ln)
        self.ribbon._media_lines = lines

    def _name(self, key) -> str:
        return str(self._names.get(key) or _label(key))

    # -- opening frame (no coverage I/O on the GUI thread) --------------------
    def _seed_coverage(self, keys) -> dict:
        """Coverage to draw before any read lands: the ReadService cache's last
        answer per source, else [] — no I/O. Headless (no ReadService): read the
        LOCAL tiers inline (never the hub tier's per-source gRPC)."""
        if self._reads is not None:
            return {k: self._reads.cached_coverage(k) or [] for k in keys}
        return {k: self.resolver.coverage(k, local_only=True) for k in keys}

    def _cover_start(self):
        """Earliest covered instant across the shown sources, or None if none."""
        return min((c[0][0] for c in self._cover.values() if c), default=None)

    def _frame_initial(self, lo) -> None:
        """Frame the opening view from the data's start `lo` (sets t0/t1 and the
        ribbon's _view0/_view1)."""
        now = self.now
        if self.tc.following:
            # opened LIVE → a sane live tail (capped to the session if it's short),
            # and the ribbon framed at ~3× the window so you land zoomed in on
            # recent history (not spanning the whole multi-day session, which made
            # the window a tiny unusable sliver). Scroll/Fit reaches back.
            self.tc.set_width(max(60.0, min(600.0, now - lo)))
            self.t0, self.t1 = self.tc.window
            w = max(60.0, self.t1 - self.t0)
            self._view0 = max(lo - 0.04 * w, now - 3.0 * w)   # 3× window, clamped to data
            self._view1 = now + 0.02 * w
        else:
            # opened while PARKED (e.g. after Zoom-to-recording) → keep that exact
            # window and frame the ribbon around it, so the Timeline lands where you
            # already are instead of snapping back to the live edge.
            self.t0, self.t1 = self.tc.window
            pad = max(1.0, (self.t1 - self.t0) * 0.1)
            self._view0, self._view1 = self.t0 - pad, self.t1 + pad

    def _note_manual_range(self, *_):
        """The user panned/zoomed the ribbon or dragged its window: the opening
        re-frame must not override them."""
        self._manual_range = True

    def _maybe_reframe(self, complete: bool) -> None:
        """On the first coverage delivery after a LIVE open that answers for the
        complete rows (`complete`: the catalog has landed and the request covered
        every current row), frame again from the data's real start — the open
        framed from the cache seed, which may have known nothing. Skipped if the
        user moved the ribbon, the head is no longer live, or the live width was
        changed meanwhile; runs at most once."""
        if not self._frame_pending or not complete:
            return
        self._frame_pending = False
        if self._manual_range or not self.tc.following:
            return
        if self.tc.width != self._frame_width:   # resized elsewhere meanwhile
            return
        lo = self._cover_start()
        if lo is None or lo == self._frame_lo:   # no data yet, or nothing new
            return
        self.now = time.time()
        self._frame_initial(lo)
        vb = self.ribbon.getPlotItem().getViewBox()
        vb.setLimits(xMax=None)                   # set_now re-clamps for the new view
        self.ribbon.setXRange(self._view0, self._view1, padding=0.02)
        self.ribbon.set_now(self.now)
        self.ribbon.set_window(self.t0, self.t1)

    def _available(self):
        """The current source set + names: the durable store's sources (as last
        listed, `_store_keys`; no store I/O here) unioned with the live ones (a
        viewer's hub devices may have no stored history yet). Names accumulate so
        a late-resolving label is never lost."""
        names = dict(self._names)
        if self._sources_fn is not None:
            try:
                names.update(self._sources_fn() or {})
                if self._tails_fn is not None:
                    self._tails = set(self._tails_fn() or ())
            except Exception:                 # a flaky provider must not break the view
                pass
        keys = list(dict.fromkeys(list(self._store_keys) + list(names)))
        return self._lensed(keys), names

    def _lensed(self, keys):
        """The project's curated channels only (unless "All", or no curation) —
        the Timeline's source list/ribbon mirror the Sources panel's lens."""
        if self._show_all or self._lens_fn is None:
            return keys
        try:
            lens = self._lens_fn()
        except Exception:                     # a flaky provider must not blank the view
            lens = None
        if not lens:                          # nothing curated → show everything
            return keys
        return [k for k in keys if k in lens]

    def _toggle_show_all(self, on):
        self._show_all = bool(on)
        self._rebuild_sources()               # re-filter the list, ribbon and charts

    def _sync_sources(self):
        """Pick up sources that appeared since the last sync (e.g. a device joined
        the hub) and fold them into the list, ribbon tracks and coverage — so the
        open Timeline updates without a close/reopen. Listing the store is I/O,
        so it runs on the read pool and lands in _apply_store_sources; a newer
        sync supersedes one still in flight. Headless: synchronous."""
        if self._reads is None:
            self._apply_store_sources(self.store.sources())
            return
        self._reads.call(self.store.sources, key="tl-sources",
                         on_result=self._apply_store_sources)

    def _apply_store_sources(self, store_keys):
        """A store listing landed (GUI thread): union it with the in-memory live
        names, apply the lens, and rebuild only if the shown set changed. The
        first listing also re-applies the saved checked sources, which may live
        only in the store."""
        if not _alive(self.ribbon):              # delivered after teardown → drop
            return
        first, self._listed = not self._listed, True
        self._store_keys = list(store_keys or [])
        keys, names = self._available()
        if set(keys) != set(self._sources):
            self._rebuild_sources(keys, names)   # refreshes coverage for the rows
        else:
            if names != self._names:             # names resolved late: the list,
                self._names = names              # the ribbon and the search follow
                self._rename_rows()
                self._apply_search(rebuilt=True)
            if first:                            # the opening re-frame waits for an
                self._refresh_coverage()         # answer on the complete rows
        if first:
            self._restore_checks()

    def _rebuild_sources(self, keys=None, names=None):
        """Rebuild the source list + ribbon from the (lens-filtered) current set
        (`keys`/`names`, else _available()), preserving which sources are checked.
        Handles both ADD (a source joined) and REMOVE (the lens narrowed) —
        dropping the preview chart of any source that's no longer shown. No
        coverage I/O here: surviving rows keep their bars, new rows start empty,
        and _refresh_coverage fills them (async; headless, local tiers inline)."""
        if keys is None:
            keys, names = self._available()
        keyset = set(keys)
        checked = {self._src_list.item(i).data(QtCore.Qt.UserRole)
                   for i in range(self._src_list.count())
                   if self._src_list.item(i).checkState() == QtCore.Qt.Checked}
        self._sources, self._names = keys, names
        self._src_list.blockSignals(True)     # restoring checks must not re-restream
        self._src_list.clear()
        for k in keys:
            it = self._named_item(k)
            it.setData(QtCore.Qt.UserRole, k)
            it.setForeground(QtGui.QColor(color_for(k)))
            it.setFlags(it.flags() | QtCore.Qt.ItemIsUserCheckable)
            it.setCheckState(QtCore.Qt.Checked if k in checked else QtCore.Qt.Unchecked)
            self._src_list.addItem(it)
        self._src_list.blockSignals(False)
        for k in list(self._charts):          # a no-longer-shown source loses its chart
            if k not in keyset:
                w = self._charts.pop(k)
                w.hide()                      # before the reparent — a visible widget
                w.setParent(None)             # reparented to None re-shows as a
                w.deleteLater()               # transient top-level window (popup)
        self._cover = {k: self._cover.get(k, []) for k in keys}
        self._apply_search(rebuilt=True)      # the search box narrows list + ribbon
        self._refresh_coverage()

    def _rename_rows(self) -> None:
        """Give the list rows (and the preview charts' axes) the current names."""
        self._src_list.blockSignals(True)        # a text change is no (un)tick
        for i in range(self._src_list.count()):
            it = self._src_list.item(i)
            if it is not None:
                key = str(it.data(QtCore.Qt.ItemDataRole.UserRole))
                self._named_item(key, it)
        self._src_list.blockSignals(False)
        for key, p in self._charts.items():
            if getattr(p, "_curve", None) is not None:   # a trace's axis is m/z
                p.setLabel("left", self._axis_name(key))

    def _named_item(self, key, it=None):
        """The channel's list row (``it``, else a new one) with its present name; one
        the list may have to shorten (_NameDelegate) shows it in full as a tooltip."""
        it = it if it is not None else QtWidgets.QListWidgetItem()
        it.setText(self._name(key))
        it.setToolTip(self._name(key) if _tail_of(self._name(key), self._tails) else "")
        return it

    def _axis_name(self, key) -> str:
        """The channel's name for its preview's value axis. The axis cuts a long title
        at both ends, so a name that tells same-named devices apart goes on two lines,
        the device over the channel, each fitted to the smallest preview (the channel
        leaves room for the axis' own scale, " (x0.001)")."""
        name = self._name(key)
        tail = _tail_of(name, self._tails)
        if not tail:
            return name
        channel, _, device = name.removesuffix(tail).partition(" · ")
        fm, room = QtGui.QFontMetrics(self.font()), self._PREVIEW_H - 28
        return "<br>".join(html.escape(line.strip()) for line in (
            _fit_name(fm, device + tail, room, (tail,)),
            _fit_name(fm, channel, room - fm.horizontalAdvance(" (x0.001)"))))

    # -- the channel search (request #21) ---------------------------------------
    def _search_words(self) -> list:
        return self._search.text().casefold().split()

    def _matches(self, key, words) -> bool:
        """Every word occurs (any case) in the channel's display name (which
        carries its device's name, "Pressure CH1 · TPG 256A") or its source id."""
        hay = f"{self._name(key)} {key}".casefold()
        return all(w in hay for w in words)

    def _searched(self) -> list:
        """The channels the list and the ribbon show: the lens's set narrowed by
        the search box. A view filter only — the project's curation, the "All"
        lens and the checked previews are never touched."""
        words = self._search_words()
        return [k for k in self._sources if not words or self._matches(k, words)]

    def _apply_search(self, rebuilt: bool = False) -> None:
        """Hide the list rows and drop the ribbon rows the search leaves out, and
        update the count. A new search scrolls the ribbon to its first row; a
        rebuild (`rebuilt`: sources joined, the lens changed) keeps the scroll and
        always re-sends the rows (names may have changed)."""
        shown = self._searched()
        keep = set(shown)
        for i in range(self._src_list.count()):
            it = self._src_list.item(i)
            it.setHidden(it.data(QtCore.Qt.ItemDataRole.UserRole) not in keep)
        if rebuilt or shown != self.ribbon._rows:
            self.ribbon.set_sources(shown, self._cover, self._names, self._tails)
            if not rebuilt:
                self.ribbon.scroll_to_top()
        m = len(self._sources)
        count = f"{len(shown)} of {m} channel{'' if m == 1 else 's'}"
        text = self._search.text().strip()
        if not shown and m and text:             # say why the list + ribbon are empty
            every = f"all {m} channels" if m > 1 else "the channel"
            self._count.setText(f"No match ({count})")
            self.ribbon.set_hint(f"No channel matches “{text}”. Clear the search "
                                 f"box to show {every}.")
        else:
            self._count.setText(count)
            self.ribbon.set_hint("")

    # -- layout --
    def _build_ui(self):
        split = QtWidgets.QSplitter()
        self.setCentralWidget(split)
        # left column: a "channels" header (with an All toggle = the project lens,
        # mirroring the Sources panel) over the checkable source list.
        leftcol = QtWidgets.QWidget()
        leftcol.setFixedWidth(180)
        lv = QtWidgets.QVBoxLayout(leftcol)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(0)
        head = QtWidgets.QHBoxLayout()
        head.setContentsMargins(8, 6, 8, 4)
        hl = QtWidgets.QLabel("Channels")
        hl.setStyleSheet(f"color:{_MUTED}; font-weight:700; font-size:11px;")
        head.addWidget(hl)
        head.addStretch(1)
        self._all_chk = QtWidgets.QCheckBox("All")
        self._all_chk.setToolTip("Show every channel, not just this project's selection")
        self._all_chk.setChecked(self._show_all)
        self._all_chk.toggled.connect(self._toggle_show_all)
        head.addWidget(self._all_chk)
        lv.addLayout(head)
        self._search = QtWidgets.QLineEdit()
        self._search.setPlaceholderText("Find: name, device, ID")   # fits the box in DejaVu Sans too
        self._search.setClearButtonEnabled(True)
        self._search.setToolTip(
            "Show only the channels whose name, device or ID contains every word "
            "you type, here and on the ribbon. It only changes this window: the "
            "project's channel selection stays as it is.")
        self._search.setStyleSheet(
            f"QLineEdit{{background:{_PANEL};border:1px solid #2c2c3a;"
            f"border-radius:6px;padding:3px 6px;}}")
        self._search_timer = QtCore.QTimer(self)          # let typing settle
        self._search_timer.setInterval(120)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._apply_search)
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        sbox = QtWidgets.QVBoxLayout()
        sbox.setContentsMargins(8, 0, 8, 4)
        sbox.setSpacing(2)
        sbox.addWidget(self._search)
        self._count = QtWidgets.QLabel("")
        self._count.setWordWrap(True)
        self._count.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        self._count.setToolTip("Channels shown in the list and on the ribbon, of "
                               "those this project shows (tick All for every "
                               "channel)")
        sbox.addWidget(self._count)
        lv.addLayout(sbox)
        left = QtWidgets.QListWidget()
        left.setItemDelegate(_NameDelegate(left, lambda: self._tails))
        left.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)   # names fit anew
        for k in self._sources:
            it = self._named_item(k)
            it.setData(QtCore.Qt.UserRole, k)
            it.setForeground(QtGui.QColor(color_for(k)))     # per-source colour
            it.setFlags(it.flags() | QtCore.Qt.ItemIsUserCheckable)
            it.setCheckState(QtCore.Qt.Unchecked)
            left.addItem(it)
        left.itemChanged.connect(self._toggle)
        self._src_list = left
        lv.addWidget(left, 1)
        m = len(self._sources)
        self._count.setText(f"{m} of {m} channel{'' if m == 1 else 's'}")
        split.addWidget(leftcol)

        right = QtWidgets.QWidget()
        rv = QtWidgets.QVBoxLayout(right)
        rv.setContentsMargins(4, 4, 4, 4)
        self._charts_box = QtWidgets.QVBoxLayout()
        cw = QtWidgets.QWidget(); cw.setLayout(self._charts_box)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True); scroll.setWidget(cw)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.ribbon = Ribbon(self._sources, self._cover, self._view0, self._view1,
                             names=self._names,
                             cameras=list(self._video_cover),
                             video_cover=self._video_cover, tails=self._tails)
        self.ribbon.setMinimumHeight(130)    # the time axis and a few rows
        ribbon_pane = QtWidgets.QWidget()    # the ribbon + its row scroll bar
        rp = QtWidgets.QHBoxLayout(ribbon_pane)
        rp.setContentsMargins(0, 0, 0, 0)
        rp.setSpacing(0)
        rp.addWidget(self.ribbon, 1)
        rp.addLayout(self.ribbon.scroll_column())   # level with the rows
        self._ribbon_tag_menu = _TagMenu(self.ribbon, self)
        self.ribbon.getPlotItem().getViewBox().sigRangeChangedManually.connect(
            self._note_manual_range)                         # mouse pan/zoom
        self.ribbon.windowPreview.connect(self._on_preview)  # dragging → live preview
        self.ribbon.windowChanged.connect(self._on_window)   # release → commit (heavy)
        self.ribbon.recenter.connect(self._recenter)
        vsplit = _VSplit(QtCore.Qt.Orientation.Vertical)
        vsplit.setChildrenCollapsible(False)   # the ribbon can't be dragged to nothing
        scroll.setMinimumHeight(80)
        self._vsplit = vsplit
        vsplit.addWidget(scroll)
        self.video_preview = None
        if self._video_store is not None:
            from .videopreview import VideoPreviewPanel
            self.video_preview = VideoPreviewPanel(
                self._video_store, names_fn=lambda: self._names)
            vsplit.addWidget(self.video_preview)
        vsplit.addWidget(ribbon_pane)
        # the ribbon opens tall enough for its rows (fixed pitch), within bounds
        rows = len(self._sources) + len(self._video_cover)
        rib = int(min(300, max(150, rows * self.ribbon.row_px + 40)))
        self._split_default = ([570 - rib, 200, rib] if self.video_preview is not None
                               else [630 - rib, rib])
        vsplit.setSizes(self._split_default)
        # … until the user drags a divider on this computer: then that split, kept
        # per set of panes shown, applied at the first show and when the video
        # preview comes or goes (_restore_split)
        self._pane_names = (["charts", "video", "ribbon"]
                            if self.video_preview is not None else ["charts", "ribbon"])
        self._split_restored = False
        self._split_save = QtCore.QTimer(self)
        self._split_save.setSingleShot(True)
        self._split_save.setInterval(400)    # a drag's last move → save the shares
        self._split_save.timeout.connect(self.save_split)
        # the saved split just laid, (pane names, shares), while the window settles
        # to its first size: laid again over each new height until then
        self._split_pending = None
        self._split_settle = QtCore.QTimer(self)
        self._split_settle.setSingleShot(True)
        self._split_settle.setInterval(_SPLIT_SETTLE_MS)
        self._split_settle.timeout.connect(self._split_settled)
        vsplit.splitterMoved.connect(self._split_moved)
        vsplit.resized.connect(self._split_resized)
        rv.addWidget(vsplit, 1)
        rv.addLayout(self._transport())
        self.perf = PerfStrip()                              # always-on resource HUD
        rv.addWidget(self.perf)
        self.ribbon.set_window(self.t0, self.t1)
        self.ribbon.set_now(self.now)            # live edge + xMax at real now (view ≠ now when parked)
        split.addWidget(right)
        split.setStretchFactor(1, 1)

    def _transport(self):
        bar = QtWidgets.QHBoxLayout()
        mk = lambda t, fn: (b := QtWidgets.QToolButton(text=t), b.clicked.connect(fn), b)[0]
        self._play_btn = mk("▶ Play", self._toggle_play)
        self._play_btn.setCheckable(True)              # lit while moving (live or replay)
        bar.addWidget(self._play_btn)
        self._live_btn = QtWidgets.QToolButton(text="⦿ Live", checkable=True)
        self._live_btn.setToolTip("Jump to the live edge and follow it")
        self._live_btn.clicked.connect(self._go_live)   # always goes live (never parks)
        bar.addWidget(self._live_btn)
        bar.addWidget(mk("📅 Date", self._open_calendar))
        bar.addWidget(mk("⤢ Fit", self._fit_to_view))
        bar.addWidget(mk("⊡ Frame", self._frame_slice))
        pin = mk("📌 Pin", self._pin_clicked)
        pin.setToolTip("Pin this window's hub history into the local store (offline)")
        bar.addWidget(pin)
        sp = QtWidgets.QLabel("  speed"); sp.setStyleSheet(f"color:{_MUTED};")
        bar.addWidget(sp)
        self._speed = QtWidgets.QComboBox()
        self._speed.addItems(["1×", "4×", "30×", "120×"])
        self._speed.setCurrentText("30×")
        self.tc.speed = 30.0
        self._speed.currentTextChanged.connect(
            lambda t: setattr(self.tc, "speed", float(t.rstrip("×"))))
        bar.addWidget(self._speed)
        self._slide_btn = QtWidgets.QToolButton(text="⇉ Slide", checkable=True)
        self._slide_btn.setChecked(not self.tc.grow)
        self._slide_btn.setToolTip("Fixed-width window that slides (on) vs grow "
                                   "from a pinned start (off)")
        self._slide_btn.clicked.connect(
            lambda: self.tc.set_grow(not self._slide_btn.isChecked()))
        bar.addWidget(self._slide_btn)
        bar.addStretch(1)
        self._clock = QtWidgets.QLabel("")
        self._clock.setStyleSheet(f"color:{_MUTED};")
        bar.addWidget(self._clock)
        return bar

    # -- interactions --
    def _toggle(self, it):
        key = it.data(QtCore.Qt.UserRole)
        on = it.checkState() == QtCore.Qt.Checked
        if on and key not in self._charts:
            self._add_track(key)
        elif not on and key in self._charts:
            w = self._charts.pop(key)
            w.hide()                          # see _set_sources: hide before reparent
            w.setParent(None)
            w.deleteLater()

    def _is_trace(self, key) -> bool:
        """A spectrum source (a spectrogram track)? The resolver's dtype (cache only:
        the local store, the hub's catalog), else the source port's (the live
        descriptor) while the hub has not named the source."""
        if self.resolver.source_dtype(key) == "trace":
            return True
        f = self.port_dtype
        try:
            return f is not None and f(key) == "trace"
        except Exception:                             # noqa: BLE001 — no evidence
            log.debug("port dtype of %s unavailable", key, exc_info=True)
            return False

    def _add_track(self, key, index: int = -1) -> None:
        """Build ``key``'s preview track (a spectrogram for a trace source, else a
        line) at ``index`` of the track column (-1: the end) and draw it."""
        p = _PreviewPlot(axisItems={"bottom": pg.DateAxisItem(orientation="bottom")})
        p.setBackground(_PANEL)
        p.setMinimumHeight(self._PREVIEW_H)
        p.showGrid(x=True, y=True, alpha=0.15)
        p.setMouseEnabled(x=False, y=False)      # read-only; finder owns the window
        p.setMenuEnabled(False)
        p.hideButtons()
        self._tag_menus.append(_TagMenu(p, self))
        if self._charts:
            p.setXLink(next(iter(self._charts.values())))   # shared time axis
        if self._is_trace(key):                             # spectrogram track
            p.setLabel("left", "m/z")
            img = pg.ImageItem()
            img.setLookupTable(_wf_cmap().getLookupTable())
            p.addItem(img)
            p._img = img
        else:
            p.setLabel("left", self._axis_name(key))
            p._curve = p.plot(pen=pg.mkPen(color_for(key), width=2),
                              connect="finite")            # per-source colour
        self._charts[key] = p
        self._charts_box.insertWidget(index, p)
        self._refresh_one(key)

    def recheck_dtypes(self) -> None:
        """The hub's catalog landed (the app calls this): a checked track drawn as a
        line while the hub had not named its source, which the catalog calls a
        spectrum now, is rebuilt in place as a spectrogram track."""
        for key, old in list(self._charts.items()):
            if hasattr(old, "_img") or not _alive(old) or not self._is_trace(key):
                continue
            index = self._charts_box.indexOf(old)
            del self._charts[key]
            old.hide()                        # see _set_sources: hide before reparent
            old.setParent(None)
            old.deleteLater()
            self._add_track(key, index)

    def _on_preview(self, a, b):
        """While dragging the ribbon: update only this window's PREVIEW charts
        (cheap downsampled query), debounced. The shared clock is untouched, so
        the main dashboard is undisturbed until release."""
        if self._syncing:
            return
        self._dragging = True
        self._manual_range = True
        self.t0, self.t1 = a, b
        self._preview_win = (a, b)
        self._preview_timer.start()

    def _do_preview(self):
        if self._preview_win is None:
            return
        self.t0, self.t1 = self._preview_win
        self._refresh()                       # downsampled query — cheap
        self._drive_video_preview()

    def _drive_video_preview(self) -> None:
        """Point the video preview at the head instant (self.t1). Paused unless the
        transport is actually playing/live — a parked scrub shows a still frame."""
        vp = getattr(self, "video_preview", None)
        if vp is None:
            return
        vp.set_head(self.t1, playing=(self.tc.playing or self.tc.following))

    def _on_window(self, a, b, mode):
        """Drag RELEASED → commit to the shared clock. Tail edge → resize the back
        (stay live/playing); head edge → park the head; whole window → translate it
        to [a,b]. The one heavy step: the main analysis re-streams the slice."""
        self._dragging = False
        if self._syncing:
            return
        self._manual_range = True
        if mode == "move":
            self.tc.park_window(a, b)         # translate: pin BOTH edges to [a,b]
            #                                   (park alone would keep the old anchor
            #                                   in grow mode → window collapses)
        elif mode == "back":
            self.tc.resize_back(a)            # tail resize
        else:                                 # "front"
            self.tc.width = max(1e-3, b - a)
            self.tc.park(b)                   # head jump → full-res re-stream

    def _live_tick(self):
        """500 ms VIEW refresh: move the live marker; every 2 s, fold in sources
        that joined and grow the ribbon coverage bars as data lands (both read
        off the GUI thread). (The CLOCK heartbeat that ticks tc lives in the app,
        so the head advances even with the Timeline closed and the two views
        never double-drive it.)"""
        self.now = time.time()
        self.ribbon.set_now(self.now)
        self._cov_ticks += 1
        if self._cov_ticks % 4 == 0:                  # sources/coverage change slowly
            self._sync_sources()                      # fold in sources that joined live
            self._refresh_coverage()
            self._refresh_video_coverage()
            self._sync_video_cameras()

    def _refresh_coverage(self) -> None:
        """Repull coverage for the ribbon bars. Off the GUI thread via the async
        facade when present (a big store's coverage scan is O(epochs), a hub
        tier's is a gRPC per source); headless (no facade) reads the LOCAL tiers
        synchronously. The first delivery after a live open may re-frame it."""
        srcs = list(self._sources)

        def apply(cov):
            if not _alive(self.ribbon):              # delivered after teardown → drop
                return
            # onto the CURRENT rows (they may have changed since the request): a
            # row this answer doesn't cover keeps what it had
            cov = {k: cov[k] if k in cov else self._cover.get(k, [])
                   for k in self._sources}
            if cov != self._cover:                    # redraw bars only when changed
                self._cover = cov
                self.ribbon.set_coverage(cov)
            self._maybe_reframe(self._listed and set(srcs) >= set(self._sources))

        if self._reads is not None:
            self._reads.coverage_many(srcs, ttl=2.0, key="tl-coverage",
                                      on_result=apply)
        else:
            apply({k: self.resolver.coverage(k, local_only=True) for k in srcs})

    def _refresh_video_coverage(self) -> None:
        """Repull ambient-video coverage for the ribbon's video lanes — OFF the
        paint thread (per-camera index.json parse is O(segments); §9.3). Local
        disk only (no network), delivered under the _alive guard."""
        vs = self._video_store
        if vs is None:
            return

        def work(_ctx):
            try:
                return {c: vs.coverage(c) for c in vs.cameras()}
            except Exception:                # noqa: BLE001
                return {}

        def done(cov):
            if not _alive(self.ribbon):       # window torn down mid-flight → drop
                return
            if cov != self._video_cover:
                self._video_cover = cov
                self.ribbon.set_video_coverage(cov)

        try:
            from .tasks import run_task
            run_task(work, title="Video coverage", on_done=done)
        except Exception:                    # noqa: BLE001 — no runner (headless)
            done(work(None))

    def _recenter(self, t):
        # double-click → centre a window of the current width on t. Use park_window
        # (not park): in GROW mode park() only moves the head, leaving the anchor at
        # launch — so parking into the PAST made window = (min(anchor, head), head)
        # collapse to (head, head), a zero-width line. park_window sets the back edge
        # (the anchor when growing) so the window keeps its width. The width is the
        # current WINDOW's (tc.width is only the slide width; a stale value in grow
        # mode) — window_width falls back to tc.width if the window has collapsed.
        half = max(0.5, self.tc.window_width / 2)
        self.tc.park_window(t - half, t + half)

    def _fit_to_view(self):
        """Snap the window to exactly what the ribbon currently shows (front
        clamped to now) — navigate the finder (drag=pan, scroll=zoom) to frame a
        region, then Fit. park_window sets BOTH edges (the anchor in grow mode)."""
        x0, x1 = self.ribbon.getPlotItem().getViewBox().viewRange()[0]
        if x1 - x0 < 1e-6:
            return
        self.tc.park_window(x0, x1)

    def _frame_slice(self):
        """Reverse of Fit: zoom the finder to frame the current window (with a
        margin so the handles sit inset). Moves only the ribbon view."""
        t0, t1 = self.tc.window
        if t1 - t0 <= 0:
            return
        self._manual_range = True
        pad = (t1 - t0) * 0.1
        self.ribbon.getPlotItem().getViewBox().setXRange(t0 - pad, t1 + pad, padding=0)

    def _day_densities(self):
        """{date: 0..1} fraction of each day covered by any source — for the
        calendar tinting (GitHub-contribution style). From the ribbon's coverage
        (self._cover, refreshed async), never a scan on the GUI thread."""
        import datetime as dt
        secs: dict = {}
        for k in self._sources:
            for (a, b) in self._cover.get(k, ()):
                t = a
                while t < b:
                    day = dt.date.fromtimestamp(t)
                    day_end = dt.datetime.combine(
                        day + dt.timedelta(days=1), dt.time()).timestamp()
                    secs[day] = secs.get(day, 0.0) + (min(b, day_end) - t)
                    t = day_end
        return {d: min(1.0, s / 86400.0) for d, s in secs.items()}

    def _open_calendar(self):
        covs = [self._cover.get(k, []) for k in self._sources]   # the ribbon's, no I/O
        starts = [c[0][0] for c in covs if c]
        earliest = min(starts) if starts else time.time() - 86400
        dlg = DateJumpDialog(earliest, time.time(), self._day_densities(), self)
        if dlg.exec():
            t0, t1 = dlg.epoch_range()
            self.tc.park_window(t0, t1)       # the window becomes the picked range
            #                                   (front clamped to now; both edges set)

    def _jump(self, a, b):
        self.t0, self.t1 = a, b
        self.ribbon.set_window(a, b)
        self._refresh()

    def _toggle_play(self):
        # the app's timers do the ticking; here we only flip the motion state
        self.tc.pause() if self.tc.moving else self.tc.play()
        self._sync_transport()

    def _go_live(self):
        self.tc.follow_now()                  # ⦿ Live is an action: jump to + follow now
        self._sync_transport()

    def _sync_transport(self):
        moving = self.tc.moving                            # live counts as playing
        self._play_btn.setText("⏸ Pause" if moving else "▶ Play")
        self._play_btn.setChecked(moving)                  # lit while moving
        self._live_btn.blockSignals(True)
        self._live_btn.setChecked(self.tc.following)
        self._live_btn.blockSignals(False)
        txt = f"{self.tc.speed:.0f}×"                  # reflect speed (e.g. hit-live→1×)
        if self._speed.currentText() != txt:
            i = self._speed.findText(txt)
            if i >= 0:
                self._speed.blockSignals(True)
                self._speed.setCurrentIndex(i)
                self._speed.blockSignals(False)
        self._slide_btn.blockSignals(True)
        self._slide_btn.setChecked(not self.tc.grow)
        self._slide_btn.blockSignals(False)

    def _on_tc(self):
        """The shared head moved (us, a play/live tick, or elsewhere) → reflect it
        in the ribbon, preview charts, transport and clock readout."""
        if self._dragging:                    # mid-drag: the preview owns the view,
            self._sync_transport()            # don't let a live tick yank the region
            return
        self.now = time.time()
        self.t0, self.t1 = self.tc.window
        self._syncing = True                  # ribbon update must not re-park tc
        self.ribbon.set_window(self.t0, self.t1)
        if self.tc.following:
            self.ribbon.follow_view(self.t1)  # keep the live edge in view
        self._syncing = False
        if not self._refresh_timer.isActive():        # coalesce: ~6 Hz, not per tick
            self._refresh_timer.start()
        self._drive_video_preview()
        self._sync_transport()
        if self.tc.following:
            self.perf.set_play("● live · 1.0× realtime")
        elif self.tc.playing:
            self.perf.set_play(f"▶ {self.tc.speed:.0f}× req · {self.tc.rate:.1f}× actual")
        else:
            self.perf.set_play("⏸ parked")
        dt = self.now - self.t1
        buffering = getattr(self.tc, "buffering", False) and self.tc.playing
        tag = ("⏳ buffering…" if buffering
               else "● LIVE" if self.tc.following
               else (f"-{dt/60:.1f} min" if dt > 1 else "now"))
        self._clock.setText(time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.t1))
                            + f"   {tag}")

    def on_data_prefetched(self) -> None:
        """Prefetched hub history landed in the local cache → re-query the preview
        and ribbon coverage (now served locally). Called on the GUI thread, and hit
        back-to-back during a big backfill — so COALESCE both re-queries (the preview
        at ~6 Hz, coverage at ~2 Hz) rather than firing per fill, which piled onto the
        play tick's own refresh and stalled replay."""
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()
        if not self._cov_timer.isActive():
            self._cov_timer.start()

    # -- persistence (reopen as left) ----------------------------------------
    def _restore_state(self) -> None:
        """Reopen the Timeline the way it was left — the playback speed now, and
        which sources are shown once the store's catalog is listed
        (_restore_checks: a saved source may exist only in the store). (The data
        window, slide/grow and head live on the shared TimeContext, so they
        already persist across open/close.) The channel search starts empty every
        time: a leftover one would quietly hide channels in another project or
        from the next person at a shared lab PC."""
        import json
        raw = app_settings().value("timeline/state", "")
        st = {}
        if raw:
            try:
                st = json.loads(raw)
            except Exception:
                st = {}
        self._saved_checks = set(st.get("checked", []))
        sp = st.get("speed")
        if sp and self._speed.findText(f"{int(sp)}×") >= 0:
            self._speed.setCurrentText(f"{int(sp)}×")    # fires → sets tc.speed

    def _restore_checks(self) -> None:
        """Check the saved sources, else the first three the list shows (a search
        typed before the catalog landed may hide rows; none if it hides all) —
        once, on the first store listing (every row is known by then)."""
        restored = 0
        for i in range(self._src_list.count()):
            it = self._src_list.item(i)
            if it.checkState() == QtCore.Qt.Checked:     # checked by the user meanwhile
                restored += 1
            elif it.data(QtCore.Qt.UserRole) in self._saved_checks:
                it.setCheckState(QtCore.Qt.Checked)      # fires _toggle → builds chart
                restored += 1
        if restored == 0:                                # nothing saved/present → defaults
            shown = [it for i in range(self._src_list.count())
                     if (it := self._src_list.item(i)) is not None
                     and not it.isHidden()]
            for it in shown[:3]:                         # never a chart for a hidden row
                it.setCheckState(QtCore.Qt.Checked)

    def _save_state(self) -> None:
        import json
        checked = [self._src_list.item(i).data(QtCore.Qt.UserRole)
                   for i in range(self._src_list.count())
                   if self._src_list.item(i).checkState() == QtCore.Qt.Checked]
        if not self._listed:                 # closed before the catalog landed:
            checked += [k for k in sorted(self._saved_checks)   # keep the saved set
                        if k not in checked]
        app_settings().setValue(
            "timeline/state", json.dumps({"checked": checked, "speed": self.tc.speed}))

    def set_pin_handler(self, fn) -> None:
        """Install `fn(t0,t1)` — pin the current window's hub data into the durable
        local store (§12.1 Phase 3). None hides the Pin button's effect."""
        self._pin_fn = fn

    def _pin_clicked(self) -> None:
        if self._pin_fn is not None:
            self._pin_fn(self.t0, self.t1)

    def set_campaign(self, span) -> None:
        """The active project's campaign span for the ribbon band (DESIGN §8.3):
        ``(t0, t1 | None, label)`` or None. The app pushes it on open and on every
        project switch / span edit."""
        self._campaign = span
        if _alive(self.ribbon):
            self.ribbon.set_campaign(span)

    def set_video_backfill(self, engine) -> None:
        """Install (or clear) the hub backfill engine and reset the miss dedup so a
        fresh connection re-attempts prior gaps. A scrub to an instant the local
        store lacks then pulls the covering segment from the hub (§9.3 phase 3)."""
        self._video_backfill = engine
        self.__dict__.pop("_vbackfill_seen", None)
        vp = getattr(self, "video_preview", None)
        if vp is not None:
            vp.set_miss_handler(self._video_backfill_miss if engine is not None else None)

    def _video_backfill_miss(self, cam, t) -> None:
        """The preview head landed where the local store has no segment: pull the
        covering one from the hub OFF the paint thread, then re-drive the preview.
        Coalesced per ~segment bucket; a bucket the hub also lacks isn't retried."""
        eng = self._video_backfill
        if eng is None or cam is None:
            return
        bucket = (cam, int(float(t) // 120.0))       # ~one 2-min segment region
        pend = self.__dict__.setdefault("_vbackfill_pending", set())
        seen = self.__dict__.setdefault("_vbackfill_seen", set())
        if bucket in pend or bucket in seen:         # in flight, or already resolved
            return
        pend.add(bucket)

        def work(_ctx):
            try:
                return eng.backfill_at(cam, float(t)) is not None
            except Exception:                        # noqa: BLE001
                return False

        def cb(ok):
            pend.discard(bucket)
            seen.add(bucket)                         # imported OR hub-lacks-it → don't hammer
            if ok and _alive(self):
                self._drive_video_preview()          # now local → re-resolve the head

        try:
            from .tasks import run_task
            run_task(work, title="Fetching video from the hub",
                     exclusive=f"vbackfill:{cam}:{bucket[1]}", on_done=cb)
        except Exception:                            # noqa: BLE001 — no runner (headless)
            cb(work(None))

    def _sync_video_cameras(self) -> None:
        vp = getattr(self, "video_preview", None)
        if vp is not None:
            # cameras were already enumerated OFF the paint thread by the coverage
            # refresh (_video_cover keys) — reuse that, don't os.listdir on the tick.
            before = self._shown_names()
            vp.refresh_cameras(list(self._video_cover))
            if self._split_restored and self._shown_names() != before:
                # the preview came or went: the split saved for the panes now shown
                self._vsplit.refresh()         # their heights with the new set first
                self._restore_split()

    # -- the window's size, place and split (this computer only) ---------------
    def _restore_geometry(self) -> None:
        """Open at the size and place (and maximised or not) the Timeline had when it
        was last closed on this computer; the default size when nothing readable
        is saved. Qt moves a place that is off every screen now back onto one."""
        v = app_settings().value(GEOMETRY_KEY, None)
        if v is None or (isinstance(v, str) and not v):
            return                             # nothing saved on this computer
        blob = None
        if isinstance(v, str):                 # base64, as this version writes it
            try:
                blob = QtCore.QByteArray.fromBase64(v.encode("ascii"))
            except UnicodeError:               # not base64 text
                blob = None
        elif (raw := _setting_bytes(v)) is not None:
            blob = QtCore.QByteArray(raw)      # the saveGeometry() bytes themselves
        if blob is None or not self.restoreGeometry(blob):
            log.info("timeline: the saved window size is unreadable; using the default")

    def save_geometry(self) -> None:
        """Remember the window's size and place on this computer. Only for a window
        that is up: one closed before it was shown has no place of its own."""
        if self.isVisible():
            app_settings().setValue(
                GEOMETRY_KEY, bytes(self.saveGeometry().toBase64().data()).decode("ascii"))

    def _shown_panes(self) -> list:
        """(name, splitter index) of the vertical split's shown panes, top first
        (the video preview hides itself when there is no camera)."""
        return [(name, i) for i, name in enumerate(self._pane_names)
                if not self._vsplit.widget(i).isHidden()]

    def _shown_names(self) -> list:
        return [name for name, _ in self._shown_panes()]

    def _restore_split(self) -> None:
        """Apply the split saved on this computer for the panes shown: at the first
        show, before the first paint, and when the video preview comes or goes.
        Whole pixels from the saved shares, so a split comes back to the pixel at
        the same height and in proportion at any other. The window may still change
        size right after it is shown (one reopened maximised gets its full size only
        then): the shares are laid again over every new height until the window has
        kept its size for a moment, or the user drags a divider. Nothing saved for
        these panes → the default (the ribbon tall enough for its rows)."""
        self._split_restored = True
        self._split_pending = None
        self._split_settle.stop()
        panes = self._shown_panes()
        shares = load_split_shares([name for name, _ in panes])
        if shares is None:
            return
        self._lay_split(panes, shares)
        self._split_pending = ([name for name, _ in panes], shares)
        self._split_settle.start()

    def _lay_split(self, panes, shares) -> None:
        """Size the shown `panes` ((name, index), top first) by `shares` over the
        height they have now; a hidden pane keeps its default."""
        sizes = self._vsplit.sizes()
        total = sum(sizes[i] for _, i in panes)
        new = list(self._split_default)        # a hidden pane keeps its default
        if total > 0:
            px = _apportion(shares, total)
        else:                                  # not laid out: Qt scales at layout
            px = [round(sh * _SPLIT_SCALE) for sh in shares]
        for (_, i), p in zip(panes, px, strict=True):
            new[i] = p
        self._vsplit.setSizes(new)

    def _split_resized(self) -> None:
        """The split changed height while the saved split settles: lay the saved
        shares over the new height (Qt would stretch the pixels laid at the old one,
        where the panes' minimum heights may have bent them)."""
        pending = self._split_pending
        if pending is None:
            return
        panes = self._shown_panes()
        if [name for name, _ in panes] != pending[0]:
            return                             # another set: _sync_video_cameras
        self._lay_split(panes, pending[1])
        self._split_settle.start()             # settled once the size holds a moment

    def _split_settled(self) -> None:
        self._split_pending = None             # from now on the user's resizes, as Qt

    def _split_moved(self, _pos: int, _index: int) -> None:
        self._split_pending = None             # the user's split from here on
        self._split_settle.stop()
        self._split_save.start()               # (re)armed by every move of a drag

    def save_split(self) -> None:
        """Remember the split the user dragged, as each shown pane's share (not
        pixels, so it holds at any window height), for this set of panes. Only a
        drag saves it: the default split follows the number of channels."""
        self._split_save.stop()
        panes = self._shown_panes()
        sizes = self._vsplit.sizes()
        px = [sizes[i] for _, i in panes]
        if not px or any(p <= 0 for p in px):
            return                             # not laid out: nothing to keep
        total = sum(px)
        saved = _saved_splits()
        saved["+".join(name for name, _ in panes)] = [
            round(p / total, _SPLIT_DIGITS) for p in px]
        app_settings().setValue(SPLIT_KEY, json.dumps(saved, sort_keys=True))

    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._split_restored:
            self._restore_split()

    def closeEvent(self, ev):
        # leave the head/view exactly as-is — the dockable Player controls the
        # head independently, so closing the scrubber changes nothing.
        self._save_state()                     # remember checked sources + speed
        if self._split_save.isActive():        # closed right after a drag
            self.save_split()
        self.save_geometry()                   # … and this window's size and place
        self._live_timer.stop(); self._preview_timer.stop()
        self._refresh_timer.stop(); self._cov_timer.stop()
        self._search_timer.stop(); self._split_settle.stop()
        if getattr(self, "video_preview", None) is not None:
            self.video_preview.stop()
        try:
            self._tc_unsub()
        except Exception:
            pass
        # once: a second closeEvent (close() then the app's own close at quit) used to
        # disconnect again and Qt warned "Failed to disconnect … _sync_media_marks"
        unsub, self._marker_unsub = self._marker_unsub, None
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass
        super().closeEvent(ev)

    def _refresh(self):
        for key in self._charts:
            self._refresh_one(key)

    def _refresh_one(self, key):
        p = self._charts.get(key)
        if p is None:
            return
        if hasattr(p, "_img"):                       # trace source → waterfall track
            self._refresh_waterfall(key, p)
            return
        mp = max(400, p.width() * 2)
        t0, t1 = self.t0, self.t1

        def draw(res):
            p2 = self._charts.get(key)
            if (p2 is None or p2 is not p or not _alive(p2)
                    or (t0, t1) != (self.t0, self.t1)):
                return                               # stale result / dead or rebuilt
            x, y = _envelope_midline(*res)           # clean line, not a zigzag band
            p2._curve.setData(x, y)
            p2.setXRange(t0, t1, padding=0)

        if self._reads is not None:
            # per-series key: a newer scrub supersedes the in-flight query
            self._reads.query(key, t0, t1, mp, key=("tl-query", key),
                              on_result=draw)
        else:
            draw(self.resolver.query(key, t0, t1, max_points=mp))

    def _refresh_waterfall(self, key, p):
        """Render a trace source as a spectrogram over the window (X = TIME, Y =
        swept axis, colour = log intensity). The block read goes off the GUI
        thread via the async facade; the binning + paint run in the callback."""
        t0, t1 = self.t0, self.t1

        def render(blocks):
            p2 = self._charts.get(key)
            if p2 is None or not _alive(p2) or (t0, t1) != (self.t0, self.t1):
                return                               # stale result / dead widget → drop
            self._draw_waterfall(p2, t0, t1, [b for b in blocks if len(b[0])])

        if self._reads is not None:
            self._reads.query_trace(key, t0, t1, 320, key=("tl-wf", key),
                                    on_result=render)
        else:
            render(self.resolver.query_trace(key, t0, t1, max_scans=320))

    def _draw_waterfall(self, p, t0, t1, blocks):
        """Bin the trace blocks by real time and paint the spectrogram — sparse
        scans (slow RGA) keep their true gaps, across ALL epochs in view.
        (t0/t1 == self.t0/self.t1 here: the caller guarded against a moved window.)"""
        from .panels import _time_binned
        x_ref = max(blocks, key=lambda b: b[0][-1])[2] if blocks else None
        scans = []
        for times, Y, x in blocks:
            if x_ref is None or len(x) != len(x_ref):
                continue                                  # different axis length → skip
            z = np.log10(np.clip(Y, 1e-12, None)).astype(np.float32)
            scans.extend((float(times[i]), z[i]) for i in range(len(times)))
        scans.sort(key=lambda s: s[0])
        img, _m = _time_binned(scans, self.t0, self.t1, 320)
        if img is None:
            p._img.clear()
            p.setXRange(self.t0, self.t1, padding=0)
            return
        finite = img[np.isfinite(img)]
        lvl = ([float(np.percentile(finite, 50)), float(finite.max())]
               if finite.size else [0.0, 1.0])
        p._img.setImage(img, autoLevels=False, levels=lvl)   # (time-rows, m) → X=time
        x0, x1 = float(x_ref[0]), float(x_ref[-1])
        p._img.setRect(QtCore.QRectF(self.t0, x0, self.t1 - self.t0, x1 - x0))
        p.setXRange(self.t0, self.t1, padding=0)
