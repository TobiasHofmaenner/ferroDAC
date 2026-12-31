"""Dashboard panels.

Display panels are sinks (virtual): they subscribe to the engine and render the
Sources routed to them. Input panels are sources (virtual): they drive a device
Sink via ``manager.write``.
"""

from __future__ import annotations

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QPointF, QRect, QRectF, QTimer, Qt
from qtpy.QtGui import (QColor, QFont, QFontMetricsF, QImage, QPainter, QPalette, QPen, QPixmap,
                        QPolygonF, QRadialGradient)
from qtpy.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLCDNumber,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import contextlib
import math
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable

import numpy as np
import pyqtgraph as pg

from ..core import panelorder, units
from ..core.markers import MEDIA, RECORDING
from ..core.plotbuffer import CurveBuffer
from ..core.reading import status_text
from ..core.sharedstate.ids import unique_id
from ..core.trace import Trace
from ..analysis.library import DEFAULT_GASES, LIBRARY
from ..vision.runner import FrameRef
from ._common import (EXPORT_THEMES, FLAG_COLOR, clock_text, color_for, export_theme,
                      fit_name, fmt, recording_entry)
from .logticks import Steps, log_tick_texts, log_ticks
from .taglabels import (
    cluster_labels,
    cluster_suffix,
    cluster_tooltip,
    label_on_later_side,
)
from .taglock import MENU_TEXT, lock_tip, note_refused_drag, tag_lock
from .widget import WIDGET_TYPES, Widget

# antialias=False (pyqtgraph's own default): curve AA is SOFTWARE rasterization on
# the GUI thread — measured 15-40× per paint (184 ms vs 9 ms @100k pts; the field's
# 0.8-2 s repaint stalls with 4-8 grow-mode curves). The peak-downsample envelope's
# zigzag masks the visual difference; text/axis rendering stays font-antialiased.
pg.setConfigOptions(antialias=False, background="#11151c", foreground="#c7d0db")

# Per-chart cap on an IMMEDIATE live draw (every drain tick, ~20 Hz): above this many
# points summed over a chart's dirty curves, the chart coalesces to its ~10 Hz trailing
# flush timer (see ChartPanel.feed). It equals one full CurveBuffer (_DEFAULT_CAP), so
# it only ever throttles a chart with SEVERAL long curves; a single-curve chart stays
# under it however long it runs. The load ACROSS charts (which this per-chart budget
# cannot see) is the dashboard-wide LiveDrawGovernor's job.
_LIVE_FLUSH_MAX = 120_000


class LiveDrawGovernor:
    """Dashboard-wide, closed-loop live redraw policy, shared by every chart.

    A per-chart point budget cannot see the total: eight single-curve charts at ~110k
    points each spent ~39 ms of every 50 ms drain on redraws. The governor watches the
    engine's drain-timer period instead (``period_fn`` → the Engine.period_ms EWMA, ms;
    None = no measurement): the timer firing late means the GUI thread is overloaded.
    ``immediate()`` turns False (throttled: charts coalesce to their ~10 Hz trailing
    timer) once the period exceeds ``enter_ms``, and True again only after it has
    dropped below ``leave_ms`` AND the throttle has held for ``min_dwell_s``. The gap
    between the two thresholds and the dwell keep it from flapping, since throttling
    itself shortens the period. Entering is immediate: it is the protective direction.
    Without a measurement the state is held. Qt-free (``now_fn`` is injectable)."""

    def __init__(self, period_fn, enter_ms: float = 75.0, leave_ms: float = 60.0,
                 min_dwell_s: float = 2.0, now_fn=time.monotonic):
        self._period_fn = period_fn
        self.enter_ms = float(enter_ms)
        self.leave_ms = float(leave_ms)
        self.min_dwell_s = float(min_dwell_s)
        self._now = now_fn
        self._throttled = False
        self._since = 0.0                     # when the throttle engaged

    def immediate(self) -> bool:
        """True → draw a live batch now; False → leave it to the trailing timer."""
        period = self._period_fn()
        if period is None:
            return not self._throttled
        if not self._throttled:
            if period > self.enter_ms:
                self._throttled = True
                self._since = self._now()
        elif (period < self.leave_ms
              and self._now() - self._since >= self.min_dwell_s):
            self._throttled = False
        return not self._throttled


def _budget_markers(markers, plot, axis=0, cap=150) -> dict:
    """The marker set a panel may MATERIALIZE: windowed to the visible time range
    (axis 0 = charts' X, 1 = waterfalls' Y) and capped at the `cap` most RECENT —
    every line/region (and its label TextItem) is a scene item repainted on every
    frame (bench: ~0.55-1.2 ms each; an uncapped lived-in catalog cost ~0.2-0.8 s
    PER REPAINT). Off-window/over-budget tags reappear on the next re-sync after the
    view moves (a settled user gesture; while not live-following, _MarkerRewindow)."""
    current = {m.id: m for m in markers}
    try:
        vb = plot.getPlotItem().vb if hasattr(plot, "getPlotItem") else plot.getViewBox()
        lo, hi = vb.viewRange()[axis]
    except Exception:                                # noqa: BLE001 — no view yet
        lo = hi = None
    if hi is not None and hi > lo:
        pad = 0.05 * (hi - lo)
        wlo, whi = lo - pad, hi + pad
        windowed = {mid: m for mid, m in current.items()
                    if m.t <= whi and (m.t_end if m.t_end is not None else m.t) >= wlo}
        # A view not yet framed on absolute time (fresh panel, Qt's default 0..1
        # range) windows EVERYTHING away — fall back to cap-only rather than hide
        # every marker until the first zoom/window arrives.
        if windowed or not current:
            current = windowed
    if len(current) > cap:
        current = dict(sorted(current.items(), key=lambda kv: kv[1].t)[-cap:])
    return current


# A tag line is context, not data (user request 2026-12-14: "behind the chart
# lines, and maybe a little more decent"): thin, faint and sparsely dashed in the
# tag's colour, and on a chart drawn BEHIND the curves; its label stays opaque and
# on top of them (_TagLabel). 150/255 of #ffd54f on the #11151c plot background
# still reads as a clear amber line; the hover highlight is opaque and solid. A
# waterfall's line lies ON its heatmap (an opaque image it cannot go behind), where
# a translucent line blends into the bright bands: opaque there, still thin and
# sparse. A recording span's edges on a chart use the same pen as a tag line.
_TAG_PEN_WIDTH = 1.0
_TAG_PEN_ALPHA = 150             # of the tag colour's own alpha, /255 (~60 %)
_TAG_PEN_ALPHA_ON_IMAGE = 255    # a waterfall's line, over the heatmap
_TAG_DASH = (3.0, 4.0)           # dash, gap in px (Qt's DashLine is a dense 4, 2)
# Z inside a ViewBox (pyqtgraph puts the curves at 0): a chart's tag lines lie
# above recording regions (-10) and uncertainty bands (-20) and below the curves;
# every tag label lies above curves, regions and lines (a waterfall keeps its lines
# at 11, ABOVE the opaque heatmap at 0, which would otherwise hide them); the
# hovered tag's line comes to 1000 and its label just above it. The legend is a
# child of the ViewBox itself, so it stays above all of these.
_TAG_LINE_Z = -5.0
_TAG_LABEL_Z = 50.0
_TAG_HL_LINE_Z = 1000.0
_TAG_HL_LABEL_Z = 1001.0


def _tag_pen(color, alpha: int = _TAG_PEN_ALPHA) -> QPen:
    """A tag line's pen (see _TAG_PEN_WIDTH): the tag colour at ``alpha``
    (_TAG_PEN_ALPHA on a chart, _TAG_PEN_ALPHA_ON_IMAGE on a waterfall), 1 px,
    _TAG_DASH."""
    c = pg.mkColor(color)
    c.setAlpha(round(c.alpha() * alpha / 255))
    pen = pg.mkPen(c, width=_TAG_PEN_WIDTH)
    pen.setDashPattern(list(_TAG_DASH))
    return pen


def _recolor_line(line, color) -> bool:
    """Bring a materialized tag line (and its label) to the tag's current colour.
    The items are reused across re-syncs, so an edit of the colour must restyle
    them in place; returns True when something changed."""
    pen = _tag_pen(color, getattr(line, "pen_alpha", _TAG_PEN_ALPHA))
    if line.pen.color() == pen.color():
        return False
    line.setPen(pen)
    label = getattr(line, "label", None)
    if label is not None:
        label.setColor(color)
    return True


def _recolor_region(reg, color) -> None:
    """A chart's recording region's boundary lines follow the tag's colour, in a
    tag line's pen (_tag_pen; the fill stays the kind's tint)."""
    pen = _tag_pen(color)
    for ln in getattr(reg, "lines", ()):
        if ln.pen.color() != pen.color():
            ln.setPen(pen)


_TAG_LABEL_FILL = (10, 14, 19, 180)


class _TagLabel(pg.InfLineLabel):
    """A tag line's label (charts and waterfalls; geometry: ui/taglabels.py).

    On a chart's vertical line the text runs TOP-DOWN along the line, starting
    near the top of the plot; on a waterfall's horizontal line it lies along the
    line, centred. Which side of its line it sits on is set by _TagLabels at each
    layout (``present``), never per frame: the EARLIER-time side (left of a chart
    line, below a waterfall line), so the newest tag at the live edge is never
    clipped, or the later one within one label thickness of the view's earliest
    edge (taglabels.label_on_later_side). Deciding it with the grouping keeps the
    two consistent: a side flip on a pan could otherwise slide a label onto its
    neighbour's.

    ``base`` is the tag's own label, ``suffix`` the " +N" of the cluster it
    represents, ``collapsed`` whether its label is hidden (a newer tag of its
    cluster shows it, or the line is off screen). A label longer than the plot
    has room for along the line is cut with "…" before the suffix, so a "+N"
    always shows. The text is shown verbatim: pyqtgraph's own label
    str.format()s it with the line's {value}, so a tag label holding braces
    raised and broke the whole marker sync.

    Unlike pyqtgraph's, the label does not stay a child of its line: Qt stacks a
    child with its parent, and a chart draws its tag lines behind the curves
    (_TAG_LINE_Z) while their labels must stay readable on top of them. Once the
    line is in a plot the label is its SIBLING, in the line's parent (the
    ViewBox's child group) at _TAG_LABEL_Z, placed in that parent's (= view)
    coordinates from the view range (updatePosition); the line (_TagLine)
    carries it along: into and out of the plot, to every new position (also a
    re-sync's move with the line's signals blocked) and hidden with it. No extra
    scene item per tag."""

    def __init__(self, line, text: str, color, vertical: bool):
        text = text or ""
        self.base = text
        self.suffix = ""
        self.collapsed = False
        self.later = False                       # on the later-time side of the line
        self._room = None                        # px along the line for the text
        self._vertical = vertical
        self._shown = True                       # the explicit visibility last set
        if vertical:
            # angle -90: text runs top-down. In the text's own frame x points down
            # the screen and y to the left, so anchor (0, 0) = the text starts at
            # the label position (near the top) and lies LEFT of the line; (0, 1)
            # = right of it. It runs from 98 % of the plot height to the bottom.
            position, angle = 0.98, -90
            self._sides = ((0.0, 0.0), (0.0, 1.0))
        else:
            # horizontal text, centred along the line: (0.5, 0) hangs below the
            # line (earlier time: a waterfall's time grows upwards), (0.5, 1) above
            position, angle = 0.5, 0
            self._sides = ((0.5, 0.0), (0.5, 1.0))
        self.room_fraction = position if vertical else 1.0
        super().__init__(line, text=text, position=position,
                         anchors=[self._sides[0], self._sides[0]], color=color,
                         fill=_TAG_LABEL_FILL, angle=angle)
        # pyqtgraph moves it on the line's signal and made it the line's child:
        # the line drives it through _TagLine.itemChange instead, and moves it to
        # its own parent as it is added to a plot (class doc)
        line.sigPositionChanged.disconnect(self.valueChanged)
        self.setZValue(_TAG_LABEL_Z)
        self.follow_line()

    def valueChanged(self):
        if not self.isVisible():
            return
        self.setText(self.format)                # verbatim (setText skips a no-op)
        self.updatePosition()

    def updatePosition(self):
        """At ``orthoPos`` of the view along the line, in the coordinates of the
        parent it shares with the line (the view's). A hidden label is placed
        when it is shown again."""
        if not self.isVisible() or self.parentItem() is None:
            return
        vb = self.line.getViewBox()
        if not isinstance(vb, pg.ViewBox):
            return
        (x0, x1), (y0, y1) = vb.viewRange()
        at, f = self.line.pos(), self.orthoPos   # (value, 0) vertical, (0, value) not
        self.setPos(QPointF(at.x(), y0 + f * (y1 - y0)) if self._vertical
                    else QPointF(x0 + f * (x1 - x0), at.y()))
        self.setAnchor(self.anchors[0])

    def follow_line(self) -> None:
        """Live in the line's parent; leave the scene when the line has none (it
        was removed from its plot)."""
        parent = self.line.parentItem()
        if parent is None:
            scene = self.scene()
            if scene is not None:
                scene.removeItem(self)           # also detaches it from its parent
        elif parent is not self.parentItem():
            self.setParentItem(parent)
            self.updatePosition()

    def apply_visible(self) -> None:
        """Shown unless collapsed or its line is hidden."""
        want = not self.collapsed and self.line.isVisible()
        if want != self._shown:
            self._shown = want
            self.setVisible(want)

    def thickness(self) -> float:
        """The label's extent across its line, px (its text height incl. margins)."""
        return float(self.textItem.boundingRect().height())

    def set_base(self, text: str) -> None:
        """The tag's label was edited; the layout that ends every re-sync shows it."""
        self.base = text or ""

    def _fitted(self) -> str:
        """base + suffix, the base cut with "…" when the plot is too short for
        both (the suffix must stay readable: it is the only sign of a cluster)."""
        full = self.base + self.suffix
        if self._room is None:
            return full
        fm = QFontMetricsF(self.textItem.font())
        avail = self._room - 2.0 * self.textItem.document().documentMargin() - 2.0
        if fm.horizontalAdvance(full) <= avail:
            return full
        base = fm.elidedText(self.base, Qt.TextElideMode.ElideRight,
                             max(avail - fm.horizontalAdvance(self.suffix), 0.0))
        return (base + self.suffix) if base else (self.suffix.strip() or base)

    def _show_text(self, text: str) -> None:
        if self.format != text:                  # setFormat relayouts the text
            self.setFormat(text)

    def collapse(self) -> None:
        """Hide the label (a newer tag of its cluster shows it, or off screen)."""
        if not self.collapsed:
            self.collapsed = True
            self.apply_visible()

    def present(self, suffix: str, tip: str, later: bool = False,
                room: float | None = None) -> None:
        """Show the label as its cluster's representative, on the ``later`` side
        of its line, fitted to ``room`` px along it; touches only what changed
        (the text first, so a label being re-shown lays out once)."""
        self.suffix = suffix
        self._room = room
        self._show_text(self._fitted())
        if self.toolTip() != tip:
            self.setToolTip(tip)
        if later != self.later:
            self.later = later
            side = self._sides[1 if later else 0]
            self.anchors = [side, side]
            self.updatePosition()
        if self.collapsed:
            self.collapsed = False
            self.apply_visible()


class _TagLine(pg.InfiniteLine):
    """A tag's line. Its label (``.label``, a _TagLabel; an unlabeled line has
    none) is its sibling, not its child, so the line carries it along: to its
    parent (into and out of the plot), to its position, and hidden with it.
    ``pen_alpha`` is its _tag_pen's alpha, kept for a colour edit.
    ``lock_held``: the tag lock holds a tag that could be dragged (_apply_tag_lock);
    a drag on it moves the view and says why the tag did not move
    (_hint_held_tag_drags)."""

    pen_alpha = _TAG_PEN_ALPHA
    lock_held = False

    def itemChange(self, change, value):
        ret = super().itemChange(change, value)
        label = getattr(self, "label", None)
        if label is not None:
            if change == self.GraphicsItemChange.ItemPositionHasChanged:
                label.updatePosition()
            elif change == self.GraphicsItemChange.ItemParentHasChanged:
                label.follow_line()
            elif change == self.GraphicsItemChange.ItemVisibleHasChanged:
                label.apply_visible()
        return ret


class _TagRegion(pg.LinearRegionItem):
    """A recording's span on a chart or a waterfall. ``lock_held`` as on _TagLine."""

    lock_held = False


def _holds_tag(item) -> bool:
    """``item`` is a tag line, or a recording's EDGE, that the tag lock holds. A
    recording's body is not: inside a long recording a drag is how the view is
    panned, and a word on every such pan would be noise."""
    if isinstance(item, _TagLine):
        return item.lock_held
    region = item.parentItem() if isinstance(item, pg.InfiniteLine) else None
    return isinstance(region, _TagRegion) and region.lock_held and item in region.lines


def _hint_held_tag_drags(vb) -> None:
    """A drag on ``vb`` (a panel's time view) that starts on a tag the lock holds
    says so in the status bar (taglock.note_refused_drag). The held item is not
    draggable, so pyqtgraph hands the drag to the view, which pans as usual; the
    view is the one place every such drag reaches: a chart's tag lines sit below
    its view box in pyqtgraph's drag order (behind the curves), a waterfall's above.
    Wraps this view box's mouseDragEvent (_TagMenuEntry wraps raiseContextMenu)."""
    inner = vb.mouseDragEvent

    def drag(ev, axis=None, inner=inner, vb=vb):
        if ev.isStart() and axis is None:            # over the plot, not an axis
            scene = vb.scene()
            if scene is not None and any(_holds_tag(it) for it in scene.itemsNearEvent(ev)):
                note_refused_drag(ev)
        inner(ev, axis=axis)
    vb.mouseDragEvent = drag


def _apply_tag_lock(item, m) -> None:
    """Make a tag's line or a recording's span draggable exactly when the tag may
    be dragged now: a movable tag (core.tag.is_movable) while the tag lock is off.
    A held item drops its hover highlight, and so do a recording's edges, which
    have their own (none takes hover events any more, so the mouse leaving it
    would never clear it)."""
    lock = tag_lock()
    can = lock.can_drag(m)
    if bool(item.movable) != can:
        item.setMovable(can)
        if not can:
            item.setMouseHover(False)
            for edge in getattr(item, "lines", ()):     # a recording's two edges
                edge.setMouseHover(False)
    item.lock_held = lock.holds(m)


def _drag_refused(panel, mid: str) -> bool:
    """A finished drag of tag ``mid``'s item that the tag lock (or the tag's pin)
    forbids — a drag begun before the lock was switched on, a stray signal: put
    the item back at the tag's time and refuse it. Normally such an item is not
    draggable at all (_apply_tag_lock); this guards the model all the same."""
    m = panel.markers.get(mid)
    if m is not None and tag_lock().can_drag(m):
        return False
    panel._sync_markers()                    # snaps the item back to the tag
    return True


def _tag_line(pos, angle: int, movable: bool, color, label,
              alpha: int = _TAG_PEN_ALPHA) -> pg.InfiniteLine:
    """A tag's line (_tag_pen at ``alpha``), with a _TagLabel unless ``label`` is
    None (a line without a label has NO ``.label`` attribute, like pyqtgraph's
    own)."""
    line = _TagLine(pos=pos, angle=angle, movable=movable, pen=_tag_pen(color, alpha))
    line.pen_alpha = alpha
    if label is not None:
        line.label = _TagLabel(line, label, color, vertical=angle == 90)
    return line


class _TagLabels:
    """Collapses a panel's overlapping tag labels: tags closer on screen than a
    label is thick show ONE label, the newest tag's, as "label +N", with every
    tag of the cluster in its hover tooltip (ui/taglabels.py). All the lines stay
    drawn; only the folded labels, and those of lines off screen, are hidden.

    ``layout()`` runs at the end of every marker re-sync (the set, a label or a
    colour changed, or the materialized window moved) and, throttled (120 ms,
    start-if-idle, so a continuously changing view cannot starve it), when the
    view changed in a way that changes the grouping or the labels:
      * the time axis' SCALE (px per second: a zoom or a resize) moved > 1 %;
      * the plot's size ACROSS the time axis changed (the room a label has along
        its line, so where a long one is cut);
      * a labelled line crossed the view's edges or the earliest-edge band in
        which its label switches side (the layout caches the lines' sorted times
        and bisects them per view change: O(log n)).
    Any other pan, the live autorange scroll included, keeps every pixel
    distance and every side as they were and lays nothing out. Only the labels
    whose visibility, text, tooltip or side changes are touched."""

    _TOL = 0.01          # relative scale change that re-lays the labels out
    _INTERVAL_MS = 120

    def __init__(self, panel, vb, axis: int, lines_fn):
        self._vb = vb
        self._axis = axis                    # 0 = X (charts), 1 = Y (waterfalls)
        self._lines_fn = lines_fn            # () -> the materialized tag lines
        self._scale = None                   # px per second at the last layout
        self._across = None                  # px across the time axis, ditto
        self._vals: list = []                # sorted labelled line times, ditto
        self._band_s = 0.0                   # the side-switch band, seconds
        self._bands = (0, 0, 0)              # _crossings() at the last layout
        self.timer = QTimer(panel)
        self.timer.setSingleShot(True)
        self.timer.setInterval(self._INTERVAL_MS)
        self.timer.timeout.connect(self.layout)
        sig = vb.sigXRangeChanged if axis == 0 else vb.sigYRangeChanged
        sig.connect(self._on_view_changed)
        vb.sigResized.connect(self._on_view_changed)

    def _view(self):
        """(earliest, latest visible time, px per second, px across the time axis),
        or None without geometry."""
        try:
            lo, hi = self._vb.viewRange()[self._axis]
        except Exception:                    # noqa: BLE001 — no view yet
            return None
        w, h = float(self._vb.width()), float(self._vb.height())
        ext, across = (w, h) if self._axis == 0 else (h, w)
        if not hi > lo or ext <= 0:
            return None
        return float(lo), float(hi), ext / float(hi - lo), across

    def _crossings(self, lo: float, hi: float) -> tuple:
        """How many labelled lines lie before the view, before the end of the
        earliest-edge band, and up to the view's latest edge."""
        v = self._vals
        return (bisect_left(v, lo), bisect_left(v, lo + self._band_s),
                bisect_right(v, hi))

    def _on_view_changed(self, *_a) -> None:
        if self.timer.isActive():
            return
        view = self._view()
        if view is None:
            return
        lo, hi, scale, across = view
        last = self._scale
        if (last is None or abs(scale - last) > self._TOL * last
                or self._across is None or abs(across - self._across) > 0.5
                or self._crossings(lo, hi) != self._bands):
            self.timer.start()

    def flush(self) -> None:
        """Lay out now what the throttle timer still holds (an image export)."""
        if self.timer.isActive():
            self.timer.stop()
            self.layout()

    def layout(self) -> None:
        lines = sorted((ln for ln in self._lines_fn()
                        if isinstance(getattr(ln, "label", None), _TagLabel)),
                       key=lambda ln: ln.value())
        view = self._view()
        self._vals = [float(ln.value()) for ln in lines]
        self._scale = self._across = None
        if view is None:                     # no geometry yet: every label as it is;
            for ln in lines:                 # the first resize lays out
                ln.label.present("", "", ln.label.later, None)
            return
        lo, hi, scale, across = view
        self._scale, self._across = scale, across
        size = max((ln.label.thickness() for ln in lines), default=0.0)
        self._band_s = size / scale
        self._bands = self._crossings(lo, hi)
        if not lines:
            return
        pos = [(v - lo) * scale for v in self._vals]
        groups = cluster_labels(pos, size, extent=(hi - lo) * scale)
        shown = {g[-1] for g in groups}
        for i, ln in enumerate(lines):       # folded, or the line is off screen
            if i not in shown:
                ln.label.collapse()
        for group in groups:
            i = group[-1]
            rep = lines[i].label
            members = [(self._vals[j], lines[j].label.base) for j in group]
            rep.present(cluster_suffix(len(group)), cluster_tooltip(members),
                        label_on_later_side(pos[i], size), across * rep.room_fraction)


class _MarkerRewindow:
    """Re-windows a PARKED/PLAYING panel's markers when its time view moves away from
    the span they were last windowed to (_budget_markers materializes only the view
    + a 5% pad). Without it a view moved by anything but a user gesture — the
    autorange onto a newly parked window, zoom_time, a programmatic setXRange, a
    sliding PLAYING window — keeps the OLD window's tags and shows none of the new.

    Hooks the time axis' range signal (sigXRangeChanged on charts, sigYRangeChanged
    on waterfalls) and re-syncs when the new range leaves the last windowed span plus
    the same 5% pad, or zooms in to half that span or less (the item cap and the
    label budget may then pick other tags). Throttled start-if-idle on a 150 ms
    single-shot (not restarted per change), so a continuously sliding view still
    re-syncs every ~150 ms while it keeps leaving the span.

    LIVE is untouched: while ``panel.live_follow`` is true every change is ignored —
    the live autorange moves the view per tick, and re-syncing per tick churned the
    items and made the tag lines flash (a17359c). The panel calls mark() at the end
    of each _sync_markers to record the span it windowed against."""

    _PAD = 0.05          # = _budget_markers' window pad
    _ZOOM_IN = 0.5       # a view this fraction of the windowed span (or less) re-syncs

    def __init__(self, panel, vb, axis, timer=None):
        self._panel = panel
        self._vb = vb
        self._axis = axis                    # 0 = X (charts), 1 = Y (waterfalls)
        self._span = None                    # (lo, hi) last windowed; None = unknown
        if timer is None:
            timer = QTimer(panel)
            timer.setSingleShot(True)
            timer.setInterval(150)
            timer.timeout.connect(panel._sync_markers)
        self.timer = timer
        sig = vb.sigXRangeChanged if axis == 0 else vb.sigYRangeChanged
        sig.connect(self._on_range)

    def mark(self):
        """Record the view span the markers were just windowed to."""
        try:
            lo, hi = self._vb.viewRange()[self._axis]
        except Exception:                    # noqa: BLE001 — no view yet
            lo = hi = None
        self._span = (float(lo), float(hi)) if hi is not None and hi > lo else None

    def _on_range(self, _vb, rng):
        p = self._panel
        if p.live_follow or p.markers is None or self.timer.isActive():
            return
        span = self._span
        if span is not None:
            lo, hi = float(rng[0]), float(rng[1])
            lo0, hi0 = span
            pad = self._PAD * (hi0 - lo0)
            if (lo >= lo0 - pad and hi <= hi0 + pad
                    and hi - lo > self._ZOOM_IN * (hi0 - lo0)):
                return                       # still inside what was windowed
        self.timer.start()


