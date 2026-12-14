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
        assert p._hl_base[old][0].color() == QColor("#00ff00")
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
        _mm, ids = _wf_attach(qapp, p, [(T + 50.0, "short"), (T + 50.2, long),
                                        (T + 0.3, "at the bottom")])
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
