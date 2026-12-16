"""Tag labels on the time charts and waterfalls (user report: "when we have multiple
tags close by, the text boxes overlap").

A chart's tag label runs vertically, top-down along its line; tags too close on
screen for their labels to sit side by side show ONE label, the newest tag's, as
"<label> +N", with every tag of the cluster in its hover tooltip. Zooming in splits
the cluster again; panning never re-lays the labels out. UI-marked, offscreen."""

import time
import types

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")
pytestmark = pytest.mark.ui

T = 1.7e9


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _pump(qapp, seconds):
    _process_until(qapp, lambda: False, timeout=seconds)


def _chart(qapp, height=400):
    """A shown 1000 px chart framed on T..T+100 (~9 px per second)."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(1000, height)
    p.show()
    p.apply_config({"logy": False})
    p.add_source("dev/a", types.SimpleNamespace(name="a", label="a", unit="",
                                                dtype="float"))
    p.set_window_curve("dev/a", T + np.arange(0, 100, 0.1), np.ones(1000))
    vb = p._pi.vb
    assert _process_until(qapp, lambda: T - 10 < vb.viewRange()[0][0] < T + 10
                          and T + 90 < vb.viewRange()[0][1] < T + 110)
    return p


def _attach(qapp, p, tags):
    from ferrodac.core.markers import MarkerModel, SessionClock
    mm = MarkerModel()
    ids = [mm.add(t, label) for t, label in tags]
    p.attach_session(SessionClock(), mm)
    assert _process_until(qapp, lambda: all(i in p._marker_lines for i in ids))
    return mm, ids


def _label(p, mid):
    entry = p._marker_lines[mid]
    line = entry[0] if isinstance(entry, tuple) else entry
    return line.label


def _shown(lab):
    return lab.isVisible() and not getattr(lab, "collapsed", False)


def _settled(qapp, p):
    """Wait out the label layout's throttle timer."""
    assert _process_until(qapp, lambda: not p._tag_labels.timer.isActive())


def _scene_box(lab):
    return lab.mapRectToScene(lab.boundingRect())


def test_far_apart_tags_keep_their_own_labels(qapp):
    p = _chart(qapp)
    try:
        _mm, (a, b) = _attach(qapp, p, [(T + 20, "pump on"), (T + 70, "vent")])
        assert [_label(p, a).format, _label(p, b).format] == ["pump on", "vent"]
        assert _shown(_label(p, a)) and _shown(_label(p, b))
        assert _label(p, a).angle == _label(p, b).angle == -90     # vertical
        assert _label(p, a).toolTip() == "" and _label(p, b).toolTip() == ""
    finally:
        p.close()


def test_close_tags_fold_into_the_newest_label_plus_n(qapp):
    p = _chart(qapp)
    try:
        _mm, (a, b, c, far) = _attach(qapp, p, [
            (T + 50.0, "valve A"), (T + 50.2, "valve B"), (T + 50.4, "valve C"),
            (T + 80.0, "far away")])
        la, lb, lc = (_label(p, m) for m in (a, b, c))
        assert _shown(lc) and lc.format == "valve C +2"
        assert not la.isVisible() and not lb.isVisible()
        tip = lc.toolTip()
        assert all(name in tip for name in ("valve A", "valve B", "valve C"))
        assert tip.index("valve A") < tip.index("valve B") < tip.index("valve C")
        assert all(p._marker_lines[m][0].isVisible() for m in (a, b, c))  # lines stay
        assert _shown(_label(p, far)) and _label(p, far).format == "far away"
    finally:
        p.close()


def test_zooming_in_splits_the_cluster_again(qapp):
    """LIVE (live_follow, the default), so no marker re-sync runs on the range
    change (_MarkerRewindow ignores it): the split comes from the label layout's
    own zoom trigger."""
    p = _chart(qapp)
    try:
        assert p.live_follow is True
        _mm, ids = _attach(qapp, p, [(T + 50.0, "valve A"), (T + 50.2, "valve B"),
                                     (T + 50.4, "valve C")])
        labs = [_label(p, m) for m in ids]
        assert labs[-1].format == "valve C +2"
        p.plot.setXRange(T + 49.5, T + 51.0, padding=0)       # ~600 px per second
        assert _process_until(qapp, lambda: all(_shown(lab) for lab in labs))
        assert [lab.format for lab in labs] == ["valve A", "valve B", "valve C"]
        assert all(lab.toolTip() == "" for lab in labs)
        p.plot.setXRange(T, T + 100, padding=0)               # out again: folds
        assert _process_until(qapp, lambda: labs[-1].format == "valve C +2"
                              and not labs[0].isVisible())
    finally:
        p.close()