class _TagMenuEntry:
    """*Add tag at <time>…* at the head of a ViewBox's right-click menu: the data
    time under the cursor — x on a time chart (``axis`` 0), y on a waterfall (1) —
    is recorded on ``owner._menu_t`` as the menu is raised (ChartPanel's
    *Procedures ▸* submenu reads the same stamp) and handed to
    ``owner.on_add_tag(t)``, the app's tag dialog (a user request: tag the moment
    you see on the curve, not "now"). The entry stays hidden until that hook is
    wired — its text and visibility refresh as the menu opens, so a plain attribute
    assignment is enough — and an off-screen copy, which never is, shows
    pyqtgraph's menu unchanged.

    *Add recording at <time>…* follows it (user request #17), wired the same way
    through ``owner.on_add_recording(t, visible)``: ``visible`` is the time span the
    view shows along that axis, the recording's end a tenth of it later, never
    past now. At a moment that is now or later the entry is disabled and says so
    (``recording_entry``). *Lock tags* follows them (``lock``, checkable): the tag
    lock (ui/taglock.py), shown once the panel draws tags (``owner.markers`` is set)."""

    def __init__(self, owner, vb, axis: int = 0):
        self.owner = owner
        self.axis = axis
        self.action = None
        self.rec_action = None
        self.lock = None
        self.sep = None
        self._vb = vb
        menu = getattr(vb, "menu", None)
        if vb is None or menu is None:
            return
        menu.setToolTipsVisible(True)
        first = menu.actions()[0] if menu.actions() else None
        self.action = menu.addAction("Add tag here…")
        self.action.triggered.connect(self.trigger)
        menu.insertAction(first, self.action)        # moved before pyqtgraph's View All
        self.rec_action = menu.addAction("Add recording here…")
        self.rec_action.triggered.connect(self.trigger_recording)
        menu.insertAction(first, self.rec_action)
        self.lock = menu.addAction(MENU_TEXT)
        self.lock.setCheckable(True)
        self.lock.triggered.connect(tag_lock().set_locked)
        menu.insertAction(first, self.lock)
        self.sep = menu.insertSeparator(first)
        menu.aboutToShow.connect(self.refresh)
        self.refresh()
        raise_menu = vb.raiseContextMenu

        def raise_with_time(ev, raise_menu=raise_menu, vb=vb):
            try:
                p = vb.mapSceneToView(ev.scenePos())
                owner._menu_t = float(p.y() if axis else p.x())
            except (AttributeError, TypeError, ValueError):
                owner._menu_t = None
            raise_menu(ev)
        vb.raiseContextMenu = raise_with_time

    def time(self) -> float:
        """The last right-click's data time (now, before any)."""
        t = getattr(self.owner, "_menu_t", None)
        return float(t) if t is not None else time.time()

    def visible(self) -> "float | None":
        """The time span the view shows along the time axis (None without one)."""
        try:
            lo, hi = self._vb.viewRange()[self.axis]
        except (AttributeError, IndexError, TypeError, ValueError):
            return None
        span = float(hi) - float(lo)
        return span if span > 0 else None

    def refresh(self) -> None:
        act, rec, sep = self.action, self.rec_action, self.sep
        if act is None or rec is None or sep is None:
            return
        wired = getattr(self.owner, "on_add_tag", None) is not None
        rec_wired = getattr(self.owner, "on_add_recording", None) is not None
        act.setVisible(wired)
        rec.setVisible(rec_wired)
        tags = getattr(self.owner, "markers", None) is not None
        if self.lock is not None:
            locked = tag_lock().locked()
            self.lock.setVisible(tags)
            self.lock.setChecked(locked)
            self.lock.setToolTip(lock_tip(locked))
        sep.setVisible(wired or rec_wired or tags)
        if wired:
            act.setText(f"Add tag at {clock_text(self.time())}…")
        if rec_wired:
            text, enabled, tip = recording_entry(self.time(), self.visible())
            rec.setText(text)
            rec.setEnabled(enabled)
            rec.setToolTip(tip)

    def trigger(self) -> None:
        cb = getattr(self.owner, "on_add_tag", None)
        if cb is not None:
            cb(self.time())

    def trigger_recording(self) -> None:
        cb = getattr(self.owner, "on_add_recording", None)
        if cb is not None:
            cb(self.time(), self.visible())


def _rename_curve(legend, curve, source) -> None:
    """Give a drawn curve, and its legend entry, the source's present label."""
    name = getattr(source, "label", source.name)
    curve.opts["name"] = name
    if legend is None:
        return
    label = legend.getLabel(curve)
    if label is not None:
        label.setText(name)
        legend.updateSize()


def _repaint_legend(legend) -> None:
    """Repaint a pyqtgraph legend's samples: they draw their curve's pen when
    painted, so a recoloured curve shows in the legend at once."""
    for sample, _label in getattr(legend, "items", None) or ():
        sample.update()


class Panel(Widget):
    """Base class for a BUILT-IN display panel = the public `Widget` contract plus
    any ferroDAC-internal conveniences. Built-ins subclass this; third-party widget
    plugins subclass `Widget` directly (so internal additions here never leak into
    the plugin API). `kind` defaults to "panel" for legacy callers."""

    kind = "panel"
    #: LIVE-FOLLOW hint (ChartFeed.reconcile flips it on mode changes): while the
    #: view follows the live edge, marker-drawing panels keep their materialized
    #: item population SMALL (the view transform changes on every advance, and each
    #: scene item pays per-paint geometry work); parked/review views get the full
    #: budget + labels. It also gates _MarkerRewindow: only a view that is NOT
    #: following re-windows its markers as the view moves.
    live_follow = True

    def flush_pending_draws(self) -> None:
        """Draw now whatever a throttle timer is still holding back, so an image
        export renders the data the panel already has. Default: nothing held."""

    def recolor_source(self, key) -> None:
        """Channel ``key`` has a new colour (``color_for``): redraw it in place.
        Default: nothing drawn in a channel's colour."""

    def rename_source(self, key, source) -> None:
        """Channel ``key`` has a new label (a rename, or another device of the same
        name came up): show it in place, so its data, order and view stay. Default:
        nothing shown under a channel's name."""

    def _on_tag_lock(self, _locked: bool = True) -> None:
        """The tag lock was switched: a panel that draws tags re-syncs them, which
        makes each one draggable or not (_apply_tag_lock)."""
        sync = getattr(self, "_sync_markers", None)
        if sync is not None:
            sync()

    #: callback() when the user changed what this panel's view keeps on this bench
    #: (a chart's Y zoom, a waterfall's colour range) — set by the Dashboard
    on_view_changed: Callable[[], None] | None = None

    def view_state(self) -> "dict | None":
        """What this panel's view keeps on this bench only, per layout (DESIGN
        §8.5.2, Q-A4): a chart's Y zoom, a waterfall's colour range. None: nothing
        (the view fits itself). Default: nothing."""
        return None

    def set_view_state(self, state) -> None:
        """Bring back a ``view_state()`` this bench kept. Default: ignore."""

    def _view_may_have_changed(self) -> None:
        """A user's act on the view: tell the Dashboard when what view_state() keeps
        changed (so the app saves it with this bench's session)."""
        now = self.view_state()
        if now != getattr(self, "_view_told", None):
            self._view_told = now
            if self.on_view_changed is not None:
                self.on_view_changed()


# -- a legend whose place is part of the arrangement (DESIGN §8.5.3, PR 15) --------
#: where a plot's legend sits until the user drags it: 10 px in from the top-right
#: corner of the plot area (pyqtgraph's offset; a negative x counts from the right)
LEGEND_OFFSET = (-10, 10)


