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


def _chart(qapp):
    """A shown 1000 px chart framed on T..T+100 (~9 px per second)."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(1000, 400)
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
        _pump(qapp, 0.3)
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


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_waterfall_tags_fold_into_plus_n(qapp, kind):
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.trace import Trace
    from ferrodac.ui.panels import SpectrumWaterfallPanel, WaterfallPanel
    p = WaterfallPanel() if kind == "waterfall" else SpectrumWaterfallPanel()
    try:
        p.resize(600, 600)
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
        mm = MarkerModel()
        ids = [mm.add(T + 50.0, "scan A"), mm.add(T + 50.2, "scan B"),
               mm.add(T + 50.4, "scan C"), mm.add(T + 80.0, "far away")]
        p.attach_session(types.SimpleNamespace(), mm)
        assert _process_until(qapp, lambda: all(i in p._marker_lines for i in ids))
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