def test_panning_does_not_relayout_the_labels(qapp, monkeypatch):
    """A pure pan (the live autorange scroll) keeps every pixel distance: no
    layout runs; a zoom does."""
    from ferrodac.ui import panels
    calls = []
    orig = panels._TagLabels.layout

    def counting(self):
        calls.append(1)
        return orig(self)

    monkeypatch.setattr(panels._TagLabels, "layout", counting)
    p = _chart(qapp)
    try:
        _attach(qapp, p, [(T + 50.0, "a"), (T + 50.2, "b")])
        p.plot.setXRange(T, T + 100, padding=0)                # the span panned below
        assert _process_until(qapp, lambda: not p._tag_labels.timer.isActive())
        calls.clear()
        for i in range(1, 11):                                 # pan right, same span
            p.plot.setXRange(T + i, T + 100 + i, padding=0)
            qapp.processEvents()
        _pump(qapp, 0.3)                                       # > the 120 ms throttle
        assert calls == []
        p.plot.setXRange(T + 40, T + 60, padding=0)            # a zoom
        assert _process_until(qapp, lambda: calls != [])
    finally:
        p.close()


def test_a_pan_into_the_earliest_edge_band_never_overlaps_shown_labels(qapp):
    """LIVE chart scrolling (no marker re-sync): an older tag nearing the left
    edge has its label switch to the later side of its line, within reach of the
    next tag's label. The switch happens with the re-grouping, never on its own,
    so the two shown labels never overlap: the older one folds into "+1", and
    leaves the view (with no label left behind) once its line does."""
    p = _chart(qapp)
    try:
        assert p.live_follow is True
        p.plot.setXRange(T, T + 100, padding=0)
        _mm, (a, b) = _attach(qapp, p, [(T + 50.0, "pump on"),
                                        (T + 54.0, "valve open")])   # ~39 px apart
        la, lb = _label(p, a), _label(p, b)
        _settled(qapp, p)
        assert _shown(la) and _shown(lb) and lb.format == "valve open"
        vb = p._pi.vb
        clip = vb.mapRectToScene(vb.boundingRect())

        def overlap():
            if not (_shown(la) and _shown(lb)):
                return False
            ra, rb = _scene_box(la) & clip, _scene_box(lb) & clip
            return ra.width() > 0 and rb.width() > 0 and ra.intersects(rb)

        for i in range(41):                     # the span kept: a pure scroll,
            off = 44.0 + 0.2 * i                # 2 px per step, past the edge
            p.plot.setXRange(T + off, T + 100 + off, padding=0)
            qapp.processEvents()
            assert not overlap(), f"labels overlap at +{off:.1f} s"
            if off in (49.0, 50.6):             # line in the band / off screen
                _settled(qapp, p)
                assert not overlap(), f"labels overlap at +{off:.1f} s (laid out)"
                if off == 49.0:                 # folded into the newer label
                    assert not _shown(la) and lb.format == "valve open +1"
                    assert "pump on" in lb.toolTip()
                else:                           # gone with its line: no "+1"
                    assert not _shown(la) and lb.format == "valve open"
    finally:
        p.close()


def test_an_off_screen_tag_never_takes_a_visible_tags_label(qapp):
    """_budget_markers materializes tags up to 5 % beyond the view: one just past
    the latest edge was the newest, anchored the group and showed its own label,
    half clipped, as "W +1" beside V's line. Off screen it shows nothing."""
    p = _chart(qapp)
    try:
        p.live_follow = False                   # parked
        p.plot.setXRange(T, T + 100, padding=0)
        _mm, (v, w) = _attach(qapp, p, [(T + 98.5, "V on screen"),
                                        (T + 101.0, "offscreen W")])
        _settled(qapp, p)
        lv, lw = _label(p, v), _label(p, w)
        assert _shown(lv) and lv.format == "V on screen" and lv.toolTip() == ""
        assert not _shown(lw)
    finally:
        p.close()