class _Legend(pg.LegendItem):
    """A plot's legend. The user can drag it aside (pyqtgraph anchors it then to the
    nearest corner, at a fraction of the plot area); a finished drag calls
    ``on_moved`` so the arrangement takes it, and ``placed`` is that fraction (None:
    the default place, LEGEND_OFFSET). A legend let go partly outside the plot
    area is put back inside it, at its edge, so it is never lost from sight."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_moved: Callable[[], None] | None = None
        self.placed: "list | None" = None

    def mouseDragEvent(self, ev):  # noqa: N802 — pyqtgraph override
        super().mouseDragEvent(ev)
        if ev.button() == Qt.MouseButton.LeftButton and ev.isFinish():
            frac = legend_fraction(self)
            if frac is not None:
                place_legend(self, frac)          # (inside the plot area)
                if self.on_moved is not None:
                    self.on_moved()


def add_legend(plot) -> _Legend:
    """The legend of a PlotWidget or PlotItem, made as a ``_Legend`` (pyqtgraph's
    addLegend makes a plain one) in its default place."""
    pi = plot if isinstance(plot, pg.PlotItem) else plot.getPlotItem()
    if not isinstance(pi.legend, _Legend):
        pi.legend = _Legend(offset=LEGEND_OFFSET)
        pi.legend.setParentItem(pi.vb)
    return pi.legend


def legend_fraction(legend) -> "list | None":
    """Where ``legend`` sits, as pyqtgraph anchors a dragged one: the position of its
    corner nearest to the plot area's edges, as fractions [x, y] of the plot area
    (a value below 0.5 means its left or top edge is the anchored one). None while
    the plot area has no size."""
    parent = legend.parentItem()
    if parent is None:
        return None
    br = legend.mapRectToParent(legend.boundingRect())
    pbr = parent.boundingRect()
    if pbr.width() <= 0 or pbr.height() <= 0:
        return None
    if abs(br.left() - pbr.left()) < abs(br.right() - pbr.right()):
        x = br.left()
    else:
        x = br.right()
    if abs(br.top() - pbr.top()) < abs(br.bottom() - pbr.bottom()):
        y = br.top()
    else:
        y = br.bottom()
    fx = min(1.0, max(0.0, (x - pbr.left()) / pbr.width()))
    fy = min(1.0, max(0.0, (y - pbr.top()) / pbr.height()))
    return [round(fx, 4), round(fy, 4)]


def place_legend(legend, frac) -> None:
    """Put ``legend`` at ``frac`` (legend_fraction's [x, y]), anchored as a drag
    leaves it, so it keeps that place at any plot size; None: its default place."""
    if legend.parentItem() is None:
        return
    if frac is None:
        legend.setOffset(LEGEND_OFFSET)
        legend.placed = None
        return
    fx, fy = float(frac[0]), float(frac[1])
    legend.anchor(itemPos=(0 if fx < 0.5 else 1, 0 if fy < 0.5 else 1),
                  parentPos=(fx, fy))
    legend.placed = [round(fx, 4), round(fy, 4)]


class _LegendPanel:
    """Mixin of the panels with a legend (chart, spectrum, spectrum + waterfall):
    its place on this bench is part of the arrangement (``legend_place`` /
    ``place_legend``)."""

    _legend: "_Legend | None" = None

    def legend_item(self) -> "_Legend | None":
        return self._legend

    def legend_place(self) -> "list | None":
        """The legend's place as fractions of the plot area, None at its default."""
        legend = self._legend
        return list(legend.placed) if legend is not None and legend.placed else None

    def place_legend(self, frac) -> None:
        if self._legend is not None:
            place_legend(self._legend, frac)



class PanelConfigDialog(QDialog):
    """A generic settings dialog built from a panel's config_fields()."""

    def __init__(self, title, fields, parent=None, on_export=None):
        super().__init__(parent)
        self.setWindowTitle(f"Configure · {title}")
        self.setMinimumWidth(280)
        form = QFormLayout(self)
        self._w = {}
        for key, label, kind, value, opts in fields:
            w = self._make(kind, value, opts)
            self._w[key] = (kind, w)
            form.addRow(label, w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        if on_export is not None:                  # plot panels: a sub-dialog for exports
            btn = bb.addButton("Export…", QDialogButtonBox.ActionRole)
            btn.setToolTip("Configure how this panel renders to an image export")
            btn.clicked.connect(lambda: on_export())
        form.addRow(bb)

    @staticmethod
    def _make(kind, value, opts):
        if kind == "bool":
            w = QCheckBox()
            w.setChecked(bool(value))
            return w
        if kind in ("int", "float"):
            w = QSpinBox() if kind == "int" else QDoubleSpinBox()
            w.setRange(opts.get("min", -1e12), opts.get("max", 1e12))
            if kind == "float":
                w.setDecimals(opts.get("decimals", 4))
                w.setSingleStep(opts.get("step", 0.1))
            else:
                w.setSingleStep(int(opts.get("step", 1)))
            if opts.get("suffix"):
                w.setSuffix(opts["suffix"])
            w.setValue(value if value is not None else 0)
            return w
        if kind == "choice":
            w = QComboBox()
            for v, lbl in opts.get("options", []):
                w.addItem(lbl, v)
            ix = w.findData(value)
            if ix >= 0:
                w.setCurrentIndex(ix)
            return w
        w = QLineEdit("" if value is None else str(value))
        return w

    def values(self) -> dict:
        out = {}
        for key, (kind, w) in self._w.items():
            if kind == "bool":
                out[key] = w.isChecked()
            elif kind in ("int", "float"):
                out[key] = w.value()
            elif kind == "choice":
                out[key] = w.currentData()
            else:
                out[key] = w.text()
        return out


class ExportConfigDialog(QDialog):
    """Configure plot-export render settings (pixels + DPI + theme) with a LIVE
    preview. Generic: ``render_preview(spec)`` returns a QPixmap rendered at the
    given size and theme (the caller knows how — ImageExporter on the panel), or
    None for a placeholder. Used for a per-panel override (``overridable=True``) or
    the project default. Keys of ``spec`` it has no control for (a later version's)
    are handed back in ``result_spec`` as they came, so OK never drops a key this
    build does not know (up to 1.4.4 it dropped "theme"); so is a ``theme`` value
    it does not know, unless the user picks a theme. ``fallback`` (a per-panel
    dialog's: the project default) is what the preview and the size readout show
    while the override is unticked, since that is what the chart exports at."""

    _KEYS = ("width", "height", "dpi", "theme")

    def __init__(self, spec, render_preview, parent=None, title="Export settings",
                 overridable=False, overriding=False, fallback=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._render = render_preview
        self._fallback = dict(fallback) if fallback is not None else None
        spec = spec or {}
        self._kept = {k: v for k, v in spec.items() if k not in self._KEYS}
        # a theme this build does not know (a later version's) shows as the Light
        # it exports at here, and is written back as it came unless changed
        raw = spec.get("theme")
        self._theme_unknown = (raw if raw is not None
                               and str(raw).strip().lower() not in EXPORT_THEMES
                               else None)
        root = QHBoxLayout(self)

        left = QVBoxLayout()
        form = QFormLayout()
        self._w = QSpinBox(); self._w.setRange(64, 10000); self._w.setSingleStep(80)
        self._w.setSuffix(" px"); self._w.setValue(int(spec.get("width", 1600)))
        self._h = QSpinBox(); self._h.setRange(0, 10000); self._h.setSingleStep(80)
        self._h.setSuffix(" px"); self._h.setSpecialValueText("auto")
        self._h.setValue(int(spec.get("height", 0)))
        self._dpi = QSpinBox(); self._dpi.setRange(0, 1200); self._dpi.setSingleStep(10)
        self._dpi.setSuffix(" dpi"); self._dpi.setValue(int(spec.get("dpi", 96)))
        # Light (the default): white paper, dark axes, each curve in a darker shade
        # of its colour where the screen's pastel would be faint on white; Dark: the
        # chart as the screen shows it (DESIGN §14, 2026-12-18)
        self._theme = QComboBox()
        for theme in EXPORT_THEMES:
            self._theme.addItem(theme.capitalize(), theme)
        self._theme.setCurrentIndex(self._theme.findData(export_theme(spec)))
        self._theme.setToolTip(
            "Light: white background and dark axes, for documents and print; a curve\n"
            "keeps its colour, in a darker shade where it would be faint on white.\n"
            "Dark: the chart as it looks on screen.")
        form.addRow("Width", self._w)
        form.addRow("Height", self._h)
        form.addRow("DPI", self._dpi)
        form.addRow("Theme", self._theme)
        left.addLayout(form)

        self._override = None
        if overridable:
            self._override = QCheckBox("Override the project default")
            self._override.setChecked(bool(overriding))
            self._override.toggled.connect(self._on_override)
            left.addWidget(self._override)

        self._phys = QLabel("")
        self._phys.setStyleSheet("color:#8b95a4; font-size:11px;")
        self._phys.setWordWrap(True)
        left.addWidget(self._phys)
        left.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        left.addWidget(bb)
        root.addLayout(left)

        self._preview = QLabel("preview")
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setMinimumSize(380, 260)
        self._preview.setStyleSheet("background:#0c0f15; border:1px solid #222a36;")
        root.addWidget(self._preview, 1)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(180)              # debounce while the user types
        self._timer.timeout.connect(self._refresh)
        for sb in (self._w, self._h):
            sb.valueChanged.connect(lambda _=0: self._timer.start())
        self._theme.currentIndexChanged.connect(lambda _=0: self._timer.start())
        self._dpi.valueChanged.connect(lambda _=0: self._update_readout())   # text only
        self._on_override()
        self._refresh()

    def _on_override(self, *_):
        on = self._override.isChecked() if self._override is not None else True
        for sb in (self._w, self._h, self._dpi, self._theme):
            sb.setEnabled(on)
        self._timer.start()

    def _current(self) -> dict:
        theme = self._theme.currentData()
        if self._theme_unknown is not None and theme == export_theme(self._theme_unknown):
            theme = self._theme_unknown         # untouched: a later version's, kept
        return {"width": self._w.value(), "height": self._h.value(),
                "dpi": self._dpi.value(), "theme": theme}

    def _shown(self) -> dict:
        """The settings the preview and the readout show: the fields, or with the
        override unticked the project default the chart then exports at."""
        on = self._override.isChecked() if self._override is not None else True
        if on or self._fallback is None:
            return self._current()
        return {**self._current(), **self._fallback}

    def _update_readout(self):
        s = self._shown()
        dpi = s["dpi"] or 96
        w_cm = s["width"] / dpi * 2.54
        if s["height"]:
            self._phys.setText(f"{s['width']}×{s['height']} px · {s['dpi']} dpi · "
                               f"≈ {w_cm:.1f}×{s['height'] / dpi * 2.54:.1f} cm")
        else:
            self._phys.setText(f"{s['width']} px wide · auto height · {s['dpi']} dpi · "
                               f"≈ {w_cm:.1f} cm wide")

    def _refresh(self):
        self._update_readout()
        pm = None
        try:
            pm = self._render(self._shown()) if self._render else None
        except Exception:                          # noqa: BLE001
            pm = None
        if isinstance(pm, QPixmap) and not pm.isNull():
            self._preview.setPixmap(pm.scaled(self._preview.size(), Qt.KeepAspectRatio,
                                              Qt.SmoothTransformation))
        else:
            self._preview.setText("no preview")

    def result_spec(self):
        """The chosen spec dict, or None when a per-panel override is toggled OFF
        (meaning: fall back to the project default)."""
        if self._override is not None and not self._override.isChecked():
            return None
        return {**self._kept, **self._current()}


_ARBITRARY = {"", "a.u.", "a_u", "au", "arb", "arbitrary_unit", "dimensionless"}


def _unit_label(unit: str):
    """Axis label for a unit — ``[mbar]`` — or None for an unlabelled/arbitrary unit
    (so a unitless channel doesn't render a meaningless ``[a_u]`` on its axis)."""
    u = (unit or "").strip()
    return f"[{u}]" if u.casefold() not in _ARBITRARY else None


class _LogAxis(pg.AxisItem):
    """The value (Y) axis of a plot that can go logarithmic: charts, spectra and the
    spectrum over a waterfall. In LOG mode it labels at least two ticks at every
    zoom level (logticks.log_ticks): pyqtgraph's own log axis labels only decades
    and the 1..9 multiples, so a view zoomed in between two multiples (2.1e-7 to
    2.9e-7 mbar) showed no value at all (2026-12-16 report). An axis of fixed
    width (the spectrum over a waterfall, aligned with the waterfall's time axis)
    gets the finest labels that still fit it: pyqtgraph silently drops a label
    wider than its axis; when not even two labels fit (a deep zoom, a large font)
    it tells ``on_width_needed`` the width they need. Display only: the view range,
    the autorange and the data are untouched (DESIGN §22). LINEAR mode is
    pyqtgraph's own, unchanged."""

    #: Called on every log tick pass of an axis of fixed width with the width (px)
    #: its labels need, so the owner can widen the axis (and its neighbours).
    on_width_needed: Callable[[float], None] | None = None

    def logTickValues(self, minVal, maxVal, size, stdTicks):  # noqa: N802 — pyqtgraph override
        # pyqtgraph's own instance attributes (the Qt stubs see the methods they shadow)
        style: dict = self.__dict__["style"]
        metrics = QFontMetricsF(style.get("tickFont") or QFont())
        # a label's height as pyqtgraph measures it for crowding (0.8 × the line)
        text_px = 0.8 * metrics.height()
        if self.fixedWidth is None or self.orientation not in ("left", "right"):
            return log_ticks(minVal, maxVal, size, text_px)
        # the room pyqtgraph's own auto width would give the labels (+2: its
        # text rectangles are a little wider than the advance)
        room = (self.fixedWidth - max(0, style["tickLength"])
                - style["tickTextOffset"][0] - 2)
        label = self.label                 # the axis title, drawn in the same width
        if label is not None and label.isVisible():
            room -= 0.8 * label.boundingRect().height()
        shift = _si_shift(self.autoSIPrefixScale * self.__dict__["scale"])

        def widest(values: list[float], steps: Steps) -> float:
            texts = log_tick_texts(values, steps, shift)
            return max((metrics.horizontalAdvance(t) for t in texts), default=0.0)

        levels = log_ticks(minVal, maxVal, size, text_px,
                           lambda values, steps: widest(values, steps) <= room)
        if levels and self.on_width_needed is not None:
            steps, values = levels[0]
            self.on_width_needed(self.fixedWidth - room + widest(values, steps or ()))
        return levels

    def logTickStrings(self, values, scale, spacing):  # noqa: N802 — pyqtgraph override
        if spacing is None:              # a minor level: ticks and grid lines, no text
            return []                    # (pyqtgraph skips a level with no strings)
        if not isinstance(spacing, tuple):           # not a level of logTickValues
            return super().logTickStrings(values, scale, spacing)
        return log_tick_texts(values, spacing, _si_shift(scale))   # per-tick steps


def _si_shift(scale) -> float:
    """log10 of an axis's SI-prefix scale (1e9 → 9): what it adds to a log tick."""
    return math.log10(scale) if scale and scale > 0 else 0.0


class _TimeViewBox(pg.ViewBox):
    """A time chart's view box: over the PLOT the mouse wheel zooms time (X) only and
    a left/middle drag pans time only, so Y keeps autoranging and every curve stays
    in view. pyqtgraph's plot-area wheel zooms X AND Y about the cursor and its pan
    drag moves X AND Y; either turns Y autorange off, and on a trending signal (a
    pump-down) a curve then left the frozen Y range — whole lines gone with their
    data on screen in X (the v1.4.0 report, DESIGN §22.3). The wheel or a drag over
    the Y axis still zooms / pans Y (the axis passes axis=1), over the time axis X;
    the right-drag zoom and the rubber-band mouse mode stay pyqtgraph's; the
    right-click menu sets Y explicitly and 'A' puts both axes back on auto."""

    def wheelEvent(self, ev, axis=None):  # noqa: N802 — pyqtgraph/Qt override
        super().wheelEvent(ev, axis=0 if axis is None else axis)

    def mouseDragEvent(self, ev, axis=None):  # noqa: N802 — pyqtgraph/Qt override
        if (axis is None and self.state["mouseMode"] == self.PanMode
                and ev.button() in (Qt.MouseButton.LeftButton,
                                    Qt.MouseButton.MiddleButton)):
            axis = 0                          # the pan moves time; Y keeps autoranging
        super().mouseDragEvent(ev, axis=axis)


class ChartPanel(Panel, _LegendPanel):
    kind = "chart"
    accepts = frozenset({"float", "bool"})

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget(
            viewBox=_TimeViewBox(),            # the wheel and a drag move time only
            axisItems={"bottom": pg.DateAxisItem(orientation="bottom"),  # absolute time
                       "left": _LogAxis(orientation="left")})  # labelled at any zoom
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        # left too: auto-SI re-labels per autorange tick and can feed the axis-resize →
        # relayout → view-width → re-downsample loop; moot on a log axis anyway.
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.setLogMode(x=False, y=True)
        self._legend = add_legend(self.plot)  # its place: the arrangement (§8.5.3)
        item = self.plot.getPlotItem()
        # Full-res data is kept; pyqtgraph only downsamples for DISPLAY (zoom in →
        # full detail returns). 'peak' (min/max per pixel column) — NOT 'mean' — because
        # mean re-bins by sample index, so each appended sample slides the bins and the
        # averaged line JUMPS frame-to-frame on high-frequency signals (#10). peak is
        # stable and honestly shows the signal's range in each column; for a clean signal
        # min≈max so it renders as the same line.
        item.setDownsampling(auto=True, mode="peak")
        item.setClipToView(True)
        lay.addWidget(self.plot)
        self._pi = item
        self._curves: dict = {}               # key -> curve, in the legend's order
        self._source_pref: list = []          # the channels' order (core.panelorder)
        # a Y zoom this bench kept (view_state), waiting until the Y axis is in the log
        # mode it was made in (a channel's unit decides that when it arrives)
        self._view_pending: "dict | None" = None
        self._buf: dict = {}
        self._conv_of: dict = {}              # key -> conv callable|None (source unit → display)
        self._unit_of: dict = {}              # key -> raw source unit (for dim bookkeeping)
        # ONE physical dimension per chart (Option B — docs/AXIS-DECISION-2026-07). The chart
        # adopts the dimension of its first REAL-unit source; same-dimension sources share the
        # axis (converted, e.g. mbar+Torr); a dimensionally-incompatible source is REFUSED at
        # routing time. This replaces the fragile per-dimension multi-viewbox model that
        # regressed 3× (leftover axes, reload mis-wiring, auto-range death).
        self._dim = None                      # the chart's dimension dimkey (None = none yet)
        self._display_unit = ""               # canonical display unit for the Y axis
        self.on_dim_changed = None            # callback(display_unit): the Dashboard mirrors it
        #                                       onto the SinkPort so the route menu gates by it
        self._t0 = None
        self._ylabel = ""
        self._logy = True
        self._logy_explicit = False           # True once the user toggles it → stops the
        #                                       per-dimension default from overriding
        self.clock = None
        self.markers = None
        self._marker_lines: dict = {}
        # Uncertainty bands (DESIGN §19.0): a shaded value ∓ k·σ per curve, σ from an
        # injected provider (the app wires reconstruct() with a cached model timeline).
        self._sigma_provider = None           # (key, times, values) -> σ array | None
        # Gap breaks (DESIGN §7.4): a coverage(key) -> [(t0,t1), …] provider lets the
        # chart insert a NaN at a recorded-data gap so the curve/band BREAK instead of
        # drawing a straight line across a span with no data. Display-only — the store,
        # the buffer, and the processor bus are never touched (a NaN on the bus would
        # poison a windowed processor); the NaN lives only in the array handed to setData.
        self._gap_provider = None             # key -> [(t0,t1), …] merged coverage
        # Parked/historic curves are drawn ONCE from a pixel-budgeted store query (a
        # min/max envelope — the same reduction the Timeline preview uses), NOT from the
        # full-res re-stream fanned into the CurveBuffer. That removes the second, fixed-cap
        # decimation (the old→new fidelity gradient + zoom starvation) from the parked path;
        # the buffer/peak path stays for the LIVE tail. A `_query_owned` key is owned by
        # the query draw, so feed() ignores the re-stream for it (the re-stream still feeds
        # PROCESSORS — only the chart's own curve changes source). Ownership is assigned
        # ONLY by ChartFeed.reconcile (DESIGN §22 I-6/I-8) via set_query_owned — the chart
        # never decides it. DESIGN §7.4 / §11 / §22.
        self._query_owned: set = set()        # keys drawn from a window query (not feed)
        # ChartFeed's word on each curve's last read (DESIGN §22 I-14): "loading"
        # (a read failed, a retry is due) or "failed" (the retries ran out). The
        # drawing is kept either way; a one-line label says so (set_load_state).
        self._load_state: dict = {}           # key -> "loading" | "failed"
        self._load_lbl = None                 # the label, made on first use
        self._load_full = ""                  # its whole text (shown elided to the plot)
        self._load_short = ""                 # ...with counts for names, when it does not fit
        # DESIGN §22 I-16: the completeness badge in a strip under the time axis, at
        # the right (never over the data), set by ChartCompleteness only: "✓
        # Complete", "Loading NN %", or "⚠ Incomplete — retry" (clicking it calls
        # on_completeness_retry). Display only.
        self._done_btn = None                 # the badge, made on first use
        self._done_state = None               # (state, percent) shown, or None
        self._badge_room = 0                  # px the plot's bottom margin grew by for it
        self.on_completeness_retry = None     # callback() — set by ChartCompleteness
        self.on_view_moved = None             # callback() on any X range change — set
        #                                       by ChartCompleteness (the view it checks)
        vb = getattr(self._pi, "vb", None)
        if vb is not None:
            vb.sigXRangeChanged.connect(self._x_view_moved)
        self._bands: dict = {}                # key -> (lo, hi, fill)
        self._bands_on = False
        self._k = 1.0
        # Cross-panel X (time) link: broadcast a manual pan/zoom so sibling time-charts stay
        # aligned — recovers correlation-across-charts after the one-axis-per-chart change
        # (Option B). The Dashboard wires on_x_range and guards re-entrancy. ONLY a user
        # gesture that moved X is broadcast (sigRangeChangedManually: wheel, drag,
        # rubber-band), never autorange or a programmatic setXRange: those used to
        # setXRange every sibling, which switched the sibling's own X autorange off — the
        # first chart to autorange became the master and the others stopped scrolling with
        # their data. A Y-only gesture (wheel/drag over the Y axis) is not broadcast either:
        # a chart still autoranging X after the gesture never broadcasts (every gesture that
        # moves X turns X autorange off), and an X-frozen chart skips the broadcast when X
        # equals the last range it sent or adopted (set_x_range) (a drag's mask is always
        # [True, True]).
        self.on_x_range = None                # callback(t0, t1) — set by the Dashboard
        self._last_x_broadcast = None         # last X range sent or adopted from a sibling
        self._pi.vb.sigRangeChangedManually.connect(self._emit_manual_x_range)
        # a Y zoom is kept on this bench (view_state): a user's zoom, pan, 'A' or a Y
        # range set in the right-click menu tells the Dashboard when it changed it
        if vb is not None:
            vb.sigRangeChangedManually.connect(self._on_user_view)
            self._watch_y_menu(vb)
        # The 'A' (auto-range) button re-links: the Dashboard puts the linked siblings'
        # X back on autorange too, so 'A' undoes a linked pan the way the pan spread.
        self.on_x_autorange = None            # callback() — set by the Dashboard
        # PARKED, ChartFeed's word on what 'A' frames (DESIGN §22 I-15): () -> the
        # window (t0, t1), or None for the plain autorange (LIVE, PLAYING, no feed).
        self.frame_target: Callable[[], tuple | None] | None = None   # set by ChartFeed
        self._held_x = None                   # the X range frame_window last held
        self._pi.autoBtn.clicked.connect(self._emit_x_autorange)
        auto_btn = getattr(self._pi, "autoBtn", None)
        if auto_btn is not None:
            auto_btn.clicked.connect(self._on_user_y)
        # Marker items are WINDOWED to the visible range and re-synced ONLY when the
        # tag SET changes (markers.changed, coalesced), on a mode flip (ChartFeed.
        # reconcile), after a USER pan/zoom settles, or when a PARKED/PLAYING view
        # moves out of the span last windowed (_MarkerRewindow) — NEVER on live
        # autorange. Materialized markers ride the transform cheaply (~6 ms/tick with
        # 150 lines + 60 labels, bench); it was re-syncing per live tick — the old
        # sigXRangeChanged hook, ~6×/s at ~30 ms each — that churned items and made
        # them FLASH as data streamed in. A user gesture uses sigRangeChangedManually
        # (mouse only, never programmatic/autorange) → a 150 ms single-shot that
        # fires on settle, so a drag re-syncs once at the end, not per frame (each
        # step restarts the timer the re-window hook may have started).
        self._marker_win_timer = QTimer(self)
        self._marker_win_timer.setSingleShot(True)
        self._marker_win_timer.setInterval(150)
        self._marker_win_timer.timeout.connect(self._sync_markers)
        self._pi.vb.sigRangeChangedManually.connect(
            lambda *_a: self._marker_win_timer.start())
        self._rewindow = _MarkerRewindow(self, self._pi.vb, axis=0,
                                         timer=self._marker_win_timer)
        # Tags closer on screen than a label is thick fold into one "label +N"
        # (_TagLabels: re-laid out per re-sync and on a zoom/resize, not on a pan).
        self._tag_labels = _TagLabels(self, self.plot.getViewBox(), axis=0,
                                      lines_fn=self._tag_line_items)
        # Live curve redraws: appends always happen at drain rate (cheap), but each
        # redraw setData's the FULL buffer per touched curve (log remap + isfinite +
        # peak downsample over up to 120k points). feed() draws at once (per value)
        # unless the chart is over _LIVE_FLUSH_MAX or the dashboard's LiveDrawGovernor
        # reports the GUI thread overloaded; then the redraw coalesces to this ~10 Hz
        # trailing single-shot. governor=None (a bare chart) → only the point cap.
        self._dirty_curves: set = set()
        self.governor = None                  # LiveDrawGovernor — set by the Dashboard
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(100)
        self._flush_timer.timeout.connect(self._flush_dirty_curves)
        # Zoom re-resolves detail (DESIGN §7.4, "Fix B"): a manual pan/zoom on a PARKED
        # chart re-queries the visible sub-window at pixel resolution, so zooming in returns
        # real store detail instead of magnifying the full-window envelope. Uses
        # sigRangeChangedManually — fires ONLY on user interaction, never on programmatic
        # setData / autorange / the sibling X-link — so it can't loop with them. THROTTLED,
        # leading + trailing (≤ one re-query per 150 ms, the last view always asked): the
        # old restart-debounce re-queried only once a drag STOPPED, so a long drag showed
        # nothing new until release (DESIGN §22 I-13, the v1.4.0 hub-load report).
        self.on_zoom = None                   # callback(t0, t1) — set by the Dashboard
        self._last_zoom_x = None              # last X range re-queried (skip Y-only zooms)
        self._zoom_more = False               # the view moved since the last re-query
        self.zoom_trailing = False            # True while a throttle tick re-queries
        #                                       (not a gesture's first step: ChartFeed
        #                                       gives a failed base no extra attempt)
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setSingleShot(True)
        self._zoom_timer.setInterval(150)
        self._zoom_timer.timeout.connect(self._zoom_tick)
        self._pi.vb.sigRangeChangedManually.connect(lambda *_: self._zoom_gesture())
        # ChartFeed's reads not yet served, per curve (DESIGN §22 I-14): a hatched band
        # BEHIND the curves over each pending span the curve has nothing drawn in —
        # "loading", or "failed" once the retries ran out — and the line never bridges
        # a span a read FAILED to serve; a read still in flight never breaks it (I-12,
        # set_pending). Display only.
        self._pending: dict = {}              # key -> (loading, failed, in flight)
        self._band: list = []                 # the band drawn: [(a, b, state)]
        self._pending_items: list = []        # the band's region items, reused
        self._init_procedure_menu()

    # -- the chart's right-click menu: Add tag/recording at …, Procedures ▸ (§18.4) --
    def _init_procedure_menu(self) -> None:
        """Entries added to the ViewBox's right-click menu, all acting at the
        right-click's TIME (the x under the cursor, absolute epoch seconds on the
        DateAxis), recorded on ``_menu_t`` as the menu is raised: *Add tag at
        <time>…* and *Add recording at <time>…* head the menu (``_TagMenuEntry``:
        the app's dialogs through ``on_add_tag(t)`` and ``on_add_recording(t,
        visible)``) and a *Procedures ▸* submenu is filled on open from the
        Dashboard-level provider. Each is hidden until the app wires it (off-screen
        copies never are)."""
        self._proc_menu_provider = None
        self._menu_t = None                   # data time of the last right-click
        self._proc_menu = None
        self.on_add_tag = None                # callback(t): the app's tag dialog at t
        self.on_add_recording = None          # callback(t, visible): its recording dialog
        self._tag_menu = None
        vb = getattr(self._pi, "vb", None)
        menu = getattr(vb, "menu", None)
        if vb is None or menu is None:
            return
        self._tag_menu = _TagMenuEntry(self, vb, axis=0)   # records _menu_t when raised
        _hint_held_tag_drags(vb)              # a drag on a locked tag says why
        self._proc_menu = QMenu("Procedures", menu)
        self._proc_menu.setToolTipsVisible(True)
        self._proc_menu.aboutToShow.connect(self._fill_procedure_menu)
        menu.addMenu(self._proc_menu)
        self._proc_menu.menuAction().setVisible(False)

    def set_procedure_menu_provider(self, fn) -> None:
        """``fn(t) -> [(label, enabled, tooltip, callback(t))]`` (None removes the
        submenu)."""
        self._proc_menu_provider = fn
        if self._proc_menu is not None:
            self._proc_menu.menuAction().setVisible(fn is not None)

    def procedure_menu_entries(self, t=None) -> list:
        """The submenu's entries for a click at ``t`` (default: the last one)."""
        fn = self._proc_menu_provider
        if fn is None:
            return []
        t = self._menu_t if t is None else t
        if t is None:
            t = time.time()
        return list(fn(float(t)) or [])

    def _fill_procedure_menu(self) -> None:
        menu = self._proc_menu
        if menu is None:
            return
        menu.clear()
        t = self._menu_t if self._menu_t is not None else time.time()
        entries = self.procedure_menu_entries(t)
        if not entries:
            menu.addAction("(no procedure with a manual trigger)").setEnabled(False)
            return
        for label, enabled, tip, cb in entries:
            act = menu.addAction(label)
            act.setEnabled(bool(enabled))
            if tip:
                act.setToolTip(tip)
            if cb is not None:
                act.triggered.connect(lambda _=False, cb=cb, t=t: cb(t))

    def _zoom_gesture(self):
        """A manual pan/zoom step (sigRangeChangedManually). Leading edge: the first
        step of a gesture re-queries at once; while the 150 ms throttle runs, later
        steps only mark the view moved, and _zoom_tick re-queries the view then."""
        if self._zoom_timer.isActive():
            self._zoom_more = True
            return
        self._zoom_more = False
        self._fire_zoom()
        self._zoom_timer.start()

    def _zoom_tick(self):
        """The throttle ran out: re-query the view if it moved meanwhile (and throttle
        again), else the gesture is over."""
        if not self._zoom_more:
            return
        self._zoom_more = False
        self.zoom_trailing = True
        try:
            self._fire_zoom()
        finally:
            self.zoom_trailing = False
        self._zoom_timer.start()

    def _fire_zoom(self):
        if self.on_zoom is None:
            return
        (t0, t1), _ = self._pi.vb.viewRange()
        if (self._last_zoom_x is not None                 # a Y-only zoom leaves X unchanged →
                and abs(t0 - self._last_zoom_x[0]) < 1e-9  # no re-query (would be wasted store
                and abs(t1 - self._last_zoom_x[1]) < 1e-9):  # reads + redraws for zero change)
            return
        self._last_zoom_x = (float(t0), float(t1))
        self.on_zoom(float(t0), float(t1))

    def config_fields(self):
        return super().config_fields() + [
            ("ylabel", "Y-axis label", "text", self._ylabel, {}),
            ("logy", "Logarithmic Y", "bool", self._logy, {}),
            ("show_sigma", "Show uncertainty band", "bool", self._bands_on, {}),
            ("sigma_2", "Uncertainty at 2σ (95%)", "bool", self._k >= 2.0, {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if "ylabel" in values:
            self._ylabel = values["ylabel"]
            self._apply_primary_label()       # manual label overrides the auto [unit]
        if "logy" in values:
            self._logy = bool(values["logy"])
            self._logy_explicit = True                           # user chose → keep it
            self.plot.setLogMode(x=False, y=self._logy)          # the single Y axis + curves
            self._apply_view_pending()        # a kept Y zoom made in this log mode
        if "show_sigma" in values:
            self._bands_on = bool(values["show_sigma"])
        if "sigma_2" in values:
            self._k = 2.0 if values["sigma_2"] else 1.0
        if any(f in values for f in ("logy", "show_sigma", "sigma_2")):
            self._refresh_bands()             # rebuild bands for the new log mode / k / toggle

    def set_display_name(self, name):
        super().set_display_name(name)
        self.plot.setTitle(name or None)

    def state(self):
        d = {"ylabel": self._ylabel,
             "show_sigma": self._bands_on, "sigma_k": self._k}
        if self._logy_explicit:              # only persist a log choice the user MADE, so a
            d["logy"] = self._logy           # restored auto chart keeps the per-dimension default
        return d

    def set_state(self, st):
        cfg = {"ylabel": st.get("ylabel", ""),
               "show_sigma": st.get("show_sigma", False),
               "sigma_2": float(st.get("sigma_k", 1.0)) >= 2.0}
        if "logy" in st:                     # a saved explicit choice (older layouts too)
            cfg["logy"] = bool(st["logy"])
        self.apply_config(cfg)
        self.set_display_name(self.title)    # apply the restored name as plot title

    # -- this bench's view: the Y zoom (DESIGN §8.5.2, Q-A4; PR 15) ---------------
    def view_state(self):
        """``{"y": [lo, hi], "logy": bool}`` while the user holds the Y axis at a range
        of their own (Y autorange off; in log10 units on a log axis), else None. A Y
        zoom kept on this bench that is still waiting for its log mode counts."""
        if self._view_pending is not None:
            return dict(self._view_pending)
        vb = self.plot.getViewBox()
        if vb.autoRangeEnabled()[1]:
            return None
        lo, hi = vb.viewRange()[1]
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
            return None
        return {"y": [float(lo), float(hi)], "logy": bool(self._logy)}

    def set_view_state(self, state) -> None:
        """Bring back a Y zoom this bench kept: at once when the Y axis is in the log
        mode it was made in, else as soon as a channel's unit puts it there."""
        y = state.get("y") if isinstance(state, dict) else None
        if (not isinstance(y, list) or len(y) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                           and math.isfinite(v) for v in y) or y[1] <= y[0]):
            return
        self._view_pending = {"y": [float(y[0]), float(y[1])],
                              "logy": bool(state.get("logy", self._logy))}
        self._apply_view_pending()

    def _apply_view_pending(self) -> None:
        want = self._view_pending
        if want is None or bool(want["logy"]) != bool(self._logy):
            return
        self._view_pending = None
        self.plot.getViewBox().setYRange(want["y"][0], want["y"][1], padding=0)
        self._view_told = self.view_state()

    def _on_user_view(self, *_a) -> None:
        """A user's zoom or pan on this chart (sigRangeChangedManually). A kept Y
        zoom still waiting for its log mode gives way to one that set Y (Y autorange
        is off after it); a pan or wheel along time leaves it waiting."""
        if not self.plot.getViewBox().autoRangeEnabled()[1]:
            self._view_pending = None
        self._view_may_have_changed()

    def _on_user_y(self, *_a) -> None:
        """The user set Y themselves: 'A', or the right-click menu's Y axis entries
        (a range typed in, Manual, Auto) or View All, which pyqtgraph does not
        report as a manual range change. A kept Y zoom still waiting gives way."""
        self._view_pending = None
        self._view_may_have_changed()

    def _watch_y_menu(self, vb) -> None:
        """Connect the view box menu's Y axis entries and View All to _on_user_y
        (after pyqtgraph's own handlers, connected when the menu was made)."""
        menu = getattr(vb, "menu", None)
        ctrl = getattr(menu, "ctrl", None)
        if menu is None or not ctrl or len(ctrl) < 2:
            return
        y = ctrl[1]
        for sig in (y.manualRadio.clicked, y.autoRadio.clicked,
                    y.minText.editingFinished, y.maxText.editingFinished,
                    menu.viewAll.triggered):
            sig.connect(self._on_user_y)

    # -- the order of the curves and the legend (core.panelorder; PR 15) ------------
    def source_order(self) -> list:
        """The keys of the curves, in the legend's order (bottom curve first)."""
        return list(self._curves)

    def set_source_order(self, keys) -> None:
        """The channels' order: the curves shown take it at once, and a channel that
        arrives later goes to its place in it."""
        self._source_pref = list(keys)
        if panelorder.arranged(self._curves, self._source_pref) != list(self._curves):
            self._place_curves()

    def _place_curves(self) -> None:
        """Order the curves as ``_source_pref`` says: the legend lists them in that
        order, and each is drawn under the next (as routing order did)."""
        order = panelorder.arranged(self._curves, self._source_pref)
        self._curves = {k: self._curves[k] for k in order}
        if self._legend is not None:
            self._legend.clear()
            for k in order:
                curve = self._curves[k]
                self._legend.addItem(curve, curve.name() or k)
        curves = [self._curves[k] for k in order]
        for i in range(len(curves) - 2, -1, -1):
            curves[i].stackBefore(curves[i + 1])

    # -- shared session time base + markers ----------------------------------
    def attach_session(self, clock, markers):
        self.clock = clock
        self.markers = markers
        markers.changed.connect(self._sync_markers)
        tag_lock().changed.connect(self._on_tag_lock)  # (un)locked: re-sync the drag
        self._hl_mid = ""                              # the hovered tag ("" = none)
        self._hl_base: dict = {}                       # mid -> (pen, z) under highlight
        if hasattr(markers, "highlight_changed"):      # the Events list's hover
            markers.highlight_changed.connect(self._set_marker_highlight)
        self._sync_markers()

    def _x(self, t):
        # ABSOLUTE epoch seconds — plotted on a DateAxis (so a parked window shows
        # real timestamps, identical to the Timeline preview, and there's no
        # origin-rebasing to drift between platforms / live↔replay).
        return t

    _LABEL_BUDGET = 60   # markers that carry a TEXT label — budgeted to the most
    #                      recent in view. Labels ride the view transform cheaply
    #                      once materialized (the old cost was re-CREATING them on a
    #                      per-tick re-sync, not drawing them); shown live AND parked.

    def _sync_markers(self):
        if self.markers is None:
            return
        # window + cap the materialized items (shared _budget_markers policy — see
        # its docstring). This runs on tag changes / mode flips / a settled user
        # gesture / a parked view leaving the windowed span, NOT per live tick, so
        # labels are affordable while streaming.
        current = _budget_markers(self.markers.visible(), self.plot, axis=0, cap=150)
        labeled = set(sorted(current, key=lambda mid: current[mid].t)
                      [-self._LABEL_BUDGET:])
        for mid in list(self._marker_lines):
            if mid not in current:
                self.plot.removeItem(self._marker_lines.pop(mid)[0])
                self._hl_base.pop(mid, None)      # a hovered item's base goes with it
        for mid, m in current.items():
            want = "region" if (m.kind == RECORDING and m.t_end is not None) else "line"
            entry = self._marker_lines.get(mid)
            wl = mid in labeled
            if entry is not None and (
                    entry[1] != want                      # type changed (live→region)
                    or (want == "line"                    # label budget moved (an
                        and (getattr(entry[0], "label", None)     # unlabeled line has
                             is not None) != wl)):        # NO .label attribute)
                self.plot.removeItem(entry[0])
                self._marker_lines.pop(mid, None)
                self._hl_base.pop(mid, None)
                entry = None
            if want == "region":
                self._sync_region(mid, m, entry)
            else:
                self._sync_line(mid, m, entry, wl)
        hl = getattr(self, "_hl_mid", "")
        if hl in current:                         # the hovered tag was (re)materialized
            self._style_marker(hl, True)
        self._rewindow.mark()                     # the span these were windowed to
        self._tag_labels.layout()                 # fold labels that would overlap

    def _tag_line_items(self) -> list:
        """The materialized tag LINES (not recording regions), for _TagLabels."""
        return [item for item, kind in self._marker_lines.values() if kind == "line"]

    # -- hover highlight: the Events list card under the pointer ---------------
    _HL_WIDTH = 3.0

    def _set_marker_highlight(self, mid: str) -> None:
        """Thicken the hovered tag's line (opaque, solid, on top of the curves, its
        label above it) and restore the previous one. Only a materialized item can
        be styled; an off-window tag stays as is."""
        prev = getattr(self, "_hl_mid", "")
        if prev and prev != mid:
            self._style_marker(prev, False)
        self._hl_mid = mid or ""
        if self._hl_mid:
            self._style_marker(self._hl_mid, True)

    def _style_marker(self, mid: str, on: bool) -> None:
        """``_hl_base`` keeps the hovered line's own (pen, z) to restore. Only a
        materialized line has an entry: _sync_markers drops it with its item, else
        a tag hidden while hovered kept a stale one, and its line, shown again and
        recoloured, came back highlighted with nothing hovered."""
        entry = self._marker_lines.get(mid)
        if entry is None:
            return
        item, kind = entry
        if kind == "line":
            base = self._hl_base.setdefault(mid, (item.pen, item.zValue()))
            if on:
                color = QColor(base[0].color())
                color.setAlpha(255)                  # the faint base pen, opaque
                item.setPen(pg.mkPen(color, width=self._HL_WIDTH,
                                     style=Qt.PenStyle.SolidLine))
                item.setZValue(_TAG_HL_LINE_Z)
            else:
                item.setPen(base[0])
                item.setZValue(base[1])
                self._hl_base.pop(mid, None)
            label = getattr(item, "label", None)     # its own item (_TagLabel)
            if label is not None:
                label.setZValue(_TAG_HL_LABEL_Z if on else _TAG_LABEL_Z)
        else:
            item.setBrush(pg.mkBrush(255, 107, 107, 90 if on else 38))

    def _sync_line(self, mid, m, entry, want_label=True):
        x = self._x(m.t)
        if entry is None:
            # the label runs top-down along the line (_TagLabel); _TagLabels folds
            # the ones that would overlap into "label +N" after the re-sync
            line = _tag_line(x, 90, False, m.color,
                             m.label if want_label else None)
            line.setZValue(_TAG_LINE_Z)      # behind the curves, its label on top
            line.sigPositionChangeFinished.connect(
                lambda _=None, mid=mid: self._on_marker_drag(mid))
            # ignoreBounds: a tag is an annotation, not data — keep it out of "A"
            # auto-range so a tag off to the side can't drag the time axis open.
            self.plot.addItem(line, ignoreBounds=True)
            self._marker_lines[mid] = (line, "line")
            _apply_tag_lock(line, m)         # draggable: movable and unlocked
        else:
            line = entry[0]
            _apply_tag_lock(line, m)         # the lock (or the tag's pin) changed
            if abs(line.value() - x) > 1e-9:
                line.blockSignals(True)
                line.setValue(x)
                line.blockSignals(False)
            label = getattr(line, "label", None)   # an unlabeled line has none
            if label is not None:                  # a no-op edit is skipped: setFormat
                label.set_base(m.label)            # relayouts even unchanged text, per
            #                                        item per re-sync (watchdog: 2.5 s
            #                                        across ~150 items × charts)
            if mid in self._hl_base:               # hovered: restyle the base, keep the
                base_pen, base_z = self._hl_base[mid]     # highlight on top
                pen = _tag_pen(m.color)
                if base_pen.color() != pen.color():
                    self._hl_base[mid] = (pen, base_z)
                    if label is not None:
                        label.setColor(m.color)
                    self._style_marker(mid, True)
            else:
                _recolor_line(line, m.color)

    def _sync_region(self, mid, m, entry):
        x0, x1 = self._x(m.t), self._x(m.t_end)
        if entry is None:
            reg = _TagRegion(                       # its edges: a tag line's pen
                values=[x0, x1], movable=False,
                brush=pg.mkBrush(255, 107, 107, 38), pen=_tag_pen(m.color))
            reg.setZValue(-10)
            reg.sigRegionChangeFinished.connect(
                lambda _=None, mid=mid: self._on_region_drag(mid))
            # ignoreBounds: a recording span is an annotation too — exclude it from
            # "A" auto-range (else the whole span is forced on screen).
            self.plot.addItem(reg, ignoreBounds=True)
            self._marker_lines[mid] = (reg, "region")
            _apply_tag_lock(reg, m)
        else:
            reg = entry[0]
            _apply_tag_lock(reg, m)
            cur = reg.getRegion()
            if abs(cur[0] - x0) > 1e-9 or abs(cur[1] - x1) > 1e-9:
                reg.blockSignals(True)
                reg.setRegion([x0, x1])
                reg.blockSignals(False)
            _recolor_region(reg, m.color)

    def set_regions_visible(self, visible: bool) -> None:
        """Hide/show recording-region overlays (used to keep them out of exports)."""
        for item, kind in self._marker_lines.values():
            if kind == "region":
                item.setVisible(visible)

    def _on_marker_drag(self, mid):
        entry = self._marker_lines.get(mid)
        if entry is None or self.markers is None:
            return
        if _drag_refused(self, mid):
            return
        self.markers.move(mid, entry[0].value())      # x is the absolute timestamp

    def _on_region_drag(self, mid):
        entry = self._marker_lines.get(mid)
        if entry is None or self.markers is None:
            return
        if _drag_refused(self, mid):
            return
        x0, x1 = entry[0].getRegion()                  # absolute timestamps
        self.markers.update(mid, t=min(x0, x1), t_end=max(x0, x1))

    # -- unit-aware axes (DESIGN §19.0): one Y axis per physical dimension ----
    @staticmethod
    def _dimkey(unit):
        """A hashable key for a unit's physical DIMENSION. Parseable units group by
        dimensionality (mbar & Torr → one axis); unparseable ones group by their raw
        label, so identical labels still share but unknown labels don't collide."""
        dim = units.dimensionality(unit)
        if dim is not None:
            return ("dim", str(dim))
        return ("raw", (unit or "").strip().casefold())

    @staticmethod
    def _conv(src, dst):
        """A callable converting magnitudes ``src`` → ``dst`` for display, or None for
        identity. A scalar factor when offset-free (the common case), else pint's full
        convert (handles affine °C↔K)."""
        if not dst or (src or "").strip() == (dst or "").strip():
            return None
        f = units.convert_factor(src, dst)
        if f is not None:
            return lambda y: y * f
        if units.convert(1.0, src, dst) is None:      # not actually convertible
            return None
        return lambda y: units.convert(y, src, dst)

    @staticmethod
    def _default_logy(unit: str) -> bool:
        """Log Y suits PRESSURE (vacuum spans many decades and is strictly positive);
        linear suits everything else (temperature/voltage/… sit in a narrow band and can
        be ≤0, where a log axis shows no ticks — its labels and unit collapse). The user
        can still force either via the config toggle."""
        return units.compatible(unit or "", "Pa")

    def _is_real_dim(self, unit) -> bool:
        """`unit` carries a REAL physical dimension (mbar, °C) vs dimensionless / unknown
        ('', 'a.u.') — which never claims or conflicts with the chart's axis dimension."""
        return self._dimkey(unit) != self._dimkey("")

    def accepts_unit(self, unit) -> bool:
        """Whether a source with `unit` may be routed here: yes if the chart has no dimension
        yet, or the unit is dimensionless, or it shares the chart's dimension. The Dashboard's
        routing gate calls this BEFORE add_source (docs/AXIS-DECISION-2026-07)."""
        return (self._dim is None or not self._is_real_dim(unit)
                or self._dimkey(unit) == self._dim)

    @property
    def display_unit(self) -> str:
        return self._display_unit

    def _adopt_dimension(self, unit) -> None:
        """The chart takes on this (real) dimension for its single Y axis: canonical display
        unit, the per-dimension log/linear default (pressure→log, else linear, until the user
        picks), the axis label, and a notify so the Dashboard mirrors the unit onto the
        SinkPort (the routing menu then greys out incompatible sources)."""
        self._dim = self._dimkey(unit)
        self._display_unit = units.canonical(unit) or unit
        if not self._logy_explicit:
            want = self._default_logy(unit)
            if want != self._logy:
                self._logy = want
                self.plot.setLogMode(x=False, y=self._logy)
        self._apply_view_pending()            # a kept Y zoom made in this log mode
        self._apply_primary_label()
        if self.on_dim_changed is not None:
            self.on_dim_changed(self._display_unit)

    def _reset_dimension(self) -> None:
        """The chart emptied → forget its dimension so it can adopt a new one + free the sink."""
        if self._dim is not None:
            self._dim = None
            self._display_unit = ""
            self._apply_primary_label()
            if self.on_dim_changed is not None:
                self.on_dim_changed("")

    def _apply_primary_label(self):
        if self._ylabel:
            self.plot.setLabel("left", self._ylabel)      # manual label wins
            return
        self.plot.setLabel("left", _unit_label(self._display_unit))

    def _set_curve_data(self, key):
        buf = self._buf[key]
        conv = self._conv_of.get(key)
        y = conv(buf.y) if conv is not None else buf.y
        x, y = self._gap_split(key, np.asarray(buf.x), y)   # break the line at real gaps
        self._curves[key].setData(x, y, connect="finite")
        if self._bands_on:
            self._update_band(key)
        if self._pending or self._band:
            self._update_pending_band()               # what is drawn moved the band

    # -- uncertainty bands (DESIGN §19.0) ------------------------------------
    def set_sigma_provider(self, fn) -> None:
        """Inject σ(key, times, values) → ndarray|None (the app wires reconstruct with a
        cached timeline). Charts stay decoupled from the store."""
        self._sigma_provider = fn
        self._refresh_bands()

    # -- gap breaks (DESIGN §7.4) --------------------------------------------
    def set_gap_provider(self, fn) -> None:
        """Inject coverage(key) → [(t0,t1), …] (the app wires a cached resolver.coverage).
        A NaN is then inserted at each recorded-data gap so the curve/band break instead
        of drawing a line across it — the same break the Timeline preview shows."""
        self._gap_provider = fn

    def _gap_split(self, key, x, *ys):
        """Return (x, *ys) with a NaN inserted at every recorded-coverage gap inside the
        drawn span, so ``connect="finite"`` breaks the line there. Operates on COPIES
        (``np.insert``) — the CurveBuffer and store are never mutated; recomputed each
        draw from live coverage. All arrays get the break at the SAME positions, so a
        curve and its σ band (and the fill's paired subpaths) stay aligned."""
        fn = self._gap_provider
        if x.size < 2:
            return (x, *ys)
        mids = self._pending_breaks(key, x)            # never bridge a pending span
        cov = None
        if fn is not None:
            try:
                cov = fn(key)
            except Exception:                          # coverage unavailable → no break
                cov = None
        if cov and len(cov) >= 2:
            from ..store.intervals import GAP_JOIN_EPS  # the ONE gap-join test (§22 I-10)
            prev_b = cov[0][1]
            for a, b in cov[1:]:
                if a > prev_b + GAP_JOIN_EPS:          # a genuine gap (same test query() uses)
                    mids.append(0.5 * (prev_b + a))
                prev_b = max(prev_b, b)
        if not mids:
            return (x, *ys)
        mids.sort()
        mids = np.asarray(mids, dtype="f8")
        mids = mids[(mids > x[0]) & (mids < x[-1])]    # only gaps within the drawn window
        if mids.size == 0:
            return (x, *ys)
        pos = np.searchsorted(x, mids)                 # insert points, shared across lanes
        nan = np.full(mids.size, np.nan)
        nx = np.insert(x, pos, mids)
        return (nx, *(np.insert(np.asarray(y, dtype="f8"), pos, nan) for y in ys))

    def _ensure_band(self, key):
        if key in self._bands or key not in self._curves:
            return
        lo, hi = pg.PlotDataItem([], []), pg.PlotDataItem([], [])
        lo.setLogMode(False, self._logy)
        hi.setLogMode(False, self._logy)
        c = pg.mkColor(color_for(key))
        c.setAlpha(45)
        fill = pg.FillBetweenItem(lo, hi, brush=pg.mkBrush(c))
        fill.setZValue(-20)                   # behind the curve + grid
        # Bands are CONTEXT and must never drive the view: with a large σ model
        # (σ ≳ y — real gauges near range edges), the band's lower edge dragged
        # the Y autorange decades down and the DATA collapsed to a sliver
        # ("enabling uncertainties hides my data", 2026-07-13 — measured 12% of
        # the chart). ignoreBounds keeps autorange on the data; band edges may
        # extend past the view, which is honest.
        self.plot.addItem(fill, ignoreBounds=True)   # single Y axis → main viewbox
        self._bands[key] = (lo, hi, fill)

    def _update_band(self, key):
        entry = self._bands.get(key)
        buf = self._buf.get(key)
        if entry is None or buf is None:
            return
        lo, hi, _fill = entry
        if buf.y.size == 0:
            lo.setData([], [])
            hi.setData([], [])
            return
        # Inline σ (a processor output that CREATES uncertainty — the gas fit) wins;
        # otherwise the model provider (device channels reconstruct σ from their model).
        # Inline σ may be asymmetric (fit folded at a physical bound, §19.7); model σ
        # is always symmetric.
        if buf.has_sigma:
            s_lo, s_hi = buf.sigma_lo, buf.sigma_hi
        elif self._sigma_provider is not None:
            sig = self._sigma_provider(key, buf.x, buf.y)
            if sig is None:
                lo.setData([], [])
                hi.setData([], [])
                return
            s_lo = s_hi = np.asarray(sig, dtype=float)
        else:
            lo.setData([], [])
            hi.setData([], [])
            return
        lo_y = buf.y - self._k * np.asarray(s_lo, dtype=float)
        hi_y = buf.y + self._k * np.asarray(s_hi, dtype=float)
        if buf.has_sigma:
            # Inline σ is a fit against a physical x≥0 bound (§19.7): its 1σ edge
            # is pre-clamped at 0, but k>1 would scale straight past the floor.
            lo_y = np.maximum(lo_y, 0.0)
        conv = self._conv_of.get(key)
        if conv is not None:
            lo_y, hi_y = conv(lo_y), conv(hi_y)
        if self._logy:
            # A log axis can't show a ≤0 lower edge — but NaN-ing ONLY the lower
            # curve desynchronises FillBetweenItem's subpath pairing (the band
            # vanishes or bridges gaps — §19.7). Clamp to a floor safely under
            # the drawn data instead, and gap BOTH curves where the upper edge
            # itself is unplottable.
            pos = hi_y > 0
            if not pos.any():
                lo.setData([], [])
                hi.setData([], [])
                return
            floor = float(np.min(hi_y[pos])) * 1e-2
            lo_y = np.where(lo_y > 0, lo_y, floor)
            lo_y = np.where(pos, lo_y, np.nan)
            hi_y = np.where(pos, hi_y, np.nan)
        bad = ~(np.isfinite(lo_y) & np.isfinite(hi_y))    # σ gaps: break BOTH curves
        if bad.any():                                     # at the same samples so the
            lo_y = np.where(bad, np.nan, lo_y)            # fill pairs its subpaths
            hi_y = np.where(bad, np.nan, hi_y)
        # break the band at recorded-data gaps too (same insert positions as the curve,
        # from the same buf.x → the fill's two subpaths stay paired across the gap)
        gx, lo_y, hi_y = self._gap_split(key, np.asarray(buf.x), lo_y, hi_y)
        lo.setData(gx, lo_y, connect="finite")
        hi.setData(gx, hi_y, connect="finite")

    def _remove_band(self, key):
        entry = self._bands.pop(key, None)
        if entry is not None:
            try:
                self.plot.removeItem(entry[2])    # the FillBetweenItem (main viewbox)
            except Exception:
                pass

    def _clear_bands(self):
        for key in list(self._bands):
            self._remove_band(key)

    def _refresh_bands(self):
        self._clear_bands()                   # rebuild (picks up log mode + k changes)
        if self._bands_on:
            for key in list(self._curves):
                self._ensure_band(key)
                self._update_band(key)

    def recolor_source(self, key) -> None:
        """The curve (and its σ band) in the channel's new colour, in place: the
        data, the legend entry and its position stay."""
        curve = self._curves.get(key)
        if curve is None:
            return
        color = color_for(key)
        curve.setPen(pg.mkPen(color, width=1))
        band = self._bands.get(key)
        if band is not None:
            c = pg.mkColor(color)
            c.setAlpha(45)
            band[2].setBrush(pg.mkBrush(c))
        _repaint_legend(self._legend)

    def rename_source(self, key, source) -> None:
        curve = self._curves.get(key)
        if curve is not None:
            _rename_curve(self._legend, curve, source)

    def add_source(self, key, source) -> bool:
        """Route a source onto the chart's single Y axis. Returns True if adopted (or
        already shown), False if REFUSED (a different physical dimension than the chart's —
        the caller drops the route). A dimensionless source is always accepted; the first
        real-unit source claims the chart's dimension; and if a source that bound
        dimensionless later gets a real unit (the reload case), it's adopted in place — no
        viewbox surgery, which is what made the old per-dimension model regress."""
        unit = getattr(source, "unit", "") or ""
        if key in self._curves:                       # already shown — maybe a late unit
            if self._is_real_dim(unit) and self._dim is None:
                self._adopt_dimension(unit)           # reload: real unit arrived after ""
            if self._dim is not None and self._dimkey(unit) == self._dim:
                self._unit_of[key] = unit
                self._conv_of[key] = self._conv(unit, self._display_unit)
                self._set_curve_data(key)             # re-draw with the conversion
            return True
        if not self.accepts_unit(unit):
            return False                              # incompatible dimension → REFUSE
        if self._dim is None and self._is_real_dim(unit):
            self._adopt_dimension(unit)               # first real dimension claims the axis
        name = getattr(source, "label", source.name)
        # width=1: Qt's raster engine draws >1-width polylines as per-segment filled
        # polygons (~2.6× a full redraw: 237→91 ms at 8×30k pts measured); width-1
        # cosmetic pens take the fast span path. With AA off this is the difference
        # between a watchdog stall and a ~90 ms worst-case full repaint.
        curve = self.plot.plot([], [], pen=pg.mkPen(color_for(key), width=1), name=name)
        # dynamicRangeLimit's cache gate forces a FULL clip+peak downsample re-run on
        # every y-autorange move (i.e. every live tick) — pointless for log-mapped lab
        # data (the Qt zoom bug it guards needs millions-fold magnification).
        curve.setDynamicRangeLimit(None)
        at = panelorder.insert_at(list(self._curves), key, self._source_pref)
        self._curves[key] = curve
        if at < len(self._curves) - 1:        # not last in the channels' order
            self._place_curves()
        self._buf[key] = CurveBuffer()
        self._unit_of[key] = unit
        self._conv_of[key] = self._conv(unit, self._display_unit)
        if self._bands_on:
            self._ensure_band(key)
        return True

    def remove_source(self, key):
        self._remove_band(key)
        curve = self._curves.pop(key, None)
        self._conv_of.pop(key, None)
        self._unit_of.pop(key, None)
        self._buf.pop(key, None)
        self._query_owned.discard(key)            # else a re-route while parked stays blank
        #                                           (feed() would keep ignoring the stale key)
        if self._load_state.pop(key, None) is not None:
            self._show_load_state()               # a removed curve leaves the load label
        if self._pending.pop(key, None) is not None:
            self._update_pending_band()           # …and the loading band
        if curve is None:
            return
        self.plot.removeItem(curve)
        if self._legend is not None:
            try:
                self._legend.removeItem(curve)
            except Exception:
                pass
        # No real-dimension source left → forget the dimension so the chart can adopt a new
        # one and the Dashboard frees the SinkPort's unit gate.
        if not any(self._is_real_dim(u) for u in self._unit_of.values()):
            self._reset_dimension()

    def feed(self, batch):
        # Accumulate the batch per source, then setData ONCE per source (not per
        # reading) into a bounded numpy buffer — the Tier-1 fix for the week-long
        # slowdown (DESIGN §21). Grow-mode "whole session" stays bounded because
        # the buffer decimates in place at its cap.
        touched: dict = {}
        for r in batch:
            if (r.key not in self._buf or r.key in self._query_owned
                    or not isinstance(r.value, (int, float))):
                continue                          # windowed → the query draw owns this curve
            # log Y needs strictly-positive values; a linear axis accepts any finite one
            ok = (r.status == 0 and r.value == r.value
                  and (r.value > 0 or not self._logy))
            tx, ty, tlo, thi = touched.setdefault(r.key, ([], [], [], []))
            tx.append(self._x(r.t))
            ty.append(r.value if ok else float("nan"))
            s = getattr(r, "sigma", None)         # inline σ from an uncertainty-creating
            if ok and s is not None:              # processor: scalar or (σ_lo, σ_hi)
                s_lo, s_hi = (s if isinstance(s, (tuple, list)) and len(s) == 2
                              else (s, s))
                tlo.append(float(s_lo) if s_lo == s_lo else float("nan"))
                thi.append(float(s_hi) if s_hi == s_hi else float("nan"))
            else:
                tlo.append(float("nan"))
                thi.append(float("nan"))
        for key, (tx, ty, tlo, thi) in touched.items():   # e.g. the gas fit
            buf = self._buf[key]
            # A live time-series display must never step BACKWARD in time: a stray older reading
            # (a device wall-clock correction, or a leftover window envelope) would make the buffer
            # non-monotonic and connect="finite" would draw a diagonal to the out-of-order point.
            # Keep only samples that advance past the running max (buffer end + this batch so far).
            tx_a = np.asarray(tx, dtype="f8")
            floor = float(buf.x[-1]) if len(buf) else float("-inf")
            runmax = np.maximum.accumulate(np.concatenate([[floor], tx_a[:-1]]))
            keep = tx_a > runmax
            if not keep.all():
                if not keep.any():
                    continue
                tx = tx_a[keep]
                ty = np.asarray(ty, dtype="f8")[keep]
                tlo = np.asarray(tlo, dtype="f8")[keep]
                thi = np.asarray(thi, dtype="f8")[keep]
            buf.append(tx, ty, (tlo, thi))
            self._dirty_curves.add(key)
        if self._dirty_curves:
            # Draw immediately (live, every drain tick, every value the instant it
            # arrives) unless this chart's dirty curves together exceed
            # _LIVE_FLUSH_MAX points or the dashboard-wide governor says the GUI
            # thread is overloaded (drain-timer period too long); then coalesce to
            # the ~10 Hz trailing timer. Each setData re-runs pyqtgraph's log-remap +
            # peak downsample over the WHOLE buffer, ~0.2 ms/1k points/curve.
            pts = sum(len(self._buf[k]) for k in self._dirty_curves if k in self._buf)
            if pts <= _LIVE_FLUSH_MAX and (self.governor is None
                                           or self.governor.immediate()):
                self._flush_dirty_curves()
            elif not self._flush_timer.isActive():   # heavy or throttled → trailing-edge coalesce
                self._flush_timer.start()

    def flush_pending_draws(self) -> None:
        """A trailing-edge curve redraw is pending (a heavy chart, or every chart
        while the governor throttles, coalesces to the ~10 Hz timer) → draw it now."""
        if self._flush_timer.isActive():
            self._flush_timer.stop()
            self._flush_dirty_curves()
        self._tag_labels.flush()

    def _flush_dirty_curves(self):
        for key in self._dirty_curves:
            if key in self._buf:                     # not removed while pending
                self._set_curve_data(key)
        self._dirty_curves.clear()

    def curve_keys(self):
        """The source keys this chart draws (routed curves) — the app queries each
        stored one for the parked window draw."""
        return list(self._curves)

    def _x_view_moved(self, *_a) -> None:
        cb = self.on_view_moved
        if cb is not None:
            cb()

    def x_view(self):
        """The time (X) range the plot shows now, (t0, t1)."""
        vb = getattr(self._pi, "vb", None)
        (a, b), _ = vb.viewRange() if vb is not None else ((0.0, 0.0), None)
        return float(a), float(b)

    def drawn_x(self, key, a, b):
        """The times of the samples the curve buffers in [a, b] (a copy, sorted) —
        what ChartCompleteness compares with the coverage map (DESIGN §22 I-16)."""
        buf = self._buf.get(key)
        if buf is None or not len(buf):
            return np.empty(0)
        x = buf.x
        i0 = int(np.searchsorted(x, a, side="left"))
        i1 = int(np.searchsorted(x, b, side="right"))
        return np.array(x[i0:i1], dtype="f8")

    def curve_name(self, key) -> str:
        """The curve's legend name (its key when it has none)."""
        curve = self._curves.get(key)
        return str(curve.name() or key) if curve is not None else str(key)

    def gaps(self, key, a, b, wider) -> list:
        """The stretches of [a, b] wider than ``wider`` in which the curve buffers no
        sample, [(lo, hi), ...] (``a`` and ``b`` count as samples) — ChartFeed.refresh
        asks it where a prefetch fill brought data the curve does not draw."""
        buf = self._buf.get(key)
        x = buf.x if buf is not None and len(buf) else np.empty(0)
        i0 = int(np.searchsorted(x, a, side="right"))
        i1 = int(np.searchsorted(x, b, side="left"))
        pts = np.concatenate(([float(a)], np.asarray(x[i0:i1], dtype="f8"), [float(b)]))
        return [(float(pts[i]), float(pts[i + 1]))
                for i in np.flatnonzero(np.diff(pts) > wider)]

    def set_query_owned(self, keys) -> None:
        """Assign which curves the window QUERY owns — called ONLY by ChartFeed.reconcile
        (DESIGN §22 I-6/I-8); the chart never decides ownership itself. feed() skips owned
        keys, so the re-stream / live tail can't fight the envelope draw. Set BEFORE the
        query draws land (no gradient-decimated flash before the clean envelope).

        Keys LEAVING the set are CLEARED (the old clear-on-Play, now a transition): the
        query envelope spans the whole parked window, and the feed that resumes
        re-experiences that span from its start — appending onto the envelope would make
        the buffer go BACKWARD in time (connect='finite' then draws a diagonal to the
        out-of-order point). Clearing lets feed rebuild monotonically; the curve refills
        within a frame or two. Non-curve keys are ignored."""
        new = {k for k in keys if k in self._curves}
        for key in self._query_owned - new:        # released → clear for the feed
            buf = self._buf.get(key)
            if buf is not None:
                buf.clear()
            if key in self._curves:
                self._curves[key].setData([], [])
        self._query_owned = new

    def set_window_curve(self, key, x, y, keep_newer=False, span=None, keep=()):
        """Draw a curve from a pre-reduced store-query envelope (min/max polyline, pixel-budgeted).
        Called ONLY by ChartFeed (DESIGN §22 I-6) — never wire another writer to this.
        Fed through the (now non-decimating) buffer so conversion, the σ band, and the coverage
        gap-break all apply unchanged — the buffer just holds the ~2·width envelope points without
        ever hitting its cap. The resolver's own NaN gap markers are stripped here; _set_curve_data
        re-inserts breaks from live coverage.

        Draws only — ownership is assigned separately by set_query_owned. A PARKED chart
        owns its stored curves (feed skips them): the envelope replaces the WHOLE curve
        (``keep_newer=False``). An UN-OWNED envelope (LIVE reset, PLAYING backdrop,
        LIVE/PLAYING backfill) is drawn with the key simply NOT in the owned set and
        ``keep_newer=True`` (chartfeed I-13 (2)): it replaces only the buffered samples up
        to its own last time and keeps the newer ones — the live tail or advance() slices
        that landed while the query was in flight — then feed() keeps appending, its
        monotonicity guard dropping the redundant older re-stream (≤ the curve's last time).

        ``span=(lo, hi)`` / ``keep=[(a, b), ...]`` make the draw a SPLICE (DESIGN §22
        I-12, "never less"): only the buffered samples inside ``span`` (widened to the
        result's own first/last sample; ``keep_newer`` still stops it at the result's last
        sample) are replaced, the rest of the curve stays drawn, and inside a ``keep``
        span the drawn samples stay and the result's are dropped (a span the read failed
        to serve, or finer detail a coarser result must not overwrite) — keep means keep
        what is drawn: a keep span that holds no buffered sample takes the result. x stays
        sorted, so the feed's monotonic guard and the σ band see one ordered curve."""
        buf = self._buf.get(key)
        if buf is None:
            return
        x = np.asarray(x, dtype="f8")
        y = np.asarray(y, dtype="f8")
        finite = np.isfinite(x)                    # drop resolver gap markers (gap_split re-adds)
        ex, ey = x[finite], y[finite]
        if span is not None or keep:
            self._splice_window_curve(key, buf, ex, ey, keep_newer, span, keep)
            return
        tail = None
        if keep_newer and len(buf):
            cut = float(ex[-1]) if len(ex) else float("-inf")
            i = int(np.searchsorted(buf.x, cut, side="right"))
            if i < len(buf):
                # COPY: the lane properties are views over the backing arrays that the
                # clear() + append() below overwrite.
                tail = (buf.x[i:].copy(), buf.y[i:].copy(),
                        buf.sigma_lo[i:].copy(), buf.sigma_hi[i:].copy())
        buf.clear()
        nan = np.full(ex.shape[0], np.nan)
        self._append_lanes(buf, (ex, ey, nan, nan))
        if tail is not None:
            self._append_lanes(buf, tail)
        self._set_curve_data(key)

    def _splice_window_curve(self, key, buf, ex, ey, keep_newer, span, keep) -> None:
        """set_window_curve's splice (see there): the buffer becomes [samples before the
        replaced range] + [kept samples and the result's samples inside it, merged in time
        order] + [samples after it]. New samples carry no inline σ, as in the whole draw."""
        lo, hi = ((-np.inf, np.inf) if span is None
                  else (float(span[0]), float(span[1])))
        if len(ex):
            lo = min(lo, float(ex[0]))
            hi = min(hi, float(ex[-1])) if keep_newer else max(hi, float(ex[-1]))
        elif keep_newer:
            return                                 # nothing to place under the newer samples
        lanes = (buf.x, buf.y, buf.sigma_lo, buf.sigma_hi)
        i0 = int(np.searchsorted(lanes[0], lo, side="left"))
        i1 = int(np.searchsorted(lanes[0], hi, side="right"))
        mx = lanes[0][i0:i1]
        held = np.zeros(mx.shape[0], dtype=bool)
        take = (ex >= lo) & (ex <= hi)
        for a, b in keep:
            inside = (mx >= a) & (mx <= b)
            if not inside.any():
                # nothing drawn there to keep (a buffer re-made or emptied since the
                # span was named): the result fills it
                continue
            held |= inside
            take &= ~((ex >= a) & (ex <= b))
        nan = np.full(int(take.sum()), np.nan)
        new = (ex[take], ey[take], nan, nan)
        # COPIES: the lanes are views over the backing arrays clear() + append() overwrite
        head = [a[:i0].copy() for a in lanes]
        tail = [a[i1:].copy() for a in lanes]
        mid = [np.concatenate([a[i0:i1][held], n]) for a, n in zip(lanes, new, strict=True)]
        order = np.argsort(mid[0], kind="stable")
        mid = [a[order] for a in mid]
        buf.clear()
        for lanes in (head, mid, tail):
            self._append_lanes(buf, lanes)
        self._set_curve_data(key)

    @staticmethod
    def _append_lanes(buf, lanes) -> None:
        """Append ``(x, y, sigma_lo, sigma_hi)`` lanes to ``buf`` in pieces of at most
        half its cap. A buffer a parked chart's details have filled holds up to the cap
        (120k points), and one batch near the cap breaks CurveBuffer.append: a batch over
        the cap keeps only its own newest samples (what was buffered before it, the
        oldest of the curve, is gone: the line starts mid-plot), and one of exactly the
        cap after a single buffered sample never ended. In pieces, an overflow goes
        through the buffer's in-place 2:1 decimation instead, which keeps the whole span
        with its left edge pinned and only coarsens it."""
        px, py, plo, phi = lanes
        step = max(1, buf.cap // 2)
        for i in range(0, len(px), step):
            j = i + step
            buf.append(px[i:j], py[i:j], (plo[i:j], phi[i:j]))

    # -- pending reads: the loading band (DESIGN §22 I-14) --------------------
    def set_pending(self, key, loading=(), failed=(), inflight=()) -> None:
        """ChartFeed's reads of ``key`` not served yet: ``loading`` spans (a read
        failed to serve them, a retry is due), ``failed`` spans (their retries ran
        out) and ``inflight`` spans (a read on its way asks for them).

        A loading or failed span the curve has nothing drawn in gets a hatched band
        behind the curves ("loading" grey, "failed" in the flag colour) and the line
        is broken there instead of bridging it with a straight segment. An in-flight
        span NEVER breaks the line (I-12, "never less": a read on its way takes
        nothing away — a zoom between two drawn samples keeps the segment joining
        them until the result is spliced in); it is banded "loading" only beyond
        the curve's drawn extent, and there only where the curve's coverage (the gap
        provider, when it knows any) says data exists. A span the curve still shows
        data in (I-12 keeps it) gets neither. Set by ChartFeed only; display-only
        (the recording plot export's feed sends none, the export preview hides it)."""
        new = (tuple((float(a), float(b)) for a, b in loading),
               tuple((float(a), float(b)) for a, b in failed),
               tuple((float(a), float(b)) for a, b in inflight))
        old = self._pending.get(key, ((), (), ()))
        if new == old:
            return
        buf = self._buf.get(key)
        x = np.asarray(buf.x) if buf is not None else np.empty(0)
        before = self._pending_breaks(key, x)
        if new == ((), (), ()):
            self._pending.pop(key, None)
        else:
            self._pending[key] = new
        if buf is not None and self._pending_breaks(key, x) != before:
            self._set_curve_data(key)                  # the line's breaks moved
        else:
            self._update_pending_band()

    def pending_band(self) -> list:
        """The band drawn now: [(a, b, "loading" | "failed")], in time order."""
        return [(float(a), float(b), st) for a, b, st in self._band]

    @contextlib.contextmanager
    def band_hidden(self):
        """The loading band hidden for an image render of this live chart (the
        export dialog's preview): it is display-only, never part of a plot image."""
        shown = [it for it in self._pending_items if it.isVisible()]
        for it in shown:
            it.hide()
        try:
            yield
        finally:
            for it in shown:
                it.show()

    def _pending_breaks(self, key, x) -> list:
        """Where the line must break for ``key``'s pending spans: the middle of each
        loading or failed span (a read FAILED to serve it) that holds no buffered
        sample yet lies inside the drawn extent. Never an in-flight span (I-12)."""
        spans = self._pending.get(key)
        if not spans or x.size < 2:
            return []
        out = []
        for a, b in (*spans[0], *spans[1]):
            if not (x[0] < 0.5 * (a + b) < x[-1]):
                continue
            i = int(np.searchsorted(x, a, side="left"))
            if i >= x.size or x[i] > b:                # nothing drawn inside [a, b]
                out.append(0.5 * (a + b))
        return out

    def _update_pending_band(self) -> None:
        """Lay the band out from the pending spans and what each curve draws. A
        loading or failed span: the whole span where the curve has no sample in it,
        else the parts beyond the curve's drawn extent. An in-flight span: only the
        parts beyond the drawn extent (inside it the line is drawn across, I-12),
        clipped to where the curve's coverage says data exists — no hatching over
        the plot before a recording starts or after it ends (a real gap is never
        banded, I-14)."""
        from ..store.intervals import merge
        parts: dict = {"loading": [], "failed": []}
        for key, spans in self._pending.items():
            buf = self._buf.get(key)
            x = np.asarray(buf.x) if buf is not None else np.empty(0)
            for state, lst in (("loading", spans[0]), ("failed", spans[1])):
                for a, b in lst:
                    if b <= a:
                        continue
                    i = int(np.searchsorted(x, a, side="left")) if x.size else 0
                    if not x.size or i >= x.size or x[i] > b:
                        parts[state].append((a, b))    # nothing drawn in the span
                        continue
                    if a < x[0]:
                        parts[state].append((a, float(x[0])))
                    if b > x[-1]:
                        parts[state].append((float(x[-1]), b))
            parts["loading"] += self._inflight_band(key, x, spans[2])
        band = [(a, b, st) for st in ("loading", "failed") for a, b in merge(parts[st])]
        self._band = band
        for i, (a, b, st) in enumerate(band):
            it = self._band_item(i)
            it.setRegion((a, b))
            c = QColor(FLAG_COLOR if st == "failed" else "#8b949e")
            c.setAlpha(110 if st == "failed" else 90)
            brush = pg.mkBrush(c)
            brush.setStyle(Qt.BrushStyle.BDiagPattern)
            it.setBrush(brush)
            it.setHoverBrush(brush)
            it.show()
        for it in self._pending_items[len(band):]:
            it.hide()

    def _inflight_band(self, key, x, spans) -> list:
        """The band over ``key``'s in-flight spans: what lies beyond the curve's
        drawn extent, within its known coverage (all of it while the coverage is
        unknown or empty: the read may still find data there)."""
        out = []
        for a, b in spans:
            if b <= a:
                continue
            if not x.size:
                out.append((a, b))                     # nothing drawn at all
                continue
            if a < x[0]:
                out.append((a, min(b, float(x[0]))))
            if b > x[-1]:
                out.append((max(a, float(x[-1])), b))
        if not out or self._gap_provider is None:
            return out
        try:
            cov = self._gap_provider(key)
        except Exception:                              # coverage unavailable → no clip
            return out
        if not cov:
            return out
        from ..store.intervals import intersect
        return intersect(out, [(float(a), float(b)) for a, b in cov])

    def _band_item(self, i):
        """The i-th band region item (made on first use, then reused)."""
        while len(self._pending_items) <= i:
            none = pg.mkPen(None)
            it = pg.LinearRegionItem(values=(0.0, 1.0), orientation="vertical",
                                     movable=False, pen=none, hoverPen=none)
            it.setZValue(-30)                          # behind the curves and σ bands
            self.plot.getViewBox().addItem(it, ignoreBounds=True)   # never drives autorange
            self._pending_items.append(it)
        return self._pending_items[i]

    # -- load state (DESIGN §22 I-14) ----------------------------------------
    def set_load_state(self, key, state) -> None:
        """ChartFeed's word on a curve's last read: None (drawn), "loading" (a read
        failed and a retry is due) or "failed" (the retries ran out). The drawing is
        kept in every state, never replaced by "no data"; one line of text over the
        plot's bottom-left corner names the curves that are loading or failed to load.
        Set by ChartFeed only (DESIGN §22 I-14); display-only, never in an export."""
        if state is None:
            if self._load_state.pop(key, None) is None:
                return
        elif self._load_state.get(key) == state:
            return
        else:
            self._load_state[key] = state
        self._show_load_state()

    def load_state(self, key):
        """The curve's load state (None, "loading" or "failed")."""
        return self._load_state.get(key)

    def load_text(self) -> str:
        """The load label's whole text ("" while every curve is drawn); the label shows
        it elided to the plot's width."""
        lbl = self._load_lbl
        return self._load_full if lbl is not None and not lbl.isHidden() else ""

    def _show_load_state(self) -> None:
        def names(want):                           # in the legend's (curve) order
            return [str(self._curves[k].name() or k) for k in self._curves
                    if self._load_state.get(k) == want]
        failed, loading = names("failed"), names("loading")
        lbl = self._load_lbl
        if not failed and not loading:
            if lbl is not None:
                lbl.hide()
            return
        if lbl is None:
            lbl = self._load_lbl = QLabel(self.plot)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            vb = getattr(self._pi, "vb", None)
            if vb is not None:
                vb.sigResized.connect(self._place_load_label)   # follow the plot area
        def count(n):
            return f"{n} curve" + ("s" if n != 1 else "")
        parts, short = [], []
        # the completeness badge (I-16), when shown, carries the one retry action
        hint = "" if self._done_state is not None else " — pan or zoom to retry"
        if failed:
            parts.append("⚠ Failed to load " + ", ".join(failed) + hint)
            short.append(f"⚠ {count(len(failed))} failed to load" + hint)
        if loading:
            parts.append("Loading " + ", ".join(loading) + " …")
            short.append(f"Loading {count(len(loading))} …")
        lbl.setStyleSheet(
            f"color: {FLAG_COLOR if failed else '#8b949e'};"
            " background-color: rgba(13, 17, 23, 200); padding: 1px 5px;"
            " border-radius: 3px;")
        self._load_full = "   ".join(parts)
        self._load_short = "   ".join(short)
        self._place_load_label()
        lbl.show()
        lbl.raise_()

    def _place_load_label(self, *_a) -> None:
        """Pin the load label inside the plot area's bottom-left corner, its text elided
        to the plot area's width (a dashboard tile with real curve names cut it
        mid-word at the plot's right edge). A text that does not fit counts the curves
        instead of naming them, so the state and the retry hint stay readable (the
        label takes no mouse: no tooltip could show the rest)."""
        lbl = self._load_lbl
        vb = getattr(self._pi, "vb", None)
        if lbl is None or vb is None:
            return
        rect = vb.sceneBoundingRect()
        room = max(60, int(rect.width()) - 12 - 14)    # the margins, the label's padding
        fm = lbl.fontMetrics()
        text = self._load_full
        if fm.horizontalAdvance(text) > room:
            text = self._load_short
        lbl.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, room))
        lbl.adjustSize()
        corner = self.plot.mapFromScene(rect.bottomLeft())
        lbl.move(int(corner.x()) + 6, max(0, int(corner.y()) - lbl.height() - 6))

    # -- completeness badge (DESIGN §22 I-16) ---------------------------------
    _BADGE_LOOK = {
        "complete": ("✓ Complete", "#3fb950"),
        "incomplete": ("⚠ Incomplete — retry", FLAG_COLOR),
    }

    def set_completeness(self, state, percent=None, tip: str = "",
                         label: str | None = None, keep_room: bool = False) -> None:
        """ChartCompleteness's word on the chart (DESIGN §22 I-16), shown compactly in
        a strip under the time axis, at the right, so it never covers data:
        "complete" ("✓ Complete"), "loading" ("Loading NN %", the share of the
        expected time that is drawn) or "incomplete" ("⚠ Incomplete — retry": a read
        failed and its retries ran out, or the hub did not answer; clicking it reads
        the missing data again through on_completeness_retry). None hides it and
        gives the strip back to the plot (LIVE following the live edge, a held X
        put back on autorange included; playing; a chart with no stored curve).
        ``tip`` is its tooltip; ``label`` replaces the state's text ("✓ Stored data
        complete": complete, with curves the check does not count). Its look changes
        with the state only; a new percent changes the text (a drag moves it every
        frame). ``keep_room`` (with None: playing, the badge back at the pause) keeps
        the strip, so the plot does not jump; a later None without it gives a strip
        so kept back (a play that ran into the live edge: LIVE, no badge comes back).
        Display only, never in an export (a widget beside the plot, not a scene
        item)."""
        new = None if state is None else (str(state), None if percent is None
                                          else int(percent))
        btn = self._done_btn
        if new is None:
            if self._done_state is not None:
                self._done_state = None
                if btn is not None:
                    btn.hide()
                if not keep_room:
                    self._reserve_badge_room(0)
                self._show_load_state()                # its retry hint is back
            elif not keep_room:
                self._reserve_badge_room(0)            # a strip kept while playing
            return
        if btn is None:
            btn = self._done_btn = QPushButton(self.plot)
            btn.setFlat(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(self._completeness_clicked)
            vb = getattr(self._pi, "vb", None)
            if vb is not None:
                vb.sigResized.connect(self._place_done_badge)   # follow the plot
        old, self._done_state = self._done_state, new
        st, pct = new
        if old is None or old[0] != st:               # the state's look
            color = self._BADGE_LOOK.get(st, ("", "#8b949e"))[1]
            btn.setCursor(Qt.CursorShape.PointingHandCursor if st == "incomplete"
                          else Qt.CursorShape.ArrowCursor)
            btn.setStyleSheet(
                f"QPushButton {{ color: {color}; background: transparent;"
                " border: 1px solid transparent; border-radius: 3px;"
                " padding: 0px 4px; font-size: 11px; }"
                + (f" QPushButton:hover {{ border-color: {color}; }}"
                   if st == "incomplete" else ""))
            if old is None:
                self._show_load_state()                # the badge carries the retry
        text = label or self._BADGE_LOOK.get(
            st, (f"Loading {pct if pct is not None else 0} %",))[0]
        if btn.text() != text:
            btn.setText(text)
            btn.adjustSize()
        if btn.toolTip() != tip:
            btn.setToolTip(tip)
        self._place_done_badge()
        if btn.isHidden():
            btn.show()
            btn.raise_()

    def completeness(self):
        """The badge shown now: (state, percent), or None while it is hidden."""
        return self._done_state

    def completeness_text(self) -> str:
        """The badge's text ("" while it is hidden)."""
        btn = self._done_btn
        return btn.text() if btn is not None and self._done_state is not None else ""

    def _completeness_clicked(self) -> None:
        if self._done_state is None or self._done_state[0] != "incomplete":
            return                                     # only "Incomplete — retry" acts
        cb = self.on_completeness_retry
        if cb is not None:
            cb()

    def _reserve_badge_room(self, px: int) -> None:
        """Grow the plot's bottom margin by `px` (0: give it back): the strip under
        the time axis's labels the completeness badge sits in."""
        px = max(0, int(px))
        lay = getattr(self._pi, "layout", None)
        if lay is None or px == self._badge_room:
            return
        left, top, right, bottom = lay.getContentsMargins()
        lay.setContentsMargins(left, top, right, max(0.0, bottom - self._badge_room) + px)
        self._badge_room = px

    def _place_done_badge(self, *_a) -> None:
        """Pin the badge at the right of the strip under the time axis (the load
        label sits inside the plot's bottom-left corner, the legend top-right)."""
        btn = self._done_btn
        pi = self._pi
        if btn is None or self._done_state is None or pi is None:
            return
        self._reserve_badge_room(btn.height() + 2)
        corner = self.plot.mapFromScene(pi.sceneBoundingRect().bottomRight())
        btn.move(max(0, int(corner.x()) - btn.width() - 4),
                 max(0, int(corner.y()) - btn.height() - 1))

    def clear_history(self):
        self._zoom_timer.stop()                   # cancel a pending zoom re-query for the OLD
        self._zoom_more = False                   #   window (else it fires _fire_zoom on the
        self._last_zoom_x = None                  #   stale viewRange and paints the wrong slice,
        #                                           and its shared key kills the fresh park query)
        self._query_owned = set()                 # go-live / new window → feed drives again
        self._held_x = None                       # X autoranges again (below)
        if self._pending:                         # ChartFeed re-sends what the new view is
            self._pending.clear()                 # waiting for (its navigation)
            self._update_pending_band()
        for key, buf in self._buf.items():
            buf.clear()
            self._curves[key].setData([], [])
        for lo, hi, _fill in self._bands.values():
            lo.setData([], [])                # clear σ bands too, else a source with no
            hi.setData([], [])                # data in the new window keeps a stale band
        #                                       drawn as a horizontal span (the re-stream
        #                                       only repaints bands for sources it feeds)
        self._sync_markers()                  # reposition tags at the new time base
        self._view_pending = None             # (a kept Y zoom too: the new slice fits)
        self.plot.enableAutoRange()           # a freshly-loaded slice auto-fits once;
        #                                       then the user's zoom/pan is respected

    def _emit_manual_x_range(self, _mask=None):
        """A USER pan/zoom (pyqtgraph's sigRangeChangedManually, emitted after the range is
        applied) → tell the Dashboard so it aligns the sibling time-charts. Only a gesture
        that moved X is broadcast; the mask is not trusted (a drag always reports
        [True, True]). Every pyqtgraph gesture that moves X goes through
        setRange(disableAutoRange=True), so a chart still autoranging X after the gesture
        was touched on Y only (wheel/drag over the Y axis) → no broadcast, else a live
        chart's scrolling X would freeze every sibling. An X-frozen chart skips the
        broadcast when X equals the last range it sent or adopted (set_x_range), so a
        follower's Y-only gesture does not re-broadcast its sibling's range. Re-entrancy
        is guarded on the Dashboard side."""
        if self.on_x_range is None:
            return
        if self._pi.vb.autoRangeEnabled()[0]:
            return                            # X still autoranging → the gesture was Y-only
        (t0, t1), _ = self._pi.vb.viewRange()
        last = self._last_x_broadcast
        if (last is not None and abs(t0 - last[0]) < 1e-9
                and abs(t1 - last[1]) < 1e-9):
            return
        self._last_x_broadcast = (float(t0), float(t1))
        self.on_x_range(float(t0), float(t1))

    def _emit_x_autorange(self, *_):
        """The 'A' button was clicked (pyqtgraph has already re-enabled this chart's
        autorange) → tell the Dashboard so the linked siblings autorange their X too.
        PARKED (frame_target answers a window): X frames that window EXACTLY instead,
        Y keeps autoranging — the plain autorange fit the whole buffer (the base's
        margins past the window and whatever a pan drew) with padding, so the line
        started mid-plot again (DESIGN §22 I-15)."""
        self._frame_parked()
        if self.on_x_autorange is not None:
            self.on_x_autorange()

    def _frame_parked(self) -> bool:
        """Frame X on ChartFeed's parked window (frame_target), if it names one."""
        fn = self.frame_target
        if fn is None:
            return False
        try:
            span = fn()
        except Exception:                         # noqa: BLE001 — plain autorange then
            return False
        if not span:
            return False
        self.frame_window(*span)
        return True

    def set_x_range(self, t0, t1):
        """Adopt a sibling chart's X (time) range (cross-panel link) — exact, no padding.
        Switches this chart's X autorange off, as any manual pan does; the source chart's
        'A' button turns it back on (set_x_autorange)."""
        self.plot.setXRange(t0, t1, padding=0)
        self._last_zoom_x = (float(t0), float(t1))    # stamp so a later Y-only zoom on THIS
        #                                               panel is still recognised as X-unchanged
        self._last_x_broadcast = (float(t0), float(t1))  # and a Y-only gesture on this
        #                                               follower does not re-broadcast the
        #                                               adopted range (it would freeze any
        #                                               sibling still autoranging onto it)

    def set_x_autorange(self):
        """Put this chart's X back on autorange (a linked sibling's 'A' button) — it then
        fits its OWN data; there is no common window across the linked charts. PARKED:
        it frames ChartFeed's window exactly, as its own 'A' does."""
        if not self._frame_parked():
            self.plot.enableAutoRange(x=True)

    def zoom_time(self, t0, t1):
        self.plot.setXRange(t0, t1, padding=0.05)     # time is the X axis here

    def frame_window(self, t0, t1):
        """Frame X on EXACTLY [t0, t1] — a navigation onto a Timeline window, a
        bookmark, a jump to a tag or a recording, a campaign landing (DESIGN §22
        I-15): no padding, so the plot shows what the Timeline selected and the line
        runs to both edges; Y keeps autoranging. Programmatic, not a gesture: no zoom
        re-query, no X-link broadcast, and the stamps make a later Y-only gesture
        read as X-unchanged (as set_x_range does)."""
        if not t1 > t0:
            return
        self.plot.getViewBox().setXRange(t0, t1, padding=0)
        self._last_zoom_x = (float(t0), float(t1))
        self._last_x_broadcast = (float(t0), float(t1))
        self._held_x = (float(t0), float(t1))

    def hold_view(self, t0, t1):
        """A pause (LIVE or PLAYING → PARKED, no navigation): hold X where it is —
        exact, no jump: a view still autoranging is frozen there (frame_window), a
        view the user set stays — and return it, the parked chart's view (DESIGN
        §22 I-15: its base then reads past the view's edges, so the line reaches
        them). A view the user set is returned wherever it is: a LIVE zoom or pan
        draws the history it shows under the tail (I-13 (2)), also before the
        window — returning None there left the chart no view, so the pause's base
        read only the window and replaced the whole curve: the history the user was
        looking at went blank, and a completeness re-read (no view: the base again)
        could not bring it back (I-16). None — X untouched — for an autoranging
        view that does not overlap the window [t0, t1] (nothing of it shown yet:
        an empty chart's default range)."""
        vb = self.plot.getViewBox()
        auto = bool(vb.autoRangeEnabled()[0])
        if auto:
            vb.updateAutoRange()                  # a pending fit first: the view shown next
        (a, b), _ = vb.viewRange()
        a, b = float(a), float(b)
        if not b > a:
            return None
        if not auto:
            return a, b                           # the user's view, where it is
        if not (a < t1 and b > t0):
            return None
        self.frame_window(a, b)
        return a, b

    def release_hold(self) -> None:
        """Play (PARKED → PLAYING): X held by frame_window and not moved since — a
        navigation's frame, a pause, 'A' — goes back on autorange, so the chart
        follows the playhead as it did before the parked frame existed; a view the
        user zoomed or panned stays where it is."""
        held, self._held_x = self._held_x, None
        if held is None:
            return
        (a, b), _ = self.plot.getViewBox().viewRange()
        tol = 1e-6 * max(1e-9, held[1] - held[0])
        if abs(a - held[0]) <= tol and abs(b - held[1]) <= tol:
            self.plot.enableAutoRange(x=True)

    def trim_to(self, x_min):
        """Drop buffered points older than x_min so the live window slides instead
        of growing (slide mode). In grow mode the buffer's own cap bounds it.
        Called by ChartFeed.trim_live only (DESIGN §22 I-6)."""
        for key, buf in self._buf.items():
            if buf.trim(x_min):
                self._set_curve_data(key)

    def held_x_range(self):
        """The X (time) range while the chart HOLDS it — a user pan or zoom, a linked
        sibling's (set_x_range) or a parked frame switched X autorange off — else
        None (X follows its data). ChartFeed.trim_live keeps the history left of a
        held view (DESIGN §22 I-12)."""
        vb = self.plot.getViewBox()
        if vb.autoRangeEnabled()[0]:
            return None
        (a, b), _ = vb.viewRange()
        return float(a), float(b)


class _FlagFace(QFrame):
    """Shown in a 7-seg readout's place, in the LCD's frame, while the instrument
    reports a condition (a QLCDNumber draws digits only). Painted, so the word
    scales with the widget as the LCD's digits do and stays whole in a small panel
    (the app stylesheet's font-size would override a QLabel's setFont); the Ignored
    policy keeps a long word from pushing the panel wider."""

    def __init__(self, like: QFrame | None = None, parent=None):
        super().__init__(parent)
        self.text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        if like is not None:                         # the same box as the LCD's
            self.setFrameShape(like.frameShape())
            self.setFrameShadow(like.frameShadow())
            self.setLineWidth(like.lineWidth())

    def set_text(self, text: str) -> None:
        if text != self.text:
            self.text = text
            self.setToolTip(f"The instrument reports: {text}" if text else "")
            self.update()

    def paintEvent(self, event):                                     # noqa: N802
        super().paintEvent(event)                    # the frame
        if not self.text:
            return
        r = QRectF(self.contentsRect())
        font = QFont(self.font())
        font.setBold(True)
        font.setPixelSize(max(8, int(r.height() * 0.55)))
        width = QFontMetricsF(font).horizontalAdvance(self.text)
        if width > r.width() * 0.92:                 # too wide: shrink to fit
            font.setPixelSize(max(6, int(font.pixelSize() * r.width() * 0.92 / width)))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setFont(font)
        p.setPen(QColor(FLAG_COLOR))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, self.text)
        p.end()


class _Readout(QFrame):
    def __init__(self, source, color: str, parent=None):
        super().__init__(parent)
        self.unit = source.unit or ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(2)
        self._name = QLabel()
        self.set_name(source)
        lay.addWidget(self._name)
        self.lcd = QLCDNumber()
        self.lcd.setDigitCount(9)
        self.lcd.setSegmentStyle(QLCDNumber.Flat)
        self.lcd.setMinimumHeight(48)
        self.lcd.display("----")
        self.set_color(color)
        # the LCD, or the condition's word in its place (set_value)
        self.flag = _FlagFace(like=self.lcd)
        self._face = QStackedWidget()
        self._face.addWidget(self.lcd)
        self._face.addWidget(self.flag)
        lay.addWidget(self._face)
        u = QLabel(self.unit)
        u.setStyleSheet("color:#7f8a99; font-size:10px;")
        lay.addWidget(u)

    def set_name(self, source) -> None:
        self._name.setText(getattr(source, 'label', source.name))
        # a longer name (another device of the same name came up) takes a second line
        # rather than pushing the panels beside it away
        self._name.setWordWrap(bool(getattr(source, "tail", "")))

    def set_color(self, color: str) -> None:
        """The channel's colour: its name and the LCD digits."""
        self._name.setStyleSheet(f"color:{color}; font-weight:700;")
        pal = self.lcd.palette()
        pal.setColor(QPalette.ColorRole.WindowText, QColor(color))
        self.lcd.setPalette(pal)

    def set_value(self, value, status):
        """Show one reading: its number; the instrument's condition when it names
        one (status_text, e.g. "Underrange"); else "----" (a failed read)."""
        word = status_text(status)
        self.flag.set_text(word)
        self._face.setCurrentWidget(self.flag if word else self.lcd)
        if status == 0 and isinstance(value, (int, float)) and value == value:
            self.lcd.display(f"{value:.4g}")
        else:
            self.lcd.display("----")

    def flagged(self) -> str:
        """The condition shown instead of the digits, or "" while they show."""
        return self.flag.text if self._face.currentWidget() is self.flag else ""


class NumericPanel(Panel):
    kind = "numeric"
    accepts = frozenset({"float", "bool"})

    def __init__(self, parent=None):
        super().__init__(parent)
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(6, 6, 6, 6)
        self._outer.setSpacing(6)
        self._readouts: dict = {}        # key -> readout, top to bottom
        self._source_pref: list = []     # the channels' order (core.panelorder)
        self._last_t: dict = {}          # key -> t of the sample shown (time guard)
        self._placeholder = QLabel("Route sources here.")
        self._placeholder.setStyleSheet("color:#7f8a99;")
        self._outer.addWidget(self._placeholder)
        self._outer.addStretch(1)

    def add_source(self, key, source):
        if key in self._readouts:
            return
        ro = _Readout(source, color_for(key))
        keys = list(self._readouts)
        at = panelorder.insert_at(keys, key, self._source_pref)
        keys.insert(at, key)
        self._readouts[key] = ro
        self._readouts = {k: self._readouts[k] for k in keys}
        self._outer.insertWidget(1 + at, ro)   # (below the placeholder)
        self._placeholder.setVisible(False)

    def recolor_source(self, key):
        ro = self._readouts.get(key)
        if ro is not None:
            ro.set_color(color_for(key))

    def rename_source(self, key, source):
        ro = self._readouts.get(key)
        if ro is not None:
            ro.set_name(source)

    def source_order(self) -> list:
        """The keys of the readouts, top to bottom."""
        return list(self._readouts)

    def set_source_order(self, keys) -> None:
        """The channels' order: the readouts shown take it at once, and a channel
        that arrives later goes to its place in it."""
        self._source_pref = list(keys)
        order = panelorder.arranged(self._readouts, self._source_pref)
        if order == list(self._readouts):
            return
        self._readouts = {k: self._readouts[k] for k in order}
        for ro in self._readouts.values():
            self._outer.removeWidget(ro)
        for i, ro in enumerate(self._readouts.values()):
            self._outer.insertWidget(1 + i, ro)

    def remove_source(self, key):
        self._last_t.pop(key, None)
        ro = self._readouts.pop(key, None)
        if ro is not None:
            ro.hide()                    # before the reparent — else the visible readout
            ro.setParent(None)           # re-shows as a transient top-level window
            ro.deleteLater()
        self._placeholder.setVisible(not self._readouts)

    def feed(self, batch):
        # Per-key time guard: a sample OLDER than the one shown is dropped, so a
        # route backfill landing late (ChartFeed, async) never replaces a newer live
        # value. clear_history resets it for the new slice.
        for r in batch:
            ro = self._readouts.get(r.key)
            if ro is not None and not r.t < self._last_t.get(r.key, float("-inf")):
                self._last_t[r.key] = r.t
                ro.set_value(r.value, r.status)

    def clear_history(self):
        self._last_t.clear()             # the head jumped: the next slice may be older


# --------------------------------------------------------------------------- #
#  Trace displays — virtual SINKS for a "trace" source (RGA / RF / audio …)
# --------------------------------------------------------------------------- #
def _axis_text(label, unit):
    return f"{label} [{unit}]" if unit else label


def _trace_colormap():
    for name in ("inferno", "viridis", "CET-L17", "CET-L9", "CET-L4"):
        try:
            cm = pg.colormap.get(name)
            if cm is not None:
                return cm
        except Exception:
            continue
    return None


class SpectrumPanel(Panel, _LegendPanel):
    """A trace as a line — intensity vs its swept axis. Unlike a chart, each scan
    *replaces* the curve rather than scrolling. Log-y (values span decades)."""

    kind = "spectrum"
    accepts = frozenset({"trace"})

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget(axisItems={"left": _LogAxis(orientation="left")})
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.setLabel("bottom", "x")
        self.plot.setLabel("left", "Intensity")
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.plot.setLogMode(x=False, y=True)
        # X is pinned to the scan range (set in feed); Y auto-ranges (log-aware,
        # so we don't do manual log math) to the data visible within that X.
        self.plot.enableAutoRange(x=False, y=True)
        self.plot.getViewBox().setAutoVisible(y=True)
        self._legend = add_legend(self.plot)   # its place: the arrangement (§8.5.3)
        self.plot.getPlotItem().setClipToView(True)
        lay.addWidget(self.plot)
        self._curves: dict = {}            # current run (bright)
        self._prev_curves: dict = {}       # previous completed run (dim, overlay)
        self._last_complete: dict = {}     # key -> (x, y) of last complete scan
        self._xr = None                    # pinned X range (declared axis extent)
        self._logy = True
        self._cursor_lines: dict = {}      # trend cursors (id -> InfiniteLine)
        self.on_cursor_move = None          # set by the Dashboard

    def config_fields(self):
        return super().config_fields() + [
            ("logy", "Logarithmic Y", "bool", self._logy, {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if "logy" in values:
            self._logy = bool(values["logy"])
            self.plot.setLogMode(x=False, y=self._logy)

    def set_display_name(self, name):
        super().set_display_name(name)
        self.plot.setTitle(name or None)

    def state(self):
        return {"logy": self._logy}

    def set_state(self, st):
        self.apply_config({"logy": st.get("logy", True)})
        self.set_display_name(self.title)

    def add_source(self, key, source):
        if key in self._curves:
            return
        # previous-run ghost drawn underneath, current run on top
        self._prev_curves[key] = self.plot.plot(
            [], [], pen=pg.mkPen((120, 130, 145), width=1.0), name="previous")
        self._curves[key] = self.plot.plot(
            [], [], pen=pg.mkPen(color_for(key), width=1.5),
            name=getattr(source, 'label', source.name))

    def recolor_source(self, key):
        curve = self._curves.get(key)
        if curve is not None:
            curve.setPen(pg.mkPen(color_for(key), width=1.5))
            _repaint_legend(self._legend)

    def rename_source(self, key, source):
        curve = self._curves.get(key)
        if curve is not None:
            _rename_curve(self._legend, curve, source)

    def remove_source(self, key):
        for store in (self._curves, self._prev_curves):
            curve = store.pop(key, None)
            if curve is not None:
                self.plot.removeItem(curve)
        self._last_complete.pop(key, None)

    def clear_history(self):
        for store in (self._curves, self._prev_curves):
            for c in store.values():
                c.setData([], [])
        self._last_complete.clear()
        self._xr = None

    def feed(self, batch):
        # latest[key] = [trace_to_show, complete_trace_or_None]
        latest: dict = {}
        for r in batch:
            if r.key in self._curves and isinstance(r.value, Trace):
                slot = latest.setdefault(r.key, [None, None])
                slot[0] = r.value
                if not r.partial:
                    slot[1] = r.value
        for key, (tr, complete) in latest.items():
            y = np.where(tr.y > 0, tr.y, np.nan)            # log-safe
            self._curves[key].setData(tr.x, y, connect="finite")   # current (bright)
            self.plot.setLabel("bottom", _axis_text(tr.x_label, tr.x_unit))
            self.plot.setLabel("left", _axis_text(tr.y_label, tr.y_unit))
            # Pin X to the trace's declared range so a partial fill or a stale
            # ghost from a different scan range can't stretch the axis past it.
            lo = tr.x_lo if tr.x_lo is not None else float(tr.x[0])
            hi = tr.x_hi if tr.x_hi is not None else float(tr.x[-1])
            if hi > lo and self._xr != (lo, hi):
                self.plot.setXRange(lo, hi, padding=0.01)
                self._xr = (lo, hi)
            if complete is not None:
                # The finished scan becomes the dim "previous" ghost that the next
                # live-filling run overlays. Redrawn only here (on a full scan).
                cy = np.where(complete.y > 0, complete.y, np.nan)
                prev = self._prev_curves.get(key)
                if prev is not None:
                    prev.setData(complete.x, cy, connect="finite")
                self._last_complete[key] = (complete.x, cy)

    def set_cursors(self, cursors):
        """Draw trend-cursor lines: cursors = [(id, name, mz, value, color)]."""
        current = {c[0]: c for c in cursors}
        for cid in list(self._cursor_lines):
            if cid not in current:
                self.plot.removeItem(self._cursor_lines.pop(cid))
        for cid, (name, mz, value, color) in {c[0]: c[1:] for c in cursors}.items():
            label = f"{name}: {fmt(value)}"
            line = self._cursor_lines.get(cid)
            if line is None:
                line = pg.InfiniteLine(
                    pos=mz, angle=90, movable=True,
                    pen=pg.mkPen(color, width=1, style=Qt.DashLine), label=label,
                    labelOpts={"position": 0.96, "color": color,
                               "fill": (10, 14, 19, 180)})
                line.sigPositionChangeFinished.connect(
                    lambda _=None, cid=cid: self._on_cursor_drag(cid))
                self.plot.addItem(line)
                self._cursor_lines[cid] = line
            else:
                if abs(line.value() - mz) > 1e-6:
                    line.blockSignals(True)
                    line.setValue(mz)
                    line.blockSignals(False)
                try:
                    if line.label.format != label:  # skip the no-op relayout
                        line.label.setFormat(label)
                except Exception:
                    pass

    def _on_cursor_drag(self, cid):
        line = self._cursor_lines.get(cid)
        if line is not None and self.on_cursor_move is not None:
            self.on_cursor_move(cid, float(line.value()))


def _time_binned(scans, t0, t1, rows, hold=True):
    """Build a `rows`×m spectrogram image over the time window [t0,t1] from
    (timestamp, log-intensity-row) `scans`, mapped to their real TIME bin.

    `hold=True` (sample-and-hold): each scan FILLS the bins from its time until
    the next scan — a continuous waterfall where each band's height = the gap to
    the next measurement (honest: it's the last-known spectrum, no interpolation).
    `hold=False`: one thin row per scan, blank gaps — the bare data points.
    Empty bins are NaN (transparent). Returns (img, m) or (None, 0)."""
    if not scans or t1 <= t0:
        return None, 0
    m = len(scans[-1][1])
    rows_in = sorted(((t, y) for (t, y) in scans if len(y) == m and t0 <= t <= t1),
                     key=lambda s: s[0])
    if not rows_in:
        return None, 0
    # Vectorised (DESIGN §21 Tier-1): the old per-scan Python loop did a sliding
    # np.median AND a full m-wide row copy per scan — 60–70 ms at the 8000-scan cap,
    # re-run every 500 ms tick. Here the median is one strided pass and the row copy
    # is a single gather; only the cheap integer owner-fill stays a loop (it fixes the
    # last-scan-wins overwrite order exactly, so the image is byte-identical).
    n = len(rows_in)
    span = t1 - t0
    ts = np.fromiter((t for t, _ in rows_in), dtype="f8", count=n)
    Y = np.asarray([y for _, y in rows_in], dtype=np.float32)      # (n, m)
    img = np.full((rows, m), np.nan, np.float32)
    i0 = np.clip(((ts - t0) / span * rows).astype(np.int64), 0, rows - 1)
    if not hold:
        img[i0] = Y                                # one row per scan (last wins on dup)
        return img, m
    _K = 8          # half-window of neighbouring gaps for the LOCAL cadence
    t_next = np.empty(n, dtype="f8")
    t_next[-1] = t1
    if n > 1:
        t_next[:-1] = ts[1:]                       # hold until the next scan…
        diffs = np.diff(ts)
        # …but cap the hold at 3× the LOCAL scan cadence (a bigger gap = a real
        # outage → leave it blank). Cadence = median of the ±_K nearby gaps,
        # computed as one strided pass (edge-padded ≈ the old truncated window).
        win = np.lib.stride_tricks.sliding_window_view(
            np.pad(diffs, (_K, _K), mode="edge"), 2 * _K)          # (n, 2K)
        cad = np.median(win, axis=1)
        # interior windows are exact; the padded ≤2K edge scans used replication
        # instead of truncation — recompute just those exactly (cheap, keeps the
        # image byte-identical to the per-scan version).
        for j in [*range(min(_K, n)), *range(max(_K, n - _K), n)]:
            cad[j] = np.median(diffs[max(0, j - _K):min(diffs.size, j + _K)])
        t_next = np.minimum(t_next, ts + np.maximum(3.0 * cad, 1e-9))
    i1 = np.clip(((t_next - t0) / span * rows).astype(np.int64), i0 + 1, rows)
    owner = np.full(rows, -1, dtype=np.int64)
    for a, b, j in zip(i0.tolist(), i1.tolist(), range(n)):
        owner[a:b] = j                             # later scans overwrite (sample-hold)
    covered = owner >= 0
    img[covered] = Y[owner[covered]]               # one gather for the m-wide copy
    return img, m


def _levels_state(panel) -> "dict | None":
    """A waterfall's view_state: ``{"levels": [lo, hi]}`` while the user holds the
    colour range they dragged the colour bar to (log10 intensity), else None."""
    lv = panel._levels_user if panel._levels_locked else None
    if lv is None or len(lv) != 2:
        return None
    lo, hi = float(lv[0]), float(lv[1])
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
        return None
    return {"levels": [lo, hi]}


def _set_levels_state(panel, state) -> None:
    """Bring back a waterfall's colour range this bench kept (view_state): held as
    if the user had dragged the colour bar there, until a new slice fits it again."""
    lv = state.get("levels") if isinstance(state, dict) else None
    if (not isinstance(lv, list) or len(lv) != 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                       and math.isfinite(v) for v in lv) or lv[1] <= lv[0]):
        return
    panel._levels_user = (float(lv[0]), float(lv[1]))
    panel._levels_locked = True
    bar = panel._bar
    if bar is not None:
        bar.blockSignals(True)               # not a user's drag
        bar.setLevels(panel._levels_user)
        bar.blockSignals(False)
    panel._view_told = panel.view_state()


class WaterfallPanel(Panel):
    """A trace over time as a heatmap (spectrogram): x = swept axis, **y = time**,
    colour = log intensity. The Y range follows the shared timeline window, so
    sparse scans (e.g. a slow RGA sweep) show their real time gaps and record
    markers can overlay. Single-bind — one source per waterfall."""

    kind = "waterfall"
    accepts = frozenset({"trace"})
    single_bind = True

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget(
            axisItems={"left": pg.DateAxisItem(orientation="left")})  # Y = time
        self.plot.setLabel("bottom", "x")
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.img = pg.ImageItem()
        self.plot.addItem(self.img)
        cmap = _trace_colormap()
        if cmap is not None:
            self.img.setLookupTable(cmap.getLookupTable(0.0, 1.0, 256))
        self._bar = None
        # colour-range lock: auto-fit the levels per slice, but once the user drags
        # the colour bar, HONOUR their range instead of snapping back every tick.
        self._levels_locked = False
        self._levels_user = None
        try:
            self._bar = pg.ColorBarItem(colorMap=cmap)
            self._bar.setImageItem(self.img, insert_in=self.plot.getPlotItem())
            self._bar.sigLevelsChanged.connect(self._on_levels_changed)
        except Exception:
            self._bar = None
        lay.addWidget(self.plot)
        self._src_key = None
        self._scans: list = []            # (timestamp, log-intensity row), absolute time
        self._win = None                  # (t0,t1) Y window from the shared timeline
        self._rows = 400                  # vertical render resolution (time bins)
        self._hold = True                 # sample-and-hold (continuous) vs discrete scans
        self._x0, self._x1 = 0.0, 1.0
        self.markers = None
        self._marker_lines: dict = {}
        # re-window the markers when a parked view leaves their span (see
        # _MarkerRewindow; own timer — ChartFeed.reconcile syncs waterfalls directly)
        self._rewindow = _MarkerRewindow(self, self.plot.getViewBox(), axis=1)
        # tags closer in time than a label is tall fold into one "label +N"
        self._tag_labels = _TagLabels(self, self.plot.getViewBox(), axis=1,
                                      lines_fn=self._tag_line_items)
        self.on_add_tag = None                # callback(t): the app's tag dialog at t
        self.on_add_recording = None          # callback(t, visible): its recording dialog
        self._menu_t = None                   # data time (y) of the last right-click
        self._tag_menu = _TagMenuEntry(self, self.plot.getViewBox(), axis=1)
        _hint_held_tag_drags(self.plot.getViewBox())   # a drag on a locked tag says why

    def config_fields(self):
        return super().config_fields() + [
            ("hold", "Fill gaps (sample & hold)", "bool", self._hold, {}),
            ("rows", "Resolution (rows)", "int", self._rows, {"min": 64, "max": 2000}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if "hold" in values:
            self._hold = bool(values["hold"])
        if values.get("rows"):
            self._rows = max(64, int(values["rows"]))
        self._render()

    def set_display_name(self, name):
        super().set_display_name(name)
        self.plot.setTitle(name or None)

    def state(self):
        return {"rows": self._rows, "hold": self._hold}

    def set_state(self, st):
        if st.get("rows"):
            self._rows = max(64, int(st["rows"]))
        if "hold" in st:
            self._hold = bool(st["hold"])
        self.set_display_name(self.title)

    # -- markers (record regions / tags) on the time (Y) axis ----------------
    def attach_session(self, clock, markers):
        self.markers = markers
        markers.changed.connect(self._sync_markers)
        tag_lock().changed.connect(self._on_tag_lock)  # (un)locked: re-sync the drag
        self._sync_markers()

    def add_source(self, key, source):
        self._src_key = key
        self._scans = []

    def remove_source(self, key):
        if key == self._src_key:
            self._src_key = None
            self._scans = []
            self.img.clear()

    def _on_levels_changed(self):
        """The user dragged the colour bar → lock to their range (until a new slice
        via clear_history re-autos). Programmatic setLevels blocks this signal."""
        if self._bar is not None:
            self._levels_user = tuple(self._bar.levels())
            self._levels_locked = True
            self._view_may_have_changed()

    def view_state(self):
        return _levels_state(self)

    def set_view_state(self, state) -> None:
        _set_levels_state(self, state)

    def clear_history(self):
        self._scans = []                  # a fresh slice re-bins from scratch
        self._levels_locked = False       # a new slice deserves fresh auto-levels
        self.img.clear()
        self.plot.enableAutoRange()       # auto-fit the new slice ONCE; then the
        #                                   user's zoom/pan is respected (not forced)

    def set_window(self, t0, t1):
        win = (float(t0), float(t1))
        if win != self._win:
            self._win = win
            self._schedule_render()       # grow/scrub → Y follows the timeline window

    def zoom_time(self, t0, t1):
        self.plot.setYRange(t0, t1, padding=0.05)     # time is the Y axis here (m/z is X)

    def trim_to(self, x_min):
        self._scans = [(t, y) for (t, y) in self._scans if t >= x_min]

    def _schedule_render(self):
        """Coalesced render (leading + trailing edge, ≥500 ms apart): _render is
        O(ALL accumulated scans) — a full re-bin + image rebuild (~65 ms at 8000
        scans, bench) — and it used to run per arriving scan AND per 500 ms window
        tick AND per playback frame. One render per interval shows the same rows."""
        t = getattr(self, "_render_timer", None)
        if t is None:
            import time as _time
            t = self._render_timer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(500)
            t.timeout.connect(self._do_render)
            self._last_render = 0.0
            self._time_mod = _time
        if self._time_mod.monotonic() - self._last_render >= 0.5:
            self._do_render()
        elif not t.isActive():
            t.start()

    def _do_render(self):
        self._last_render = self._time_mod.monotonic()
        self._render()

    def flush_pending_draws(self) -> None:
        """A coalesced (trailing-edge) re-bin is pending → render it now."""
        t = getattr(self, "_render_timer", None)
        if t is not None and t.isActive():
            t.stop()
            self._do_render()
        self._tag_labels.flush()

    def feed(self, batch):
        # EVERY complete scan in the batch (a replay batch carries many) — not
        # just the last, else a parked slice shows only one row.
        added = False
        for r in batch:
            if r.key != self._src_key or not isinstance(r.value, Trace) or r.partial:
                continue
            tr = r.value
            self._scans.append(
                (float(r.t), np.log10(np.clip(tr.y, 1e-12, None)).astype(np.float32)))
            self._x0, self._x1 = float(tr.x[0]), float(tr.x[-1])
            lbl = _axis_text(tr.x_label, tr.x_unit)
            if getattr(self, "_xlabel", None) != lbl:    # setLabel relayouts the axis
                self._xlabel = lbl
                self.plot.setLabel("bottom", lbl)
            added = True
        if not added:
            return
        if len(self._scans) > 8000:                  # bound memory on long sessions
            self._scans = self._scans[-8000:]
        self._schedule_render()

    def _render(self):
        if not self._scans:
            return
        t0, t1 = self._win if self._win else (self._scans[0][0], self._scans[-1][0])
        if t1 <= t0:
            t1 = t0 + 1.0
        img, _m = _time_binned(self._scans, t0, t1, self._rows, hold=self._hold)
        if img is None:                              # no scan in the window → blank
            self.img.clear()
        else:
            if self._levels_locked and self._levels_user is not None:
                lo, hi = self._levels_user           # honour the user's colour range
            else:
                finite = img[np.isfinite(img)]
                lo = float(np.percentile(finite, 50)) if finite.size else 0.0
                hi = float(finite.max()) if finite.size else lo + 1.0
                if hi <= lo:
                    hi = lo + 1.0
            self.img.setImage(img.T, autoLevels=False, levels=[lo, hi])
            # place the image at its real time/x; the VIEW is the user's (auto-range
            # fits the slice once, then their zoom is kept) — never force it per tick.
            self.img.setRect(QRectF(self._x0, t0, self._x1 - self._x0, t1 - t0))
            if self._bar is not None and not self._levels_locked:
                self._bar.blockSignals(True)         # auto-set must not look like a user drag
                self._bar.setLevels((lo, hi))
                self._bar.blockSignals(False)
        # markers are at absolute time on the Y axis (independent of the image) — they
        # update on markers.changed, NOT every data tick, so a drag isn't fought.

    def _sync_markers(self):
        """Draw markers as HORIZONTAL lines / a shaded region on the time (Y)
        axis — so a recording span or a tag shows where it sits in the scans."""
        if self.markers is None:
            return
        cap = 20 if self.live_follow else 150      # small while live (see Panel.live_follow)
        current = _budget_markers(self.markers.visible(), self.plot, axis=1, cap=cap)
        for mid in list(self._marker_lines):
            if mid not in current:
                self.plot.removeItem(self._marker_lines.pop(mid))
        for mid, m in current.items():
            item = self._marker_lines.get(mid)
            if m.kind == RECORDING and m.t_end is not None:
                if not isinstance(item, pg.LinearRegionItem):
                    if item is not None:
                        self.plot.removeItem(item)
                    item = _TagRegion(
                        orientation="horizontal", movable=False,  # _apply_tag_lock
                        brush=pg.mkBrush(m.color[0], m.color[1], m.color[2], 40)
                        if isinstance(m.color, (tuple, list)) else pg.mkBrush(77, 171, 247, 40))
                    item.setZValue(10)
                    item.sigRegionChangeFinished.connect(
                        lambda _=None, mid=mid: self._on_region_drag(mid))
                    # ignoreBounds: annotation, not data — keep it out of "A"
                    # auto-range (else a far recording forces the time axis open).
                    self.plot.addItem(item, ignoreBounds=True)
                    self._marker_lines[mid] = item
                _apply_tag_lock(item, m)               # drag to retime, when unlocked
                if item.getRegion() != (m.t, m.t_end):     # don't fight a live drag
                    item.blockSignals(True)
                    item.setRegion((m.t, m.t_end))
                    item.blockSignals(False)
            else:
                if not isinstance(item, pg.InfiniteLine):
                    if item is not None:
                        self.plot.removeItem(item)
                    item = _tag_line(m.t, 0, False,   # _apply_tag_lock below
                                     m.color, m.label or "",
                                     alpha=_TAG_PEN_ALPHA_ON_IMAGE)
                    item.setZValue(11)            # over the opaque heatmap (_TAG_LINE_Z)
                    item.sigPositionChangeFinished.connect(
                        lambda _=None, mid=mid: self._on_marker_drag(mid))
                    self.plot.addItem(item, ignoreBounds=True)   # annotation, not data
                    self._marker_lines[mid] = item
                _apply_tag_lock(item, m)          # drag to retime the tag, when unlocked
                if abs(item.value() - m.t) > 1e-9:
                    item.blockSignals(True)
                    item.setPos(m.t)
                    item.blockSignals(False)
                item.label.set_base(m.label or "")    # an edited label lands in place
                _recolor_line(item, m.color)      # an edited colour lands in place
        self._rewindow.mark()                     # the span these were windowed to
        self._tag_labels.layout()                 # fold labels that would overlap

    def _tag_line_items(self) -> list:
        """The materialized tag LINES (not recording regions), for _TagLabels."""
        return [it for it in self._marker_lines.values()
                if isinstance(it, pg.InfiniteLine)]

    def _on_marker_drag(self, mid):
        item = self._marker_lines.get(mid)
        if item is not None and self.markers is not None:
            if _drag_refused(self, mid):
                return
            self.markers.move(mid, float(item.value()))   # Y value IS the absolute time

    def _on_region_drag(self, mid):
        item = self._marker_lines.get(mid)
        if item is None or self.markers is None:
            return
        if _drag_refused(self, mid):
            return
        a, b = item.getRegion()
        self.markers.update(mid, t=min(a, b), t_end=max(a, b))


class SpectrumWaterfallPanel(Panel, _LegendPanel):
    """Spectrum stacked over a waterfall, **sharing one m/z axis**. The live
    line and the spectrogram of past scans line up column-for-column, so a peak
    in the spectrum sits directly above its streak in the waterfall. Single-bind
    (one trace source feeds both)."""

    kind = "specwf"
    accepts = frozenset({"trace"})
    single_bind = True

    _AXIS_W = 74        # equal left-axis width → the two ViewBoxes align in x
    #                     (wide enough for the waterfall's time labels)

    def export_item(self):
        # both stacked plots + the colour bar export as ONE figure (the layout item)
        return self.glw.ci

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.glw = pg.GraphicsLayoutWidget()
        lay.addWidget(self.glw)
        self._logy = True

        # -- spectrum (top) --------------------------------------------------
        self.p_spec = self.glw.addPlot(
            row=0, col=0, axisItems={"left": _LogAxis(orientation="left")})
        self.p_spec.showGrid(x=True, y=True, alpha=0.25)
        self.p_spec.setLabel("left", "Intensity")
        self.p_spec.setLogMode(x=False, y=self._logy)
        self.p_spec.getAxis("left").setWidth(self._AXIS_W)
        self.p_spec.getAxis("left").on_width_needed = self._axis_width_needed
        self._axis_w = self._AXIS_W         # both left axes' width now
        self._axis_w_due: int | None = None  # a width to apply after this paint
        self.p_spec.getAxis("bottom").setStyle(showValues=False)   # m/z shown below
        self.p_spec.getAxis("bottom").enableAutoSIPrefix(False)
        self.p_spec.enableAutoRange(x=False, y=True)
        self.p_spec.getViewBox().setAutoVisible(y=True)
        self.p_spec.setClipToView(True)
        self._legend = add_legend(self.p_spec)  # its place: the arrangement (§8.5.3)

        # -- waterfall (bottom) — Y = time -----------------------------------
        self.p_wf = self.glw.addPlot(
            row=1, col=0, axisItems={"left": pg.DateAxisItem(orientation="left")})
        self.p_wf.setLabel("bottom", "m/z")
        self.p_wf.getAxis("left").setWidth(self._AXIS_W)
        self.p_wf.getAxis("bottom").enableAutoSIPrefix(False)
        self.img = pg.ImageItem()
        self.p_wf.addItem(self.img)
        cmap = _trace_colormap()
        if cmap is not None:
            self.img.setLookupTable(cmap.getLookupTable(0.0, 1.0, 256))
        self._levels_locked = False         # honour a user-dragged colour range (see WaterfallPanel)
        self._levels_user = None
        try:
            self._bar = pg.ColorBarItem(colorMap=cmap)
            self._bar.setImageItem(self.img)
            self.glw.addItem(self._bar, row=1, col=1)   # own column → x stays aligned
            self._bar.sigLevelsChanged.connect(self._on_levels_changed)
        except Exception:
            self._bar = None

        self.p_wf.setXLink(self.p_spec)                 # one shared m/z axis
        self.glw.ci.layout.setRowStretchFactor(0, 1)    # spectrum ~⅓
        self.glw.ci.layout.setRowStretchFactor(1, 2)    # waterfall ~⅔

        self._curves: dict = {}            # key -> live spectrum curve (for cursors)
        self._prev_curve = None            # previous completed scan (dim ghost)
        self._cursor_lines: dict = {}
        self.on_cursor_move = None          # set by the Dashboard
        self._src_key = None
        self._scans: list = []             # (timestamp, log-intensity row), absolute time
        self._win = None                   # (t0,t1) Y window from the shared timeline
        self._rows = 400                   # vertical render resolution (time bins)
        self._hold = True                  # sample-and-hold (continuous) vs discrete
        self._x0, self._x1, self._xr = 0.0, 1.0, None
        self.markers = None
        self._marker_lines: dict = {}
        # re-window the markers when a parked view leaves their span (see
        # _MarkerRewindow; own timer — ChartFeed.reconcile syncs waterfalls directly)
        self._rewindow = _MarkerRewindow(self, self.p_wf.getViewBox(), axis=1)
        # tags closer in time than a label is tall fold into one "label +N"
        self._tag_labels = _TagLabels(self, self.p_wf.getViewBox(), axis=1,
                                      lines_fn=self._tag_line_items)
        self.on_add_tag = None                # callback(t): the app's tag dialog at t
        self.on_add_recording = None          # callback(t, visible): its recording dialog
        self._menu_t = None                   # data time (y) of the last right-click
        self._tag_menu = _TagMenuEntry(self, self.p_wf.getViewBox(), axis=1)
        _hint_held_tag_drags(self.p_wf.getViewBox())   # a drag on a locked tag says why

    # -- configuration -------------------------------------------------------
    def config_fields(self):
        return super().config_fields() + [
            ("logy", "Logarithmic Y (spectrum)", "bool", self._logy, {}),
            ("hold", "Fill gaps (sample & hold)", "bool", self._hold, {}),
            ("rows", "Waterfall resolution (rows)", "int", self._rows,
             {"min": 64, "max": 2000}),
        ]

    def _axis_width_needed(self, need: float) -> None:
        """The spectrum's log labels need ``need`` px of axis: both left axes take
        that width (the two ViewBoxes stay aligned in x), never under _AXIS_W, and
        narrow again only by more than 10 px (pyqtgraph's own hysteresis), so a
        deep zoom or a large font never leaves the spectrum without Y labels.
        Applied after the paint that asks: the layout must not change inside it."""
        want = max(self._AXIS_W, math.ceil(need))
        if want > self._axis_w or want < self._axis_w - 10:
            if self._axis_w_due is None:
                QTimer.singleShot(0, self, self._apply_axis_width)
            self._axis_w_due = want

    def _apply_axis_width(self) -> None:
        want, self._axis_w_due = self._axis_w_due, None
        if want is None or want == self._axis_w:
            return
        self._axis_w = want
        self.p_spec.getAxis("left").setWidth(want)
        self.p_wf.getAxis("left").setWidth(want)

    def apply_config(self, values):
        super().apply_config(values)
        if "logy" in values:
            self._logy = bool(values["logy"])
            self.p_spec.setLogMode(x=False, y=self._logy)
            if not self._logy:                 # linear labels are pyqtgraph's own
                self._axis_w_due = self._AXIS_W
                self._apply_axis_width()
        if "hold" in values:
            self._hold = bool(values["hold"])
        if values.get("rows"):
            self._rows = max(64, int(values["rows"]))
        self._render_wf()

    def set_display_name(self, name):
        super().set_display_name(name)
        self.p_spec.setTitle(name or None)

    def state(self):
        return {"logy": self._logy, "rows": self._rows, "hold": self._hold}

    def set_state(self, st):
        self.apply_config({"logy": st.get("logy", True)})
        if st.get("rows"):
            self._rows = max(64, int(st["rows"]))
        if "hold" in st:
            self._hold = bool(st["hold"])
        self.set_display_name(self.title)

    # -- markers (record regions / tags) on the waterfall time (Y) axis -------
    def attach_session(self, clock, markers):
        self.markers = markers
        markers.changed.connect(self._sync_markers)
        tag_lock().changed.connect(self._on_tag_lock)  # (un)locked: re-sync the drag
        self._sync_markers()

    # -- data ----------------------------------------------------------------
    def add_source(self, key, source):
        if self._src_key is not None:        # single-bind
            return
        self._src_key = key
        self._prev_curve = self.p_spec.plot(
            [], [], pen=pg.mkPen((120, 130, 145), width=1.0), name="previous")
        self._curves[key] = self.p_spec.plot(
            [], [], pen=pg.mkPen(color_for(key), width=1.5),
            name=getattr(source, 'label', source.name))
        self._scans = []

    def recolor_source(self, key):
        curve = self._curves.get(key)
        if curve is not None:
            curve.setPen(pg.mkPen(color_for(key), width=1.5))
            _repaint_legend(getattr(self.p_spec, "legend", None))

    def rename_source(self, key, source):
        curve = self._curves.get(key)
        if curve is not None:
            _rename_curve(getattr(self.p_spec, "legend", None), curve, source)

    def remove_source(self, key):
        if key != self._src_key:
            return
        for curve in (self._curves.pop(key, None), self._prev_curve):
            if curve is not None:
                self.p_spec.removeItem(curve)
        self._prev_curve = None
        self._src_key = None
        self.img.clear()
        self._scans = []

    def _on_levels_changed(self):
        if self._bar is not None:
            self._levels_user = tuple(self._bar.levels())
            self._levels_locked = True
            self._view_may_have_changed()

    def view_state(self):
        return _levels_state(self)

    def set_view_state(self, state) -> None:
        _set_levels_state(self, state)

    def clear_history(self):
        self._scans = []                  # a fresh slice re-bins from scratch
        self._levels_locked = False       # a new slice deserves fresh auto-levels
        self.img.clear()
        self.p_wf.enableAutoRange(y=True)  # auto-fit the slice's time span ONCE; the
        #                                    user's zoom is then kept (X is m/z-linked)
        if self._prev_curve is not None:
            self._prev_curve.setData([], [])
        for c in self._curves.values():
            c.setData([], [])

    def set_window(self, t0, t1):
        win = (float(t0), float(t1))
        if win != self._win:
            self._win = win
            self._schedule_render_wf()

    def zoom_time(self, t0, t1):
        # time is the waterfall's Y axis; X (m/z) is shared/linked with the spectrum
        # and must be left alone, so frame only the waterfall subplot's Y.
        self.p_wf.setYRange(t0, t1, padding=0.05)

    def trim_to(self, x_min):
        self._scans = [(t, y) for (t, y) in self._scans if t >= x_min]

    def _schedule_render_wf(self):
        """Coalesced waterfall render — same leading+trailing ≥500 ms throttle as
        WaterfallPanel._schedule_render (O(all scans) re-bin per call)."""
        t = getattr(self, "_render_timer", None)
        if t is None:
            import time as _time
            t = self._render_timer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(500)
            t.timeout.connect(self._do_render_wf)
            self._last_render = 0.0
            self._time_mod = _time
        if self._time_mod.monotonic() - self._last_render >= 0.5:
            self._do_render_wf()
        elif not t.isActive():
            t.start()

    def _do_render_wf(self):
        self._last_render = self._time_mod.monotonic()
        self._render_wf()

    def flush_pending_draws(self) -> None:
        """A coalesced (trailing-edge) waterfall re-bin is pending → render it now."""
        t = getattr(self, "_render_timer", None)
        if t is not None and t.isActive():
            t.stop()
            self._do_render_wf()
        self._tag_labels.flush()

    def feed(self, batch):
        show = None
        completes = []
        for r in batch:
            if r.key == self._src_key and isinstance(r.value, Trace):
                show = r.value
                if not r.partial:
                    completes.append((float(r.t), r.value))   # (time, scan), replay-safe
        if show is None or self._src_key not in self._curves:
            return
        # spectrum — current run (bright), log-safe
        y = np.where(show.y > 0, show.y, np.nan)
        self._curves[self._src_key].setData(show.x, y, connect="finite")
        lbls = (_axis_text(show.y_label, show.y_unit),
                _axis_text(show.x_label, show.x_unit))
        if getattr(self, "_axis_labels", None) != lbls:  # setLabel relayouts the axes
            self._axis_labels = lbls
            self.p_spec.setLabel("left", lbls[0])
            self.p_wf.setLabel("bottom", lbls[1])
        lo = show.x_lo if show.x_lo is not None else float(show.x[0])
        hi = show.x_hi if show.x_hi is not None else float(show.x[-1])
        if hi > lo and self._xr != (lo, hi):
            self.p_spec.setXRange(lo, hi, padding=0)    # waterfall follows via XLink
            self._xr = (lo, hi)
        if not completes:
            return
        # completed scans → dim ghost (last) + one waterfall row per scan, at its time
        last = completes[-1][1]
        cy = np.where(last.y > 0, last.y, np.nan)
        if self._prev_curve is not None:
            self._prev_curve.setData(last.x, cy, connect="finite")
        self._x0, self._x1 = lo, hi
        for t, cscan in completes:
            self._scans.append(
                (t, np.log10(np.clip(cscan.y, 1e-12, None)).astype(np.float32)))
        if len(self._scans) > 8000:
            self._scans = self._scans[-8000:]
        self._schedule_render_wf()

    def _render_wf(self):
        if not self._scans:
            return
        t0, t1 = self._win if self._win else (self._scans[0][0], self._scans[-1][0])
        if t1 <= t0:
            t1 = t0 + 1.0
        img, _m = _time_binned(self._scans, t0, t1, self._rows, hold=self._hold)
        if img is None:
            self.img.clear()
        else:
            if self._levels_locked and self._levels_user is not None:
                loL, hiL = self._levels_user            # honour the user's colour range
            else:
                finite = img[np.isfinite(img)]
                loL = float(np.percentile(finite, 50)) if finite.size else 0.0
                hiL = float(finite.max()) if finite.size else loL + 1.0
                if hiL <= loL:
                    hiL = loL + 1.0
            self.img.setImage(img.T, autoLevels=False, levels=[loL, hiL])
            self.img.setRect(QRectF(self._x0, t0, self._x1 - self._x0, t1 - t0))
            if self._bar is not None and not self._levels_locked:
                self._bar.blockSignals(True)
                self._bar.setLevels((loL, hiL))
                self._bar.blockSignals(False)
        # markers update on markers.changed (Y = absolute time), not every data tick

    def _sync_markers(self):
        """Record spans / tags as horizontal lines or a shaded band on the time
        (Y) axis of the waterfall."""
        if self.markers is None:
            return
        cap = 20 if self.live_follow else 150      # small while live (see Panel.live_follow)
        current = _budget_markers(self.markers.visible(), self.p_wf, axis=1, cap=cap)
        for mid in list(self._marker_lines):
            if mid not in current:
                self.p_wf.removeItem(self._marker_lines.pop(mid))
        for mid, m in current.items():
            item = self._marker_lines.get(mid)
            if m.kind == RECORDING and m.t_end is not None:
                if not isinstance(item, pg.LinearRegionItem):
                    if item is not None:
                        self.p_wf.removeItem(item)
                    br = (m.color if isinstance(m.color, (tuple, list))
                          else (77, 171, 247))
                    item = _TagRegion(
                        orientation="horizontal", movable=False,  # _apply_tag_lock
                        brush=pg.mkBrush(br[0], br[1], br[2], 40))
                    item.setZValue(10)
                    item.sigRegionChangeFinished.connect(
                        lambda _=None, mid=mid: self._on_region_drag(mid))
                    # ignoreBounds: annotation, not data — keep it out of "A"
                    # auto-range (else a far recording forces the time axis open).
                    self.p_wf.addItem(item, ignoreBounds=True)
                    self._marker_lines[mid] = item
                _apply_tag_lock(item, m)               # drag to retime, when unlocked
                if item.getRegion() != (m.t, m.t_end):     # don't fight a live drag
                    item.blockSignals(True)
                    item.setRegion((m.t, m.t_end))
                    item.blockSignals(False)
            else:
                if not isinstance(item, pg.InfiniteLine):
                    if item is not None:
                        self.p_wf.removeItem(item)
                    item = _tag_line(m.t, 0, False,   # _apply_tag_lock below
                                     m.color, m.label or "",
                                     alpha=_TAG_PEN_ALPHA_ON_IMAGE)
                    item.setZValue(11)            # over the opaque heatmap (_TAG_LINE_Z)
                    item.sigPositionChangeFinished.connect(
                        lambda _=None, mid=mid: self._on_marker_drag(mid))
                    self.p_wf.addItem(item, ignoreBounds=True)    # annotation, not data
                    self._marker_lines[mid] = item
                _apply_tag_lock(item, m)          # drag to retime the tag, when unlocked
                if abs(item.value() - m.t) > 1e-9:
                    item.blockSignals(True)
                    item.setPos(m.t)
                    item.blockSignals(False)
                item.label.set_base(m.label or "")    # an edited label lands in place
                _recolor_line(item, m.color)      # an edited colour lands in place
        self._rewindow.mark()                     # the span these were windowed to
        self._tag_labels.layout()                 # fold labels that would overlap

    def _tag_line_items(self) -> list:
        """The materialized tag LINES (not recording regions), for _TagLabels."""
        return [it for it in self._marker_lines.values()
                if isinstance(it, pg.InfiniteLine)]

    def _on_marker_drag(self, mid):
        item = self._marker_lines.get(mid)
        if item is not None and self.markers is not None:
            if _drag_refused(self, mid):
                return
            self.markers.move(mid, float(item.value()))

    def _on_region_drag(self, mid):
        item = self._marker_lines.get(mid)
        if item is None or self.markers is None:
            return
        if _drag_refused(self, mid):
            return
        a, b = item.getRegion()
        self.markers.update(mid, t=min(a, b), t_end=max(a, b))

    # -- trend cursors (mirrors SpectrumPanel, on the spectrum subplot) ------
    def set_cursors(self, cursors):
        current = {c[0]: c for c in cursors}
        for cid in list(self._cursor_lines):
            if cid not in current:
                self.p_spec.removeItem(self._cursor_lines.pop(cid))
        for cid, (name, mz, value, color) in {c[0]: c[1:] for c in cursors}.items():
            label = f"{name}: {fmt(value)}"
            line = self._cursor_lines.get(cid)
            if line is None:
                line = pg.InfiniteLine(
                    pos=mz, angle=90, movable=True,
                    pen=pg.mkPen(color, width=1, style=Qt.DashLine), label=label,
                    labelOpts={"position": 0.96, "color": color,
                               "fill": (10, 14, 19, 180)})
                line.sigPositionChangeFinished.connect(
                    lambda _=None, cid=cid: self._on_cursor_drag(cid))
                self.p_spec.addItem(line)
                self._cursor_lines[cid] = line
            else:
                if abs(line.value() - mz) > 1e-6:
                    line.blockSignals(True)
                    line.setValue(mz)
                    line.blockSignals(False)
                try:
                    if line.label.format != label:  # skip the no-op relayout
                        line.label.setFormat(label)
                except Exception:
                    pass

    def _on_cursor_drag(self, cid):
        line = self._cursor_lines.get(cid)
        if line is not None and self.on_cursor_move is not None:
            self.on_cursor_move(cid, float(line.value()))


# --------------------------------------------------------------------------- #
#  Image display — a virtual SINK for an "image" source (e.g. a camera)
# --------------------------------------------------------------------------- #
class VideoView(QWidget):
    """Paints the latest QImage, scaled to fit while keeping aspect ratio.

    Exposes ``content_rect()`` (the on-screen frame rectangle) and the source
    image size so an overlay can map widget coordinates to image pixels — the
    foundation the CV ROI editor builds on.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img: QImage | None = None
        self._overlays: list = []     # (text, roi, color, ok) — detector regions
        self._placeholder_text = "no video — route a camera here"
        self._zoom = 1.0              # 1 = aspect-fit; wheel zooms, drag pans
        self._pan = [0.0, 0.0]        # px offset from the centered position
        self._drag_at = None
        self.setMinimumSize(160, 120)
        self.setToolTip("wheel: zoom · drag: pan · double-click: reset")

    def set_placeholder(self, text: str) -> None:
        self._placeholder_text = text
        self.update()

    def set_image(self, img) -> None:
        # keep zoom/pan across frames (zooming INTO a live feed is the point);
        # reset only when the source geometry changes (new camera/format)
        if (img is not None and self._img is not None
                and not img.isNull() and not self._img.isNull()
                and img.size() != self._img.size()):
            self._zoom, self._pan = 1.0, [0.0, 0.0]
        self._img = img
        self.update()

    def set_overlays(self, overlays) -> None:
        self._overlays = overlays
        self.update()

    def image_size(self):
        if self._img is None or self._img.isNull():
            return None
        return self._img.width(), self._img.height()

    def _roi_to_widget(self, roi) -> QRect:
        cr = self.content_rect()
        sz = self.image_size()
        if sz is None:
            return QRect()
        iw, ih = sz
        x, y, w, h = roi
        sx, sy = cr.width() / iw, cr.height() / ih
        return QRect(int(cr.x() + x * sx), int(cr.y() + y * sy),
                     int(w * sx), int(h * sy))

    def content_rect(self) -> QRect:
        """The rectangle the image currently occupies: aspect-fit × zoom, panned
        and edge-clamped. Overlay/ROI mapping goes through here, so detector
        boxes track zoom automatically."""
        if self._img is None or self._img.isNull():
            return self.rect()
        iw, ih = self._img.width(), self._img.height()
        if iw == 0 or ih == 0:
            return self.rect()
        scale = min(self.width() / iw, self.height() / ih) * self._zoom
        w, h = int(iw * scale), int(ih * scale)
        x = self._clamped(self._pan[0], self.width(), w)
        y = self._clamped(self._pan[1], self.height(), h)
        return QRect(int(x), int(y), w, h)

    @staticmethod
    def _clamped(pan: float, view: int, content: int) -> float:
        if content <= view:
            return (view - content) / 2          # smaller than the view → centered
        return max(view - content, min(0.0, (view - content) / 2 + pan))

    def set_zoom(self, zoom: float, anchor=None) -> None:
        """Zoom about `anchor` (widget coords; default: center) — the image point
        under the anchor stays put. zoom is clamped to [1, 16]; 1 recenters."""
        zoom = max(1.0, min(16.0, float(zoom)))
        if self._img is None or self._img.isNull() or zoom == self._zoom:
            self._zoom = zoom
            if zoom == 1.0:
                self._pan = [0.0, 0.0]
            self.update()
            return
        r0 = self.content_rect()
        ax = self.width() / 2 if anchor is None else anchor.x()
        ay = self.height() / 2 if anchor is None else anchor.y()
        fx = (ax - r0.x()) / max(1, r0.width())      # image fraction under anchor
        fy = (ay - r0.y()) / max(1, r0.height())
        self._zoom = zoom
        iw, ih = self._img.width(), self._img.height()
        scale = min(self.width() / iw, self.height() / ih) * zoom
        w, h = iw * scale, ih * scale
        # solve pan so the anchored image point stays under the cursor
        self._pan[0] = (ax - fx * w) - (self.width() - w) / 2
        self._pan[1] = (ay - fy * h) - (self.height() - h) / 2
        if zoom == 1.0:
            self._pan = [0.0, 0.0]
        self.update()

    def wheelEvent(self, ev):  # noqa: N802
        if self._img is None or self._img.isNull():
            return
        steps = ev.angleDelta().y() / 120.0
        self.set_zoom(self._zoom * (1.25 ** steps), anchor=ev.position())
        ev.accept()

    def mousePressEvent(self, ev):  # noqa: N802
        if ev.button() == Qt.LeftButton and self._zoom > 1.0:
            self._drag_at = ev.position()
            self.setCursor(Qt.ClosedHandCursor)
        else:
            super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):  # noqa: N802
        if self._drag_at is not None:
            d = ev.position() - self._drag_at
            self._drag_at = ev.position()
            self._pan[0] += d.x()
            self._pan[1] += d.y()
            self.update()
        else:
            super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):  # noqa: N802
        if self._drag_at is not None:
            self._drag_at = None
            self.setCursor(Qt.ArrowCursor)
        else:
            super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):  # noqa: N802
        self.set_zoom(1.0)
        ev.accept()

    def paintEvent(self, _ev):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0b0e13"))
        if self._img is None or self._img.isNull():
            p.setPen(QColor("#5b6b7f"))
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder_text)
            return
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(self.content_rect(), self._img)
        if self._zoom > 1.001:                       # discoverable zoom state
            txt = f"×{self._zoom:.1f}"
            p.fillRect(QRect(6, self.height() - 22, 
                             p.fontMetrics().horizontalAdvance(txt) + 10, 16),
                       QColor(20, 26, 34, 200))
            p.setPen(QColor("#cdd6e0"))
            p.drawText(11, self.height() - 10, txt)
        for text, roi, color, ok in self._overlays:
            r = self._roi_to_widget(roi)
            col = QColor(color)
            pen = QPen(col)
            pen.setWidth(2)
            if not ok:
                pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.drawRect(r)
            tw = p.fontMetrics().horizontalAdvance(text) + 8
            p.fillRect(QRect(r.x(), r.y() - 16, tw, 15),
                       col if ok else QColor("#3a2f24"))
            p.setPen(QColor("#0b0e13") if ok else QColor("#caa472"))
            p.drawText(r.x() + 4, r.y() - 4, text)


class ImagePanel(Panel):
    """A single-bind display sink: shows the frames of one routed image source."""

    kind = "image"
    accepts = frozenset({"image"})
    single_bind = True

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.view = VideoView()
        lay.addWidget(self.view)
        self._src_key = None
        self._last_img = None              # the frame shown (the detector dialog)
        # the CV runner's view of it: FrameRef(img, t, seq, mono, interval), one
        # attribute store per new frame so the runner thread never sees it torn
        self._last_frame = None
        self._frame_seq = 0                # frames fed so far (never reset)
        self._frame_iv = None              # smoothed frame interval (s); None: unknown
        self.on_snapshot = None            # fn(source_key) — the Dashboard wires
        #                                    the app's snapshot service (§9)
        self._snap_btn = QToolButton(self.view)
        self._snap_btn.setText("📷")
        self._snap_btn.setToolTip("Take a photo of this camera (into the "
                                  "project's media/ + a timeline tag)")
        self._snap_btn.setCursor(Qt.PointingHandCursor)
        self._snap_btn.setStyleSheet(
            "QToolButton{background:rgba(20,26,34,190);border:1px solid #3a4250;"
            "border-radius:5px;color:#cdd6e0;font-size:14px;padding:2px 7px;}"
            "QToolButton:hover{background:rgba(46,57,74,230);}")
        self._snap_btn.move(6, 6)          # fixed top-left corner (gear owns top-right)
        self._snap_btn.raise_()
        self._snap_btn.setVisible(False)   # only when a camera is routed
        self._snap_btn.clicked.connect(self._snap)

    def _snap(self):
        if self.on_snapshot is not None and self._src_key:
            self.on_snapshot(self._src_key)

    def add_source(self, key, source):
        self._src_key = key
        self._snap_btn.setVisible(True)
        self._snap_btn.raise_()

    def remove_source(self, key):
        if key == self._src_key:
            self._src_key = None
            self._last_img = None
            self._last_frame = None        # the CV runner sees the camera gone
            self._frame_iv = None          # the next camera's rate is its own
            self.view.set_image(None)
            self._snap_btn.setVisible(False)

    def feed(self, batch):
        """Show the batch's newest frame of the bound source. A non-image value
        (an offline camera's NaN gap) is not a frame: the last one stays, and its
        age is what the CV runner judges staleness by."""
        img = t = None
        for r in batch:
            if r.key == self._src_key and isinstance(r.value, QImage):
                img, t = r.value, r.t
        if img is not None:
            mono = time.monotonic()
            prev = self._last_frame
            if prev is not None:
                dt = mono - prev.mono
                self._frame_iv = (dt if self._frame_iv is None
                                  else 0.8 * self._frame_iv + 0.2 * dt)
            self._frame_seq += 1
            self._last_img = img
            self._last_frame = FrameRef(img, t, self._frame_seq, mono, self._frame_iv)
            self.view.set_image(img)


# --------------------------------------------------------------------------- #
#  Input panels — virtual SOURCES (emit a value; routed to sinks via the dock)
# --------------------------------------------------------------------------- #
class InputPanel(Panel):
    is_input = True
    source_dtype = "float"
    # `emitted` is inherited from the Widget contract (declared once there).

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(10, 8, 10, 8)
        self._lay.setSpacing(8)
        self._build_body()
        self._lay.addStretch(1)

    def _build_body(self) -> None: ...
    def current_value(self):
        return None


class SliderPanel(InputPanel):
    kind = "slider"
    source_dtype = "float"

    def _build_body(self):
        self._min, self._max, self._unit = 0.0, 1.0, ""
        self._step = 0.001               # value increment per slider tick
        self._name = QLabel("")          # shows the configured display name
        self._name.setStyleSheet("font-weight:600; color:#cdd6e0;")
        self._name.setVisible(False)
        self._lay.addWidget(self._name)
        row = QHBoxLayout()
        self._slider = QSlider(Qt.Horizontal)
        self._slider.valueChanged.connect(self._on_slide)
        self._val = QLabel("—")
        self._val.setStyleSheet("font-family:monospace; font-size:14px;")
        self._val.setMinimumWidth(96)
        row.addWidget(self._slider, 1)
        row.addWidget(self._val)
        host = QWidget()
        host.setLayout(row)
        self._lay.addWidget(host)
        self._reconfigure()

    def set_display_name(self, name):
        super().set_display_name(name)
        self._name.setText(name or "")
        self._name.setVisible(bool(name))

    def config_fields(self):
        return super().config_fields() + [
            ("min", "Minimum", "float", self._min, {}),
            ("max", "Maximum", "float", self._max, {}),
            ("step", "Step", "float", self._step, {}),
            ("unit", "Unit", "text", self._unit, {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if "min" in values:
            self._min = float(values["min"])
        if "max" in values:
            self._max = float(values["max"])
        if values.get("step"):
            self._step = abs(float(values["step"])) or self._step
        if "unit" in values:
            self._unit = values["unit"]
        self._reconfigure()

    def _ticks(self):
        if not self._step:
            return 1000
        return max(1, int(round(abs(self._max - self._min) / self._step)))

    def _reconfigure(self):
        """Map [min, max] onto integer slider ticks of size `step`, preserving
        the current value across the change."""
        cur = self.current_value()
        span = self._max - self._min
        ticks = self._ticks()
        self._slider.blockSignals(True)
        self._slider.setRange(0, ticks)
        frac = (cur - self._min) / span if span else 0.0
        self._slider.setValue(int(round(min(1.0, max(0.0, frac)) * ticks)))
        self._slider.blockSignals(False)
        self._val.setText(fmt(self.current_value(), self._unit))

    def set_range(self, lo, hi, unit):
        # A device sink offers its range when a slider is first bound to it — but
        # only adopt it for a *pristine* (never-configured) slider. A user-set or
        # restored range must survive device rebinds (e.g. on session restore the
        # route re-applies once the device comes back online).
        if not self._is_pristine():
            return
        self._min, self._max, self._unit = lo, hi, unit
        self._step = (hi - lo) / 1000.0 or self._step
        self._reconfigure()

    def _is_pristine(self) -> bool:
        return (self._min == 0.0 and self._max == 1.0
                and abs(self._step - 0.001) < 1e-12 and not self._unit)

    def current_value(self):
        if self._slider.maximum() <= 0:
            return self._min
        return self._min + self._slider.value() * self._step

    def state(self):
        return {"pos": self._slider.value(), "min": self._min, "max": self._max,
                "step": self._step, "unit": self._unit}

    def set_state(self, state):
        # Restore silently: emitting here would push a value computed with the
        # not-yet-set range into the data plane. The route re-sync does not
        # propagate it either: a restore never writes a routed device sink; the
        # next user change does.
        self._min = float(state.get("min", self._min))
        self._max = float(state.get("max", self._max))
        self._step = float(state.get("step", self._step)) or self._step
        self._unit = state.get("unit", self._unit)
        self._slider.blockSignals(True)
        self._slider.setRange(0, self._ticks())
        self._slider.setValue(int(state.get("pos", 0)))
        self._slider.blockSignals(False)
        self._val.setText(fmt(self.current_value(), self._unit))

    def _on_slide(self, _v):
        val = self.current_value()
        self._val.setText(fmt(val, self._unit))
        self.emitted.emit(val)


class ButtonPanel(InputPanel):
    kind = "button"
    source_dtype = "action"

    def _build_body(self):
        self._btn = QPushButton("Trigger")
        self._btn.setMinimumHeight(40)
        self._btn.clicked.connect(lambda: self.emitted.emit(None))
        self._lay.addWidget(self._btn)

    def config_fields(self):
        return super().config_fields() + [
            ("label", "Button label", "text", self._btn.text(), {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if values.get("label"):
            self._btn.setText(values["label"])

    def state(self):
        return {"label": self._btn.text()}

    def set_state(self, state):
        if state.get("label"):
            self._btn.setText(state["label"])


class TogglePanel(InputPanel):
    kind = "toggle"
    source_dtype = "bool"

    def _build_body(self):
        self._chk = QCheckBox("On")
        self._chk.toggled.connect(lambda on: self.emitted.emit(on))
        self._lay.addWidget(self._chk)

    def config_fields(self):
        return super().config_fields() + [
            ("label", "Toggle label", "text", self._chk.text(), {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        if "label" in values:
            self._chk.setText(values["label"])

    def current_value(self):
        return self._chk.isChecked()

    def state(self):
        return {"on": self._chk.isChecked(), "label": self._chk.text()}

    def set_state(self, state):
        if "label" in state:
            self._chk.setText(state["label"])
        self._chk.blockSignals(True)
        self._chk.setChecked(bool(state.get("on", False)))
        self._chk.blockSignals(False)


class _VerticalAxis(pg.AxisItem):
    """Bottom axis that draws its tick labels vertically — for category names
    (gas labels) that would otherwise collide horizontally."""

    HEIGHT, MAX_HEIGHT = 78, 120          # px; the taller one only for names that need it

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setHeight(self.HEIGHT)
        self._all_texts = False           # draw every tick's text (fit)

    def fit(self, names: list, tails: list, most: float) -> list:
        """The tick texts for ``names``: 18 characters each, as the strip has room for.
        A name with a tail (what tells its device from a same-named one, else "") is
        cut before that tail, and the strip grows for it, up to ``most`` px: to
        MAX_HEIGHT, or to a long tail with some of the channel's name beside it."""
        fm = QFontMetricsF(self.font())

        def room(tail):
            wanted = max(self.MAX_HEIGHT, fm.horizontalAdvance(tail) + 46)
            return int(min(most, wanted)) - 6
        out = [fit_name(fm, n, room(t), (t,)) if t
               else n if len(n) <= 18 else n[:17] + "…"
               for n, t in zip(names, tails, strict=True)]
        need = max((fm.horizontalAdvance(n) + 6
                    for n, t in zip(out, tails, strict=True) if t), default=0)
        self._all_texts = any(tails)
        height = max(self.HEIGHT, math.ceil(need))
        if self.fixedHeight != height:
            self.setHeight(height)
        return out

    def generateDrawSpecs(self, p):  # noqa: N802 — pyqtgraph override
        """pyqtgraph leaves out a text wider than its place, measured lying flat; ours
        stand upright. While names tell same-named devices apart none may be missing:
        have it place each tick's index instead, then put the names back."""
        levels = self._tickLevels
        if not self._all_texts or not levels:
            return super().generateDrawSpecs(p)
        self._tickLevels = [[(x, str(i)) for i, (x, _name) in enumerate(levels[0])]]
        try:
            specs = super().generateDrawSpecs(p)
        finally:
            self._tickLevels = levels
        if specs is None:
            return None
        axis, ticks, texts = specs
        return axis, ticks, [(r, flags, levels[0][int(i)][1]) for r, flags, i in texts]

    def drawPicture(self, p, axisSpec, tickSpecs, textSpecs):
        p.setRenderHint(p.RenderHint.Antialiasing, False)
        p.setRenderHint(p.RenderHint.TextAntialiasing, True)
        pen, p1, p2 = axisSpec
        p.setPen(pen)
        p.drawLine(p1, p2)
        for tpen, tp1, tp2 in tickSpecs:
            p.setPen(tpen)
            p.drawLine(tp1, tp2)
        p.setPen(self.textPen())
        for rect, flags, text in textSpecs:
            p.save()
            p.translate(rect.center().x(), rect.top())
            p.rotate(90)                          # read top→down, below the tick
            p.drawText(QRectF(2, -rect.height() / 2.0, 200, rect.height()),
                       int(Qt.AlignVCenter | Qt.AlignLeft), text)
            p.restore()


class GasConfigDialog(QDialog):
    """Configure a gas analysis: Monte-Carlo runs, sparsity, peak width, and
    which gases to fit (the candidate set)."""

    _MC = [("Off (single fit)", 1), ("16", 16), ("32", 32),
           ("64", 64), ("128", 128), ("256", 256)]

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Gas analysis")
        self.setMinimumWidth(320)
        root = QVBoxLayout(self)
        form = QFormLayout()
        self._mc = QComboBox()
        for label, val in self._MC:
            self._mc.addItem(label, val)
        ix = self._mc.findData(int(cfg.get("mc", 64)) or 1)
        self._mc.setCurrentIndex(ix if ix >= 0 else 3)
        form.addRow("Monte-Carlo", self._mc)
        self._sp = QDoubleSpinBox()
        self._sp.setRange(0.0, 0.3)
        self._sp.setSingleStep(0.01)
        self._sp.setDecimals(2)
        self._sp.setValue(float(cfg.get("sparsity", 0.0)))
        form.addRow("Sparsity", self._sp)
        self._fw = QDoubleSpinBox()
        self._fw.setRange(0.2, 2.0)
        self._fw.setSingleStep(0.1)
        self._fw.setDecimals(2)
        self._fw.setSuffix(" u")
        self._fw.setValue(float(cfg.get("peak_fwhm", 0.7)))
        form.addRow("Peak width", self._fw)
        root.addLayout(form)
        root.addWidget(QLabel("Gases to fit:"))
        self._selected = set(cfg.get("gases") or DEFAULT_GASES)
        srow = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText("search compounds (name or formula)…")
        self._search.textChanged.connect(self._refresh_list)
        srow.addWidget(self._search, 1)
        imp = QPushButton("Import MSP…")
        imp.setToolTip("Import a NIST/MoNA EI .msp library file")
        imp.clicked.connect(self._import)
        srow.addWidget(imp)
        dl = QPushButton("Download")
        dl.setToolTip("Best-effort fetch of the MoNA GC-MS library")
        dl.clicked.connect(self._download)
        srow.addWidget(dl)
        root.addLayout(srow)
        self._list = QListWidget()
        self._list.setMaximumHeight(180)
        self._list.itemChanged.connect(self._on_item)
        root.addWidget(self._list)
        self._sel_lbl = QLabel()
        self._sel_lbl.setStyleSheet("color:#8b95a4; font-size:11px;")
        root.addWidget(self._sel_lbl)
        self._refresh_list()
        credit = QLabel(
            "Reference cracking patterns from the "
            "<a href='https://webbook.nist.gov/chemistry/'>NIST Chemistry WebBook</a> "
            "(SRD 69) — public-domain U.S. Government data; use here does not imply "
            "endorsement by NIST. Imported libraries from "
            "<a href='https://mona.fiehnlab.ucdavis.edu'>MassBank of North America</a> "
            "(<a href='https://creativecommons.org/licenses/by/4.0/'>CC BY 4.0</a>, "
            "adapted). ferroDAC is not affiliated with or endorsed by NIST or MoNA.")
        credit.setWordWrap(True)
        credit.setOpenExternalLinks(True)
        credit.setStyleSheet("color:#6b7686; font-size:10px;")
        root.addWidget(credit)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)

    def _refresh_list(self):
        from ..analysis import library as lib
        self._list.blockSignals(True)
        self._list.clear()
        q = self._search.text()
        names = sorted(self._selected) if not q.strip() else []
        seen = set(names)
        for g in lib.search(q, limit=200):
            if g.name not in seen:
                names.append(g.name)
                seen.add(g.name)
        for n in names:
            g = lib.LIBRARY.get(n)
            it = QListWidgetItem(f"{n}  ({g.formula})" if g and g.formula else n)
            it.setData(Qt.UserRole, n)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if n in self._selected else Qt.Unchecked)
            self._list.addItem(it)
        self._list.blockSignals(False)
        self._sel_lbl.setText(f"{len(self._selected)} selected  ·  "
                              f"{len(lib.LIBRARY)} in library")

    def _on_item(self, it):
        n = it.data(Qt.UserRole)
        if it.checkState() == Qt.Checked:
            self._selected.add(n)
        else:
            self._selected.discard(n)
        self._sel_lbl.setText(f"{len(self._selected)} selected  ·  "
                              f"{len(LIBRARY)} in library")

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import MSP library", "", "MSP (*.msp *.txt);;All files (*)")
        if not path:
            return
        from ..analysis import library as lib
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            n = lib.import_msp(path)
        except Exception as exc:                 # noqa: BLE001 — surface to user
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Import failed", str(exc))
            return
        QApplication.restoreOverrideCursor()
        QMessageBox.information(self, "Import", f"Imported {n} compounds.")
        self._refresh_list()

    def _download(self):
        # The MoNA fetch+parse takes MINUTES — run it off the GUI thread so nothing
        # freezes (a status chip shows progress). Guard the callbacks: the dialog may
        # be closed by the time it finishes.
        from ..analysis import library as lib
        from .tasks import run_task

        def done(n):
            try:
                QMessageBox.information(self, "Download", f"Imported {n} compounds.")
                self._refresh_list()
            except RuntimeError:                 # dialog already closed
                pass

        def fail(msg):
            try:
                QMessageBox.warning(
                    self, "Download failed",
                    f"{msg}\n\nThe MoNA link may have changed — download the GC-MS "
                    "MSP from mona.fiehnlab.ucdavis.edu/downloads and use Import MSP….")
            except RuntimeError:
                pass

        run_task(lambda ctx: lib.download_library(),
                 title="Downloading gas library",
                 why="Fetching + parsing the GC-MS EI library from MoNA",
                 exclusive="mona-download", on_busy="reject",
                 on_done=done, on_error=fail)

    def values(self) -> dict:
        return {"mc": self._mc.currentData(),
                "sparsity": round(self._sp.value(), 3),
                "peak_fwhm": round(self._fw.value(), 3),
                "gases": sorted(self._selected) or list(DEFAULT_GASES)}


class _BarsView(QWidget):
    """A reusable labeled bar chart with optional error bars — display only. Fed by
    the generic BarsPanel (routed scalars) or CompositionPanel (gas outputs)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget(
            axisItems={"bottom": _VerticalAxis(orientation="bottom")})
        self.plot.setLabel("left", "value")
        self.plot.showGrid(y=True, alpha=0.2)
        self._bars = pg.BarGraphItem(x=[0], height=[0], width=0.6, brush="#4fc3f7")
        self.plot.addItem(self._bars)
        self._err = pg.ErrorBarItem(pen=pg.mkPen("#c7d0db"))
        self.plot.addItem(self._err)
        self._flag_items: list = []      # amber condition words, reused (set_bars)
        lay.addWidget(self.plot)

    def set_bars(self, labels, heights, errors=None, title="", ylabel=None, flags=None,
                 tails=None):
        """``errors`` is a per-bar sequence for symmetric ±err, or an ``(lo, hi)``
        pair of sequences for asymmetric errors (e.g. the gas fit's folded
        bootstrap, §19.7). NaN (no information) draws no whisker. ``flags`` is a
        per-bar condition word ("Underrange", or "" for none), written in amber
        upright in that bar's slot: the tick label stays the bar's own name, so
        two bars in the same condition are still told apart. ``tails`` is, per bar,
        the end of its label that is never cut off (SourcePort.tail, or "")."""
        n = len(labels)
        x = np.arange(n, dtype=float)
        h = np.asarray(heights, dtype=float) if n else np.array([])
        self._bars.setOpts(x=x, height=h, width=0.6)
        if errors is not None and len(errors):
            if isinstance(errors, tuple) and len(errors) == 2:
                e_lo = np.asarray(errors[0], dtype=float)
                e_hi = np.asarray(errors[1], dtype=float)
            else:
                e_lo = e_hi = np.asarray(errors, dtype=float)
            e_lo = np.nan_to_num(e_lo, nan=0.0)          # no info → no whisker
            e_hi = np.nan_to_num(e_hi, nan=0.0)
            self._err.setData(x=x, y=h, top=e_hi, bottom=np.minimum(e_lo, h),
                              beam=0.25)
        else:
            self._err.setData(x=np.array([]), y=np.array([]))
        axis = self.plot.getAxis("bottom")
        short = axis.fit(labels, tails or [""] * n,
                         max(axis.HEIGHT, 0.45 * self.plot.height()))
        axis.setTicks([list(zip(x.tolist(), short))])
        self._set_flags(x.tolist(), flags or ())
        if ylabel:
            self.plot.setLabel("left", ylabel)
        self.plot.setTitle(title)

    def _set_flags(self, xs, flags):
        words = [(xi, f) for xi, f in zip(xs, flags, strict=False) if f]
        while len(self._flag_items) < len(words):
            # standing up from y=0 where the (heightless) bar would be; not part of
            # the autorange, so a word never rescales the value axis
            item = pg.TextItem(color=FLAG_COLOR, anchor=(0, 0.5), angle=90)
            pi = self.plot.getPlotItem()
            if pi is not None:                       # typed Optional; always set
                pi.addItem(item, ignoreBounds=True)
            self._flag_items.append(item)
        for item, (xi, word) in zip(self._flag_items, words, strict=False):
            if item.toPlainText() != word:
                item.setText(word)
            item.setPos(xi, 0.0)
            item.setVisible(True)
        for item in self._flag_items[len(words):]:
            item.setVisible(False)

    def flag_words(self) -> list:
        """(x, word) of each condition word shown, in bar order."""
        return [(item.pos().x(), item.toPlainText())
                for item in self._flag_items if item.isVisible()]

    def clear(self):
        self._bars.setOpts(x=[0], height=[0])
        self._err.setData(x=np.array([]), y=np.array([]))
        self._set_flags([], ())
        self.plot.setTitle("")


class BarsPanel(Panel):
    """A generic bar chart: route any scalar (float/bool) sources and each becomes a
    labeled bar of its latest value. The gas-composition display is one specialisation
    of this — point it at a Gas processor's per-gas outputs and you get the same bars."""

    kind = "bars"
    accepts = frozenset({"float", "bool"})

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._view = _BarsView()
        self.plot = self._view.plot          # so export_item() / exports find the plot
        lay.addWidget(self._view)
        self._labels: dict = {}              # key -> bar label
        self._tails: dict = {}               # key -> the end of it that is never cut
        self._vals: dict = {}                # key -> latest value
        self._flags: dict = {}               # key -> the condition its gauge reports
        self._last_t: dict = {}              # key -> t of that value (time guard)
        self._order: list = []               # routed keys, left to right
        self._source_pref: list = []         # the channels' order (core.panelorder)

    def source_order(self) -> list:
        """The keys of the bars, left to right."""
        return list(self._order)

    def set_source_order(self, keys) -> None:
        """The channels' order: the bars shown take it at once, and a channel that
        arrives later goes to its place in it."""
        self._source_pref = list(keys)
        order = panelorder.arranged(self._order, self._source_pref)
        if order != self._order:
            self._order = order
            self._redraw()

    def add_source(self, key, source):
        if key not in self._labels:
            self._order.insert(panelorder.insert_at(self._order, key, self._source_pref),
                               key)
        self._vals.setdefault(key, 0.0)
        self._labels[key] = ""
        self.rename_source(key, source)

    def rename_source(self, key, source):
        if key in self._labels:
            self._labels[key] = (getattr(source, "label", None)
                                 or getattr(source, "name", None) or key)
            self._tails[key] = getattr(source, "tail", "")
            self._redraw()

    def remove_source(self, key):
        self._labels.pop(key, None)
        self._tails.pop(key, None)
        self._vals.pop(key, None)
        self._flags.pop(key, None)
        self._last_t.pop(key, None)
        if key in self._order:
            self._order.remove(key)
        self._redraw()

    def feed(self, batch):
        # Per-key time guard (as NumericPanel): a late route backfill never
        # replaces a newer live value; clear_history resets it.
        changed = False
        for r in batch:
            if (r.key in self._vals and isinstance(r.value, (int, float, bool))
                    and not r.t < self._last_t.get(r.key, float("-inf"))):
                self._last_t[r.key] = r.t
                self._vals[r.key] = float(r.value)
                self._flags[r.key] = status_text(getattr(r, "status", 0))
                changed = True
        if changed:
            self._redraw()

    def clear_history(self):
        self._last_t.clear()                 # the head jumped: the next slice may be older

    def _redraw(self):
        labels = [self._labels[k] for k in self._order]
        # a reading without a value (a failed read, a condition) is NaN: draw it as an
        # empty slot, since one NaN height stops the plot from autoranging the others
        heights = [v if math.isfinite(v) else 0.0
                   for v in (self._vals.get(k, 0.0) for k in self._order)]
        # a bar its instrument reports a condition for (no height) shows the word
        # in its slot; its tick label stays the channel's name
        flags = [self._flags.get(k, "") for k in self._order]
        self._view.set_bars(labels, heights, flags=flags,
                            tails=[self._tails[k] for k in self._order])


class CompositionPanel(Panel):
    """Gas composition: hosts a Dashboard GasAnalyzer on the bound mass-spectrum
    and shows the partial pressures as bars (Monte-Carlo error bars + flagged
    unresolvable pairs) via the shared _BarsView. Because the analyzer is a real
    processor, it also emits a partial-pressure source and a reconstructed-spectrum
    source per gas — route a gas's "fit" source back onto the Spectrum panel to see
    the fit, or its partial-pressure source onto a generic Bars panel. Single-bind."""

    kind = "composition"
    accepts = frozenset({"trace"})
    single_bind = True

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        hdr = QHBoxLayout()
        hdr.setContentsMargins(4, 2, 4, 0)
        hdr.addStretch(1)
        self._cfg_btn = QPushButton("⚙ Configure")
        self._cfg_btn.setStyleSheet(
            "QPushButton { color:#8b95a4; border:1px solid #2a3340; border-radius:4px;"
            " padding:1px 8px; font-size:11px; } QPushButton:hover { color:#c7d0db; }")
        self._cfg_btn.clicked.connect(self._open_config)
        hdr.addWidget(self._cfg_btn)
        lay.addLayout(hdr)
        self._view = _BarsView()
        self._view.plot.setLabel("left", "partial pressure")
        self.plot = self._view.plot          # so export_item() / exports find the plot
        lay.addWidget(self._view)
        self._src_key = None
        self._proc_id = None
        # creation config for the hosted analyzer (+ optional gases)
        self._cfg = {"mc": 64, "sparsity": 0.0, "peak_fwhm": 0.7}
        self._add = self._remove = self._get = self._for = None

    def set_processor_host(self, add, remove, get, procs_for):
        """Dashboard wires its processor methods in (called from add_panel)."""
        self._add, self._remove, self._get, self._for = add, remove, get, procs_for

    def add_source(self, key, source):
        self._src_key = key
        if self._for is not None:                 # adopt one restored on import
            existing = self._for(key, "gas")
            if existing:
                self._proc_id = existing[0].id
                return
        if self._add is not None:
            # Every computer that shows this panel makes the analysis by itself, if the
            # layout does not have it yet. So its id is made of what it is for: then it
            # is one analysis for all of them, and its results have one name. An
            # analysis of this name that reads something else now is somebody's own.
            pid = unique_id("gas", f"{self.panel_id} {key}")
            taken = self._get is not None and self._get(pid) is not None
            self._proc_id = self._add("gas", key, pid=None if taken else pid, **self._cfg)

    def remove_source(self, key):
        if key == self._src_key:
            self._src_key = None
            self.cleanup()
            self._view.clear()

    def cleanup(self):
        if self._proc_id and self._remove is not None:
            self._remove(self._proc_id)
        self._proc_id = None

    def _current_cfg(self) -> dict:
        a = self._get(self._proc_id) if (self._get and self._proc_id) else None
        if a is not None:
            return {"mc": a.mc, "sparsity": a.sparsity, "peak_fwhm": a.peak_fwhm,
                    "gases": list(a.gas_names)}
        cfg = dict(self._cfg)
        cfg.setdefault("gases", list(DEFAULT_GASES))
        return cfg

    def _open_config(self):
        dlg = GasConfigDialog(self._current_cfg(), self)
        if dlg.exec():
            self._apply_config(dlg.values())

    def _apply_config(self, cfg):
        a = self._get(self._proc_id) if (self._get and self._proc_id) else None
        if a is None:                            # not bound yet — stash for create
            self._cfg = cfg
            return
        if list(cfg["gases"]) != list(a.gas_names):
            # the output set changed → recreate (reuse the id to keep unchanged
            # gases' source keys, so existing routes survive)
            old = self._proc_id
            if self._remove is not None:
                self._remove(old)
            self._cfg = cfg
            self._proc_id = self._add("gas", self._src_key, pid=old, **cfg) \
                if self._add is not None else None
        else:
            a.update(mc=cfg["mc"], sparsity=cfg["sparsity"],
                     peak_fwhm=cfg["peak_fwhm"])
            self._cfg.update(cfg)

    def feed(self, batch):
        if self._proc_id is None or self._get is None:
            return
        a = self._get(self._proc_id)
        if a is None:
            return
        # Redraw when the FIT RESULTS land (the derived gas/<id>/<n> readings) —
        # NOT when the raw spectrum does: the fit runs on an offload worker, so at
        # raw-trace time the analyzer still holds the PREVIOUS scan (§19.7: bars
        # lagged one scan; a session's last scan never displayed). Heights and
        # whiskers come from the readings themselves — value + inline σ travel
        # together, race-free; only the title reads analyzer state, which was
        # written before these readings were published.
        prefix = f"gas/{self._proc_id}/"
        got = {r.key[len(prefix):]: r for r in batch
               if r.key.startswith(prefix) and isinstance(r.value, (int, float))}
        if not got:
            return
        names = a.gas_names
        heights, e_lo, e_hi = [], [], []
        for n in names:
            r = got.get(n)
            v = r.value if r is not None else a.last_amounts.get(n, 0.0)
            heights.append(max(0.0, v))
            s = getattr(r, "sigma", None) if r is not None else a.last_sd.get(n)
            if isinstance(s, (tuple, list)) and len(s) == 2:
                e_lo.append(float(s[0]))
                e_hi.append(float(s[1]))
            elif isinstance(s, (int, float)):
                e_lo.append(float(s))
                e_hi.append(float(s))
            else:
                e_lo.append(float("nan"))     # no information → no whisker
                e_hi.append(float("nan"))
        errors = (e_lo, e_hi) if any(v == v for v in e_lo + e_hi) else None
        flags = "   ⚠ unresolved: " + ", ".join(f"{p[0]}↔{p[1]}"
                                                 for p in a.last_degenerate) \
            if a.last_degenerate else ""
        self._view.set_bars(
            names, heights, errors=errors,
            ylabel=f"partial pressure [{a.unit}]" if a.unit else None,
            title=f"fit residual {a.last_residual:.2f}{flags}")

    def state(self):
        a = self._get(self._proc_id) if (self._get and self._proc_id) else None
        if a is not None:
            return {"mc": a.mc, "sparsity": a.sparsity, "gases": a.gas_names,
                    "peak_fwhm": a.peak_fwhm}
        return dict(self._cfg)

    def set_state(self, st):
        self._cfg = {"mc": int(st.get("mc", 64)),
                     "sparsity": float(st.get("sparsity", 0.0)),
                     "peak_fwhm": float(st.get("peak_fwhm", 0.7))}
        if st.get("gases"):
            self._cfg["gases"] = st["gases"]


class DocPanel(Panel):
    """A document (markdown/LaTeX) view as a dashboard panel — render + edit a file.

    Unlike every other panel it carries NO data routing (``routable = False``): no
    patch-bay port, no data-bus subscription. That lets several coexist, each on its
    own file, and each can be popped into its own window. Needs QtWebEngine; if it's
    absent the panel degrades to a one-line note instead of crashing a layout load.
    """

    kind = "doc"
    routable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._path = None
        try:
            from .docs import DocView          # lazy: only this panel pulls QtWebEngine
            self._view = DocView()
            lay.addWidget(self._view)
        except Exception as exc:                # noqa: BLE001 — WebEngine not installed
            self._view = None
            note = QLabel("Document view needs QtWebEngine.\n\nInstall:\n"
                          "python3-pyside6.qtwebenginewidgets")
            note.setAlignment(Qt.AlignCenter)
            note.setWordWrap(True)
            note.setStyleSheet("color:#7f8a99; padding:24px;")
            note.setToolTip(str(exc))
            lay.addWidget(note)

    def open(self, path: str) -> None:
        self._path = path
        if self._view is not None:
            self._view.open(path)

    def cleanup(self) -> None:
        """The panel goes; its view follows when it has saved the last of the typing."""
        if self._view is not None:
            self._view.let_go()
            self._view = None

    def set_doc_macros(self, on_list_recordings, on_export_recording,
                       on_list_recording_exports=None, on_list_processors=None,
                       on_processor_source=None, on_device_table=None,
                       on_run_meta=None, on_list_cameras=None,
                       on_camera_shot=None, on_list_media=None) -> None:
        """Wire the editor macros (/rec, /proc, /dev, /meta, /cam) to the app."""
        if self._view is not None:
            self._view.set_macros(on_list_recordings, on_export_recording,
                                  on_list_recording_exports, on_list_processors,
                                  on_processor_source, on_device_table, on_run_meta,
                                  on_list_cameras, on_camera_shot, on_list_media)

    def state(self) -> dict:
        return {"path": self._path} if self._path else {}

    def set_state(self, state: dict) -> None:
        path = state.get("path")
        if path:
            self.open(path)


class PhotoTilePanel(Widget):
    """The photo tile (DESIGN §9 stage b): shows the newest media snapshot AT OR
    BEFORE the shared time window's head — so a parked/scrubbing timeline
    surfaces the time-correlated photo, and LIVE simply shows the latest one.
    Fed by the tag substrate (kind="media" markers), never the data bus: it has
    no data port. The file is resolved through the injected media provider
    (None → the reference is from another box; show the label only)."""

    kind = "imagetile"
    routable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)
        self.view = VideoView()
        self.view.set_placeholder("no photo yet — 📷 takes one")
        self._caption = QLabel("")
        self._caption.setStyleSheet("color:#7f8a99; font-size:10px;")
        self._caption.setAlignment(Qt.AlignHCenter)
        lay.addWidget(self.view, 1)
        lay.addWidget(self._caption)
        self._markers = None
        self._resolve = None                 # fn(marker) -> abs path | None
        self._head = None                    # shared window head (None = live/latest)
        self._shown = None                   # marker id currently displayed

    # -- wiring (Widget contract) ---------------------------------------------
    def attach_session(self, clock, markers) -> None:
        self._markers = markers
        markers.changed.connect(self._refresh)
        self._refresh()

    def set_media_provider(self, fn) -> None:
        self._resolve = fn
        self._shown = None                   # a new project → re-resolve
        self._refresh()

    def set_window(self, t0: float, t1: float) -> None:
        """The shared timeline window moved (live tick / scrub / park): follow
        its head so scrubbing surfaces the photo of that moment."""
        self._head = float(t1)
        self._refresh()

    # -- selection + render ------------------------------------------------------
    def _pick(self):
        """The newest media marker at-or-before the head (ties → newest id wins
        deterministically via sort stability)."""
        if self._markers is None:
            return None
        best = None
        for m in self._markers.visible():
            if m.kind != MEDIA:
                continue
            if self._head is not None and m.t > self._head + 1e-9:
                continue
            if best is None or m.t >= best.t:
                best = m
        return best

    def _refresh(self) -> None:
        m = self._pick()
        if m is None:
            if self._shown is not None:
                self._shown = None
                self.view.set_image(None)
                self._caption.setText("")
            return
        if m.id == self._shown:
            return                            # already on screen — no disk I/O
        path = self._resolve(m) if self._resolve is not None else None
        img = QImage(path) if path else QImage()
        self.view.set_image(None if img.isNull() else img)
        when = time.strftime("%H:%M:%S", time.localtime(m.t))
        self._caption.setText(f"{m.label} · {when}" if not img.isNull()
                              else f"{m.label} · {when} (file on another box)")
        self._shown = m.id


# Built-ins register into the shared WIDGET_TYPES registry; PANEL_TYPES is that same
# dict, so plugin widgets (which call register_widget) appear in the Add menu too.
# --------------------------------------------------------------------------- #
#  Gauge — an analogue dial for one scalar source (user request 2026-12-01). The
#  face is a port of the EdwardsTurbo monitor's dial (tools/pump_gui.py, same
#  author): a 270° scale with coloured zones, a limit marker, a needle, the value.
# --------------------------------------------------------------------------- #
_DIAL_FG, _DIAL_MUTED, _DIAL_EDGE = "#dde3ea", "#8b95a3", "#2c333d"
_DIAL_NEEDLE, _DIAL_HUB = "#ff5a36", "#cfd6df"
ZONE_COLORS = {"green": "#3ecf6e", "amber": "#f0b429", "red": "#ef4444",
               "blue": "#4f8cff", "grey": "#5b6470"}


def _parse_range(span: str):
    """'lo..hi' (preferred) or 'lo-hi' when that splits unambiguously → (lo, hi)."""
    if ".." in span:
        a, _, b = span.partition("..")
        cands = [(a, b)]
    else:
        cands = [(span[:i], span[i + 1:]) for i in range(1, len(span))
                 if span[i] == "-" and span[i - 1] not in "eE"]
    for a, b in cands:
        try:
            return float(a), float(b)
        except ValueError:
            continue
    return None


def parse_zones(text: str) -> list:
    """'0..1200:blue, 1200..1500:green' → [(0.0, 1200.0, '#4f8cff'), …]. A range is
    ``lo..hi`` (``lo-hi`` also works when unambiguous); the colour is a palette name
    (green, amber, red, blue, grey) or #rrggbb. A malformed piece is skipped."""
    out = []
    for piece in (text or "").split(","):
        span, _, color = piece.strip().rpartition(":")
        color = ZONE_COLORS.get(color.strip().lower(), color.strip())
        rng = _parse_range(span.strip()) if span.strip() and color else None
        if rng is None or not QColor(color).isValid():
            continue
        lo, hi = rng
        out.append((min(lo, hi), max(lo, hi), QColor(color).name()))
    return out


def format_zones(zones) -> str:
    """The inverse of parse_zones, with palette names where they apply."""
    names = {v: k for k, v in ZONE_COLORS.items()}
    return ", ".join(f"{lo:g}..{hi:g}:{names.get(c, c)}" for lo, hi, c in zones)


class _DialFace(QWidget):
    """The painted dial. Drawn in a 230-unit square scaled to the widget."""

    START, SPAN = 225.0, 270.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.title = ""
        self.unit = ""
        self.vmin, self.vmax = 0.0, 100.0
        self.step = 0.0                  # major tick step; 0 = auto (six divisions)
        self.minor = 5                   # minor ticks per major division
        self.zones: list = []            # (lo, hi, "#rrggbb")
        self.marker: float | None = None # a limit line on the scale, or None
        self.decimals = 1
        self.value: float | None = None  # the needle, or None = no data
        self.stale = False               # the last reading was flagged (status != 0)
        self.flag = ""                   # the condition the instrument reports
        #                                  (status_text, e.g. "Underrange"), or ""
        self.setMinimumSize(140, 140)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def _angle(self, v: float) -> float:
        span = (self.vmax - self.vmin) or 1.0
        f = (min(max(v, self.vmin), self.vmax) - self.vmin) / span
        return self.START - self.SPAN * f

    @staticmethod
    def _pt(angle: float, r: float) -> QPointF:
        a = math.radians(angle)
        return QPointF(r * math.cos(a), -r * math.sin(a))

    def major_step(self) -> float:
        """The configured major tick step, or an automatic 1-2-5 step giving four to
        eight divisions (so 0..100 reads 0, 20, 40 … and not 16.6667, 33.3333)."""
        if self.step > 0:
            return self.step
        span = abs(self.vmax - self.vmin) or 1.0
        raw = span / 6
        mag = 10 ** math.floor(math.log10(raw))
        return min((m * mag for m in (1, 2, 5, 10)), key=lambda c: abs(c - raw))

    def paintEvent(self, event):                                     # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height())
        p.translate(self.width() / 2, self.height() / 2)
        p.scale(side / 230.0, side / 230.0)
        center = Qt.AlignmentFlag.AlignCenter
        face = QRadialGradient(0, -30, 150)
        face.setColorAt(0, QColor("#2a313b"))
        face.setColorAt(1, QColor("#0f1215"))
        p.setPen(QPen(QColor(_DIAL_EDGE), 3))
        p.setBrush(face)
        p.drawEllipse(QPointF(0, 0), 110, 110)
        ring = QRectF(-93, -93, 186, 186)
        for lo, hi, c in self.zones:
            pen = QPen(QColor(c), 8)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            p.setPen(pen)
            a0, a1 = self._angle(lo), self._angle(hi)
            p.drawArc(ring, int(a0 * 16), int((a1 - a0) * 16))
        font = QFont(self.font())
        font.setPointSizeF(8.5)
        p.setFont(font)
        step = self.major_step()
        n_major = max(1, min(60, round((self.vmax - self.vmin) / step)))
        minor = max(1, int(self.minor))
        for i in range(n_major * minor + 1):
            v = self.vmin + i * step / minor
            ang = self._angle(v)
            major = i % minor == 0
            p.setPen(QPen(QColor(_DIAL_FG if major else _DIAL_MUTED), 2.2 if major else 1.1))
            p.drawLine(self._pt(ang, 87), self._pt(ang, 75 if major else 81))
            if major:
                c = self._pt(ang, 62)
                p.setPen(QColor(_DIAL_FG))
                p.drawText(QRectF(c.x() - 24, c.y() - 9, 48, 18), center, f"{v:g}")
        if self.marker is not None:
            ang = self._angle(self.marker)
            p.setPen(QPen(QColor("#ffffff"), 3))
            p.drawLine(self._pt(ang, 100), self._pt(ang, 84))
        font.setPointSizeF(10)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(_DIAL_FG))
        p.drawText(QRectF(-90, 56, 180, 20), center, self.title)
        font.setPointSizeF(12)
        p.setFont(font)
        if self.flag:                    # a condition, not a number: say which
            p.setPen(QColor(FLAG_COLOR))
            text = self.flag
        elif self.value is None:
            p.setPen(QColor(_DIAL_MUTED))
            text = "no data"
        else:
            p.setPen(QColor(_DIAL_MUTED if self.stale else _DIAL_FG))
            text = f"{self.value:.{self.decimals}f} {self.unit}".strip()
        p.drawText(QRectF(-100, 76, 200, 22), center, text)
        if self.value is not None:
            ang = math.radians(self._angle(self.value))
            d = QPointF(math.cos(ang), -math.sin(ang))
            n = QPointF(-d.y(), d.x())
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(_DIAL_NEEDLE))
            p.drawPolygon(QPolygonF([d * 82, n * 4.5, d * -16, n * -4.5]))
        p.setPen(QPen(QColor(_DIAL_EDGE), 1))
        p.setBrush(QColor(_DIAL_HUB))
        p.drawEllipse(QPointF(0, 0), 8, 8)
        p.end()


class GaugePanel(Panel):
    """One scalar source on an analogue dial. Range, tick step, decimals, coloured
    zones and a limit marker are configured per panel (and persist in the layout);
    the unit comes from the routed source, the title is the display name."""

    kind = "gauge"
    accepts = frozenset({"float", "bool"})
    single_bind = True

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        self._face = _DialFace()
        lay.addWidget(self._face, 1)
        self._key = None
        self._last_t = float("-inf")     # time guard, as NumericPanel

    @property
    def face(self) -> _DialFace:
        return self._face

    def set_display_name(self, name):
        super().set_display_name(name)
        self._face.title = name or ""
        self._face.update()

    def add_source(self, key, source):
        self._key = key
        self._face.unit = getattr(source, "unit", "") or ""
        self.rename_source(key, source)
        self._face.update()

    def rename_source(self, key, source):
        if key == self._key:
            self._face.setToolTip(getattr(source, "label", None)
                                  or getattr(source, "name", None) or key)

    def remove_source(self, key):
        if key == self._key:
            self._key = None
            self._last_t = float("-inf")
            self._face.value, self._face.unit, self._face.flag = None, "", ""
            self._face.setToolTip("")
            self._face.update()

    def feed(self, batch):
        if self._key is None:
            return
        changed = False
        for r in batch:
            if r.key != self._key or r.t < self._last_t:
                continue                 # another source, or older than what is shown
            self._last_t = r.t
            v = r.value
            status = getattr(r, "status", 0)
            if isinstance(v, (bool, int, float)) and math.isfinite(float(v)):
                self._face.value = float(v)
                self._face.stale = bool(status)
            else:
                self._face.value = None
            self._face.flag = status_text(status)
            changed = True
        if changed:
            self._face.update()

    def clear_history(self):
        self._last_t = float("-inf")     # the head jumped: the next slice may be older

    def config_fields(self):
        f = self._face
        return super().config_fields() + [
            ("min", "Minimum", "float", f.vmin, {"decimals": 3, "step": 1.0}),
            ("max", "Maximum", "float", f.vmax, {"decimals": 3, "step": 1.0}),
            ("step", "Major tick step (0 = auto)", "float", f.step,
             {"min": 0.0, "decimals": 3, "step": 1.0}),
            ("decimals", "Decimals", "int", f.decimals, {"min": 0, "max": 6}),
            ("zones", "Zones (lo..hi:colour, …)", "text", format_zones(f.zones), {}),
            ("marker", "Limit marker (blank = none)", "text",
             "" if f.marker is None else f"{f.marker:g}", {}),
        ]

    def apply_config(self, values):
        super().apply_config(values)
        f = self._face
        f.vmin = float(values.get("min", f.vmin))
        f.vmax = float(values.get("max", f.vmax))
        if f.vmax <= f.vmin:
            f.vmax = f.vmin + 1.0
        f.step = max(0.0, float(values.get("step", f.step)))
        f.decimals = max(0, int(values.get("decimals", f.decimals)))
        if "zones" in values:
            f.zones = parse_zones(str(values["zones"]))
        if "marker" in values:
            txt = str(values["marker"] if values["marker"] is not None else "").strip()
            try:
                f.marker = float(txt) if txt else None
            except ValueError:
                f.marker = None
        f.update()

    def state(self):
        f = self._face
        return {"min": f.vmin, "max": f.vmax, "step": f.step, "decimals": f.decimals,
                "zones": format_zones(f.zones), "marker": f.marker}

    def set_state(self, state):
        self.apply_config({k: v for k, v in dict(state or {}).items() if k != "name"})


WIDGET_TYPES.update({
    "chart": ("Chart", ChartPanel),
    "numeric": ("7-seg display", NumericPanel),
    "spectrum": ("Spectrum", SpectrumPanel),
    "waterfall": ("Waterfall", WaterfallPanel),
    "specwf": ("Spectrum + waterfall", SpectrumWaterfallPanel),
    "bars": ("Bars", BarsPanel),
    "gauge": ("Gauge", GaugePanel),
    "composition": ("Gas composition", CompositionPanel),
    "image": ("Camera view", ImagePanel),
    "slider": ("Slider", SliderPanel),
    "button": ("Button", ButtonPanel),
    "toggle": ("Toggle", TogglePanel),
    "doc": ("Document", DocPanel),
    "imagetile": ("Photo tile", PhotoTilePanel),
})
PANEL_TYPES = WIDGET_TYPES