def test_a_folded_long_label_keeps_its_plus_n_on_a_short_chart(qapp):
    """The " +N" comes last on a top-down label, so a long label ran it off the
    bottom of a short dashboard chart. The label is cut with "…" to the plot's
    height instead, and a taller chart shows it whole again."""
    long = "bake-out started, heaters 1-4 on"
    p = _chart(qapp, height=180)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        _mm, ids = _attach(qapp, p, [(T + 50.0, "turbo at full speed"),
                                     (T + 50.5, "LSC step 3 done"), (T + 51.0, long)])
        _settled(qapp, p)
        lab = _label(p, ids[-1])
        vb = p._pi.vb
        clip = vb.mapRectToScene(vb.boundingRect())
        assert lab.format.endswith("… +2") and lab.format.startswith("bake-out")
        assert lab.toPlainText() == lab.format
        box = _scene_box(lab)
        assert clip.top() - 0.5 <= box.top() and box.bottom() <= clip.bottom() + 0.5
        assert long in lab.toolTip()                     # the tooltip has it whole
        p.resize(1000, 600)                              # taller: room for it all
        assert _process_until(qapp, lambda: lab.format == long + " +2")
    finally:
        p.close()


def test_recolouring_a_hovered_tag_without_a_label_completes_the_sync(qapp):
    """Past the label budget (60) the oldest tags' lines carry no label item; a
    hovered one's colour edit used to read line.label (AttributeError) and abort
    the whole re-sync."""
    from qtpy.QtGui import QColor
    p = _chart(qapp)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        mm, ids = _attach(qapp, p, [(T + 1.0 + i, f"tag {i}") for i in range(70)])
        old = ids[0]                                     # beyond the label budget
        assert getattr(p._marker_lines[old][0], "label", None) is None
        mm.set_highlight(old)
        assert _process_until(qapp, lambda: old in p._hl_base)
        mm.update(old, color="#00ff00")
        mm.update(ids[-1], label="edited after")         # in the same re-sync
        assert _process_until(qapp, lambda: _label(p, ids[-1]).toPlainText()
                              .startswith("edited after"))
        line = p._marker_lines[old][0]                   # still highlighted, in
        assert line.pen.color() == QColor("#00ff00")     # the new colour
        assert line.pen.widthF() == pytest.approx(p._HL_WIDTH)
        assert p._hl_base[old][0].color().name() == "#00ff00"     # the faint base
    finally:
        p.close()


def test_chart_labels_run_top_down_beside_their_line(qapp):
    from qtpy.QtCore import QPointF
    p = _chart(qapp)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        _mm, (a, edge) = _attach(qapp, p, [(T + 50, "pump on"), (T + 0.5, "at edge")])
        _pump(qapp, 0.2)

        def box_and_x(mid):
            line = p._marker_lines[mid][0]
            lab = line.label
            return (lab.mapRectToScene(lab.boundingRect()),
                    line.mapToScene(QPointF(0, 0)).x())

        lab = p._marker_lines[a][0].label
        assert lab.angle == -90
        d = lab.mapToScene(QPointF(100, 0)) - lab.mapToScene(QPointF(0, 0))
        assert abs(d.x()) < 1e-6 and d.y() == pytest.approx(100.0)   # reads downwards
        box, x_line = box_and_x(a)
        assert box.right() <= x_line + 1.0                   # beside it, earlier side
        vb_top = p._pi.vb.mapRectToScene(p._pi.vb.boundingRect()).top()
        assert vb_top <= box.top() < vb_top + 20             # starts near the top
        box, x_line = box_and_x(edge)                        # at the earliest edge it
        assert box.left() >= x_line - 1.0                    # moves to the later side
    finally:
        p.close()


def test_label_with_braces_is_shown_verbatim(qapp):
    """pyqtgraph's own line label str.format()s its text: "T{1}" raised and broke
    the marker sync."""
    p = _chart(qapp)
    try:
        _mm, (a,) = _attach(qapp, p, [(T + 50, "T{1} {value}")])
        assert _label(p, a).toPlainText() == "T{1} {value}"
    finally:
        p.close()


def test_editing_a_label_keeps_the_cluster_suffix_and_tooltip_current(qapp):
    p = _chart(qapp)
    try:
        mm, (a, b) = _attach(qapp, p, [(T + 50.0, "old A"), (T + 50.2, "old B")])
        lb = _label(p, b)
        assert lb.format == "old B +1"
        mm.update(b, label="new B")
        assert _process_until(qapp, lambda: lb.format == "new B +1")
        mm.update(a, label="new A")                          # a folded member
        assert _process_until(qapp, lambda: "new A" in lb.toolTip())
        assert not _label(p, a).isVisible()
    finally:
        p.close()


def _waterfall(qapp, kind, width=600, height=600):
    """A shown waterfall (or spectrum waterfall) framed on T..T+100 in time (Y)."""
    from ferrodac.core.trace import Trace
    from ferrodac.ui.panels import SpectrumWaterfallPanel, WaterfallPanel
    p = WaterfallPanel() if kind == "waterfall" else SpectrumWaterfallPanel()
    p.resize(width, height)
    p.show()
    p.add_source("k", types.SimpleNamespace(name="spec", label="spec", unit="",
                                            dtype="trace"))
    x = np.linspace(1, 50, 32)
    p.set_window(T, T + 100)
    p.feed([types.SimpleNamespace(key="k", t=T + i * 10, partial=False,
                                  value=Trace(x=x, y=np.exp(-((x - 18) ** 2))))
            for i in range(11)])
    p.zoom_time(T, T + 100)
    vb = (p.plot if kind == "waterfall" else p.p_wf).getViewBox()
    assert _process_until(qapp, lambda: T - 10 < vb.viewRange()[1][0] < T + 10)
    return p, vb


def _wf_attach(qapp, p, tags):
    from ferrodac.core.markers import MarkerModel
    mm = MarkerModel()
    ids = [mm.add(t, label) for t, label in tags]
    p.attach_session(types.SimpleNamespace(), mm)
    assert _process_until(qapp, lambda: all(i in p._marker_lines for i in ids))
    return mm, ids


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_waterfall_tags_fold_into_plus_n(qapp, kind):
    p, _vb = _waterfall(qapp, kind)
    try:
        _mm, ids = _wf_attach(qapp, p, [(T + 50.0, "scan A"), (T + 50.2, "scan B"),
                                        (T + 50.4, "scan C"), (T + 80.0, "far away")])
        la, lb, lc, lfar = (p._marker_lines[i].label for i in ids)
        assert _shown(lc) and lc.format == "scan C +2"
        assert not la.isVisible() and not lb.isVisible()
        assert all(n in lc.toolTip() for n in ("scan A", "scan B", "scan C"))
        assert _shown(lfar) and lfar.format == "far away"
        p.zoom_time(T + 49.9, T + 50.5)                       # zoom in: split
        assert _process_until(qapp, lambda: _shown(la) and _shown(lb))
        assert [la.format, lb.format, lc.format] == ["scan A", "scan B", "scan C"]
    finally:
        p.close()


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_waterfall_label_edits_land_in_place(qapp, kind):
    """A waterfall reuses its tag lines across re-syncs; an edited label used to
    stay as first drawn."""
    p, _vb = _waterfall(qapp, kind)
    try:
        mm, (a,) = _wf_attach(qapp, p, [(T + 50.0, "first name")])
        lab = p._marker_lines[a].label
        assert lab.toPlainText() == "first name"
        mm.update(a, label="renamed")
        assert _process_until(qapp, lambda: lab.toPlainText() == "renamed")
    finally:
        p.close()


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_waterfall_long_labels_fit_the_width_and_hang_on_the_right_side(qapp, kind):
    """A centred label longer than a narrow waterfall lost its " +N" on the
    right; it is cut with "…" instead. A label hangs below its line (earlier
    time), above it at the view's earliest (bottom) edge."""
    from qtpy.QtCore import QPointF
    p, vb = _waterfall(qapp, kind, width=260, height=500)
    try:
        long = "bake-out started, heaters 1-4 on, valve C open"
        # "at the bottom" sits ~1 px above the view's earliest edge (the frame is
        # T-5 s..T+105 s): inside one label thickness for any font. At T+0.3 s it was
        # ~22 px up, which is within a 25 px Noto Sans label but not within the
        # thinner label of CI's default font, so the label rightly hung below there.
        _mm, ids = _wf_attach(qapp, p, [(T + 50.0, "short"), (T + 50.2, long),
                                        (T - 4.7, "at the bottom")])
        _settled(qapp, p)
        lab = p._marker_lines[ids[1]].label
        assert lab.format.endswith("… +1")                   # cut, the +N kept
        clip = vb.mapRectToScene(vb.boundingRect())
        box = _scene_box(lab)
        assert clip.left() - 0.5 <= box.left() and box.right() <= clip.right() + 0.5
        line = p._marker_lines[ids[1]]
        assert box.top() >= line.mapToScene(QPointF(0, 0)).y() - 1.0   # below it
        bottom = p._marker_lines[ids[2]]                      # at the earliest edge:
        bbox = _scene_box(bottom.label)                       # above its line
        assert _shown(bottom.label)
        assert bbox.bottom() <= bottom.mapToScene(QPointF(0, 0)).y() + 1.0
    finally:
        p.close()


# -- tag lines behind the curves, labels on top, a subtle pen -----------------
# User request (2026-12-14): "the lines tags generate should be behind the chart
# lines, and maybe a little more decent".

def _qt():
    from qtpy.QtCore import Qt
    return Qt


def _drawn_above(a, b) -> bool:
    """Whether scene item ``a`` is painted over ``b``: Qt's stacking order, as the
    scene lists its items topmost first (z only orders siblings, and a child is
    stacked with its parent, so the z values alone do not tell)."""
    items = a.scene().items(_qt().SortOrder.DescendingOrder)
    return items.index(a) < items.index(b)


def _curve_items(p):
    return [c.curve for c in p._curves.values()]          # the drawn PlotCurveItems


def _add_curve(qapp, p, key, y):
    p.add_source(key, types.SimpleNamespace(name=key, label=key, unit="", dtype="float"))
    p.set_window_curve(key, T + np.arange(0, 100, 0.1), y)
    qapp.processEvents()


def _drag(qapp, p, t0, t1, y):
    """Drag with the mouse along the chart from (t0, y) to (t1, y), view coordinates:
    hover first (pyqtgraph picks the drag item from the hover), then press, move,
    release, 20 ms apart (pyqtgraph drops mouse moves closer than its rate limit)."""
    from qtpy.QtCore import QEvent, QPointF
    from qtpy.QtGui import QMouseEvent
    Qt = _qt()
    view, vb = p.plot, p._pi.vb
    vp = view.viewport()

    def at(t):
        return QPointF(view.mapFromScene(vb.mapViewToScene(QPointF(t, y))))

    def send(kind, pos, button, buttons):
        qapp.sendEvent(vp, QMouseEvent(kind, pos, view.mapToGlobal(pos), button, buttons,
                                       Qt.KeyboardModifier.NoModifier))
        _pump(qapp, 0.02)

    none, left = Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
    a, b = at(t0), at(t1)
    send(QEvent.Type.MouseMove, a, none, none)
    send(QEvent.Type.MouseButtonPress, a, left, left)
    for i in range(1, 11):
        send(QEvent.Type.MouseMove, a + (b - a) * (i / 10), none, left)
    send(QEvent.Type.MouseButtonRelease, b, left, none)


@pytest.mark.parametrize("ramp_before_tags", [True, False])
def test_tag_lines_lie_behind_the_curves_and_their_labels_on_top(qapp, ramp_before_tags):
    """Every curve is drawn over every tag line, and every tag label over every
    curve, whichever came first (pyqtgraph stacks equal z by insertion order, so
    a tag added after its curves lay on top of them): the chart's flat curve is
    added before the tags, the ramp before or after them. A line behind a curve
    still drags to retime its tag, also where the curve crosses it, once the tag
    lock is off (tests/test_tag_lock.py: locked, the same drag pans the view)."""
    from ferrodac.ui.taglock import tag_lock
    p = _chart(qapp)                                      # a flat curve at y = 1
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        if ramp_before_tags:
            _add_curve(qapp, p, "dev/b", np.linspace(0.5, 1.5, 1000))
        mm, (a, b) = _attach(qapp, p, [(T + 30, "pump on"), (T + 60, "valve open")])
        if not ramp_before_tags:
            _add_curve(qapp, p, "dev/b", np.linspace(0.5, 1.5, 1000))
        _settled(qapp, p)
        for mid in (a, b):
            line = p._marker_lines[mid][0]
            assert _shown(line.label)
            for curve in _curve_items(p):
                assert _drawn_above(curve, line), "a tag line over a curve"
                assert _drawn_above(line.label, curve), "a curve over a tag label"
        p.plot.setYRange(0, 2, padding=0)
        tag_lock().set_locked(False)
        _drag(qapp, p, T + 30, T + 40, 1.0)                # where dev/a crosses it
        assert _process_until(qapp, lambda: abs(mm.get(a).t - (T + 40)) < 0.5)
    finally:
        tag_lock().set_locked(True)
        p.close()


def test_hovering_a_tag_brings_its_line_over_the_curves_and_back(qapp):
    """The Events card hover lifts the tag's line over the curves and the other
    labels (opaque, solid, 3 px) and its label over its line; leaving the card puts
    the faint dashed line back behind the curves."""
    p = _chart(qapp)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        mm, (a, b) = _attach(qapp, p, [(T + 30, "pump on"), (T + 34, "valve open")])
        _settled(qapp, p)
        line, other = p._marker_lines[a][0], p._marker_lines[b][0]
        base = _pen_look(line.pen)
        _assert_subtle(line.pen, "#ffd54f")
        curves = _curve_items(p)
        mm.set_highlight(a)
        assert line.pen.widthF() == pytest.approx(p._HL_WIDTH)
        assert line.pen.style() == _qt().PenStyle.SolidLine
        assert line.pen.color().alpha() == 255
        assert all(_drawn_above(line, c) for c in curves)
        assert _drawn_above(line, other.label)              # over its neighbour's label
        assert _drawn_above(line.label, line)               # its own label over it
        mm.set_highlight("")
        assert _pen_look(line.pen) == base                   # the subtle pen restored
        assert all(_drawn_above(c, line) for c in curves)
        assert all(_drawn_above(line.label, c) for c in curves)
    finally:
        p.close()


def _pen_look(pen):
    """What a pen draws (pyqtgraph sets the join style of a line's pen as it paints)."""
    return (pen.widthF(), pen.color().rgba(), pen.style(), list(pen.dashPattern()))


def _assert_subtle(pen, rgb, opaque=False):
    """Thin and sparsely dashed in the tag's colour; about half opaque, or opaque
    (``opaque``: a waterfall's line, over its heatmap)."""
    Qt = _qt()
    assert pen.color().name() == rgb                         # the tag's own colour
    assert pen.widthF() <= 1.0
    if opaque:
        assert pen.color().alpha() == 255
    else:
        assert 0.45 * 255 <= pen.color().alpha() <= 0.65 * 255   # about half opaque
    assert pen.style() == Qt.PenStyle.CustomDashLine
    dash, gap = pen.dashPattern()
    assert gap >= dash                                       # sparser than DashLine (4, 2)


@pytest.mark.parametrize("kind", ["chart", "waterfall", "specwf"])
def test_tag_lines_are_thin_faint_and_sparsely_dashed(qapp, kind):
    """A thin, half-transparent, sparsely dashed line in the tag's colour, also
    after a colour edit; the label's text stays opaque. On a waterfall the line
    stays over the heatmap (an opaque image would hide it), its label over it,
    and is opaque: a translucent line there blends into the bright bands."""
    from qtpy.QtGui import QColor
    if kind == "chart":
        p = _chart(qapp)
        mm, (a,) = _attach(qapp, p, [(T + 50, "pump on")])
        line = p._marker_lines[a][0]
    else:
        p, _vb = _waterfall(qapp, kind)
        mm, (a,) = _wf_attach(qapp, p, [(T + 50, "pump on")])
        line = p._marker_lines[a]
    try:
        _assert_subtle(line.pen, "#ffd54f", opaque=kind != "chart")
        mm.update(a, color="#4dabf7")
        assert _process_until(qapp, lambda: line.pen.color().name() == "#4dabf7")
        _assert_subtle(line.pen, "#4dabf7", opaque=kind != "chart")
        assert line.label.textItem.defaultTextColor() == QColor("#4dabf7")
        if kind != "chart":
            assert _drawn_above(line, p.img) and _drawn_above(line.label, line)
    finally:
        p.close()


def test_folded_labels_stay_on_top_and_go_with_their_lines(qapp):
    """The label is its line's sibling now (so it can be drawn over the curves
    while the line is behind them): it still folds into "+N", follows its line when
    a re-sync retimes it (signals blocked), and leaves the plot with it."""
    from qtpy.QtCore import QPointF
    p = _chart(qapp)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        mm, (a, b, c, far) = _attach(qapp, p, [
            (T + 50.0, "valve A"), (T + 50.2, "valve B"), (T + 50.4, "valve C"),
            (T + 80.0, "far away")])
        _add_curve(qapp, p, "dev/late", np.linspace(0.5, 1.5, 1000))   # after the tags
        _settled(qapp, p)
        la, lb, lc, lfar = (_label(p, m) for m in (a, b, c, far))
        assert _shown(lc) and lc.format == "valve C +2"
        assert not la.isVisible() and not lb.isVisible()
        assert "valve A" in lc.toolTip()
        assert _shown(lfar) and lfar.format == "far away"
        for lab in (lc, lfar):
            assert all(_drawn_above(lab, cv) for cv in _curve_items(p))

        def beside(mid):                       # the label's edge at its line's x
            line = p._marker_lines[mid][0]
            box = _scene_box(line.label)
            return abs(box.right() - line.mapToScene(QPointF(0, 0)).x()) < 1.5

        assert beside(far)
        mm.move(far, T + 70.0)                 # a re-sync retimes the reused line
        assert _process_until(qapp, lambda: abs(_label(p, far).line.value()
                                                - (T + 70.0)) < 1e-6)
        assert _label(p, far) is lfar and beside(far)
        mm.set_hidden(c)                       # the shown label's tag goes away:
        assert _process_until(qapp, lambda: c not in p._marker_lines)
        assert lc.scene() is None              # its label left with its line
        assert _shown(lb) and lb.format == "valve B +1"
    finally:
        p.close()


def test_recording_span_edges_are_drawn_like_tag_lines(qapp):
    """A finished recording's span on a chart (its tint behind the curves) has the
    tag lines' thin, faint, sparse edges in the tag's colour, also after a colour
    edit: they were the loudest tag-made lines on the chart, opaque and densely
    dashed, and a live recording's faint line turned into them as it ended."""
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.core.tag import RECORDING
    p = _chart(qapp)
    try:
        mm = MarkerModel()
        rec = mm.add(T + 30, kind=RECORDING, label="REC", t_end=T + 60)
        p.attach_session(SessionClock(), mm)
        assert _process_until(qapp, lambda: rec in p._marker_lines)
        reg, kind = p._marker_lines[rec]
        assert kind == "region"
        for edge in reg.lines:
            _assert_subtle(edge.pen, "#ff6b6b")             # a recording's colour
        mm.update(rec, color="#4dabf7")
        assert _process_until(qapp, lambda: all(e.pen.color().name() == "#4dabf7"
                                                for e in reg.lines))
        assert p._marker_lines[rec][0] is reg               # restyled in place
        for edge in reg.lines:
            _assert_subtle(edge.pen, "#4dabf7")
    finally:
        p.close()


def test_a_tag_hidden_while_hovered_comes_back_unhighlighted(qapp):
    """Hover a tag's card, hide the tag, leave the card, show the tag again and
    edit its colour: its line is the plain faint one behind the curves. The hover
    kept the removed line's base pen, and the colour edit took the line for a
    hovered one: 3 px, opaque and solid on top, with nothing hovered."""
    p = _chart(qapp)
    try:
        p.plot.setXRange(T, T + 100, padding=0)
        mm, (a, b) = _attach(qapp, p, [(T + 30, "pump on"), (T + 60, "vent")])
        _settled(qapp, p)
        mm.set_highlight(a)
        assert p._marker_lines[a][0].pen.widthF() == pytest.approx(p._HL_WIDTH)
        mm.set_hidden(a)
        assert _process_until(qapp, lambda: a not in p._marker_lines)
        mm.set_highlight("")
        mm.set_hidden(a, False)
        assert _process_until(qapp, lambda: a in p._marker_lines)
        mm.update(a, color="#4dabf7")
        line = p._marker_lines[a][0]
        assert _process_until(qapp, lambda: line.pen.color().name() == "#4dabf7")
        _settled(qapp, p)
        _assert_subtle(line.pen, "#4dabf7")
        assert p._hl_mid == "" and p._hl_base == {}
        other = p._marker_lines[b][0]                       # never hovered
        assert (line.zValue(), line.label.zValue()) == (other.zValue(),
                                                        other.label.zValue())
        assert all(_drawn_above(c, line) for c in _curve_items(p))
    finally:
        p.close()
