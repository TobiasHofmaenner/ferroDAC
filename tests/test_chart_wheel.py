"""The mouse wheel over a time chart zooms TIME only, and a drag over it pans TIME only
(DESIGN §22.3, the v1.4.0 hub-load report: the whole line vanished). pyqtgraph's
plot-area wheel zooms X and Y about the cursor and its pan drag moves X and Y; both turn
Y autorange off, so on a trending signal a curve left the frozen Y view. The chart's
view box (panels._TimeViewBox) moves X only over the plot and Y keeps autoranging; the
wheel or a drag over the Y axis still zooms / pans Y, over the time axis X; the
rubber-band mouse mode is pyqtgraph's; the zoom re-query and the X-link fire as before.
The scenarios with the hub, the zoom re-queries and a pump-down are
test_chart_hub_flicker.py::test_a_wheel_zoom_keeps_every_curve_in_the_y_view and
::test_a_drag_keeps_every_curve_in_the_y_view."""
import types

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytestmark = pytest.mark.ui

T0 = 1_700_000_000.0


def _chart(qapp):
    """A shown ChartPanel (linear Y) with two curves a decade apart over 1000 s, both
    falling — a pump-down's shape — drawn and autoranged on both axes."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(800, 400)
    for k in ("a", "b"):
        p.add_source(f"dev/{k}", types.SimpleNamespace(unit="", name=k, label=k))
    p.apply_config({"logy": False})
    p.show()
    t = T0 + np.arange(1000.0)
    p.feed([Reading("dev", k, float(ti), float(s * (1000.0 - (ti - T0))))
            for ti in t for k, s in (("a", 1.0), ("b", 10.0))])
    qapp.processEvents()
    p._pi.vb.updateAutoRange()
    return p


def _event(pos, scene_pos=None, delta=120):
    """What pyqtgraph's wheel handlers read off a QGraphicsSceneWheelEvent."""
    return types.SimpleNamespace(delta=lambda: delta, pos=lambda: pos,
                                 scenePos=lambda: scene_pos,
                                 accept=lambda: None, ignore=lambda: None)


def _drag(dx_px, dy_px=0.0, *, at, scene_at=None, button=None, finish=False):
    """What pyqtgraph's drag handlers read off a MouseDragEvent: one mouse move of
    `dx_px` pixels to the right (the view moves toward the past) and `dy_px` down,
    from `at` (item coordinates); `scene_at` = where the button went down (the
    AxisItem asks)."""
    import pyqtgraph as pg
    from qtpy.QtCore import Qt
    last = pg.Point(at)
    pos = last + pg.Point(dx_px, dy_px)
    btn = Qt.MouseButton.LeftButton if button is None else button
    return types.SimpleNamespace(
        button=lambda: btn, pos=lambda: pos, lastPos=lambda: last,
        buttonDownPos=lambda *_: last, buttonDownScenePos=lambda *_: scene_at,
        screenPos=lambda: pos, lastScreenPos=lambda: last,
        isStart=lambda: False, isFinish=lambda: finish,
        accept=lambda: None, ignore=lambda: None)


def _over(axis):
    """The scene point at the middle of an axis strip (its bounding rect also spans
    the grid lines across the plot, so not its centre)."""
    from qtpy.QtCore import QPointF
    size = axis.size()
    return axis.mapToScene(QPointF(0.5 * size.width(), 0.5 * size.height()))


def _in_y_view(p, key):
    """Points of `key` pyqtgraph paints inside the current X and Y view."""
    (x0, x1), (y0, y1) = p._pi.vb.viewRange()
    x, y = p._curves[key].getData()
    x, y = np.asarray(x, dtype="f8"), np.asarray(y, dtype="f8")
    return int(((x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)).sum())


def test_the_wheel_over_the_plot_zooms_time_only_and_y_keeps_autoranging(qapp):
    from qtpy.QtCore import QPointF
    p = _chart(qapp)
    vb = p._pi.vb
    (x0, x1), (y0, y1) = vb.viewRange()
    masks = []
    vb.sigRangeChangedManually.connect(masks.append)
    cx, cy = T0 + 500.0, 0.5 * (y0 + y1)
    for _ in range(8):                                   # 8 notches about the cursor
        vb.wheelEvent(_event(vb.mapFromView(QPointF(cx, cy))))
    qapp.processEvents()
    vb.updateAutoRange()
    (a, b), _ = vb.viewRange()
    assert b - a < 0.2 * (x1 - x0)                       # time zoomed in about the cursor
    assert a < cx < b
    assert vb.autoRangeEnabled()[1]                      # Y still follows the curves
    assert masks and all(m == [True, False] for m in masks)
    for key in ("dev/a", "dev/b"):                       # both curves still in view
        assert _in_y_view(p, key) > 10, key


def test_the_wheel_over_the_y_axis_zooms_y(qapp):
    p = _chart(qapp)
    vb = p._pi.vb
    (x0, x1), (y0, y1) = vb.viewRange()
    axis = p.plot.getAxis("left")
    at = _over(axis)                                     # over the axis, not the plot
    assert not vb.sceneBoundingRect().contains(at)
    axis.wheelEvent(_event(axis.mapFromScene(at), scene_pos=at))
    qapp.processEvents()
    (a, b), (c, d) = vb.viewRange()
    assert (a, b) == pytest.approx((x0, x1))             # time untouched
    assert d - c < y1 - y0                               # Y zoomed in
    assert not vb.autoRangeEnabled()[1]                  # the user set Y: it holds


def test_the_wheel_over_the_time_axis_zooms_time(qapp):
    p = _chart(qapp)
    vb = p._pi.vb
    (x0, x1), (y0, y1) = vb.viewRange()
    axis = p.plot.getAxis("bottom")
    at = _over(axis)
    assert not vb.sceneBoundingRect().contains(at)
    axis.wheelEvent(_event(axis.mapFromScene(at), scene_pos=at))
    qapp.processEvents()
    (a, b), _ = vb.viewRange()
    assert b - a < x1 - x0
    assert vb.autoRangeEnabled()[1]


def test_a_plot_wheel_still_re_queries_and_moves_the_linked_charts(qapp):
    """The wheel's X zoom is a manual gesture as before: the zoom re-query (on_zoom,
    leading edge of the 150 ms throttle) and the X-link broadcast (on_x_range) fire
    with the new time range."""
    from qtpy.QtCore import QPointF
    p = _chart(qapp)
    vb = p._pi.vb
    zooms, links = [], []
    p.on_zoom = lambda a, b: zooms.append((a, b))
    p.on_x_range = lambda a, b: links.append((a, b))
    (_x0, _x1), (y0, y1) = vb.viewRange()
    vb.wheelEvent(_event(vb.mapFromView(QPointF(T0 + 500.0, 0.5 * (y0 + y1)))))
    qapp.processEvents()
    (a, b), _ = vb.viewRange()
    assert zooms == [(a, b)] and links == [(a, b)]


def test_a_drag_over_the_plot_pans_time_only_and_y_keeps_autoranging(qapp):
    """A left-drag (and a middle-drag) over the plot pans time; Y is not touched and
    keeps autoranging, so both curves stay in view (pyqtgraph's pan moved Y too and
    froze it)."""
    from qtpy.QtCore import Qt
    p = _chart(qapp)
    vb = p._pi.vb
    for _ in range(4):                                    # zoom in first: room to pan
        vb.wheelEvent(_event(vb.boundingRect().center()))
    qapp.processEvents()
    vb.updateAutoRange()
    (a0, b0), _ = vb.viewRange()
    masks = []
    vb.sigRangeChangedManually.connect(masks.append)
    for button in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
        vb.mouseDragEvent(_drag(40.0, at=vb.boundingRect().center(), button=button))
    qapp.processEvents()
    vb.updateAutoRange()
    (a, b), _ = vb.viewRange()
    assert a < a0 and b < b0                              # time panned toward the past
    assert b - a == pytest.approx(b0 - a0)                # a pan, not a zoom
    assert vb.autoRangeEnabled()[1]                       # Y still follows the curves
    assert len(masks) == 2
    for key in ("dev/a", "dev/b"):
        assert _in_y_view(p, key) > 10, key


def test_a_drag_over_the_y_axis_pans_y(qapp):
    p = _chart(qapp)
    vb = p._pi.vb
    (x0, x1), (y0, y1) = vb.viewRange()
    axis = p.plot.getAxis("left")
    at = _over(axis)
    assert not vb.sceneBoundingRect().contains(at)
    axis.mouseDragEvent(_drag(0.0, 30.0, at=vb.mapFromScene(at), scene_at=at))
    qapp.processEvents()
    (a, b), (c, d) = vb.viewRange()
    assert (a, b) == pytest.approx((x0, x1))             # time untouched
    assert (c, d) != pytest.approx((y0, y1))             # Y panned
    assert d - c == pytest.approx(y1 - y0)
    assert not vb.autoRangeEnabled()[1]                  # the user set Y: it holds


def test_the_rubber_band_mouse_mode_stays_pyqtgraphs(qapp):
    """In the rubber-band mouse mode (the view box menu's 1-button mode) a left-drag
    still draws the zoom box; it does not pan."""
    p = _chart(qapp)
    vb = p._pi.vb
    vb.setMouseMode(vb.RectMode)
    (x0, x1), _ = vb.viewRange()
    vb.mouseDragEvent(_drag(40.0, at=vb.boundingRect().center()))
    qapp.processEvents()
    (a, b), _ = vb.viewRange()
    assert (a, b) == pytest.approx((x0, x1))
    assert vb.rbScaleBox.isVisible()


def test_a_plot_drag_still_re_queries_and_moves_the_linked_charts(qapp):
    p = _chart(qapp)
    vb = p._pi.vb
    zooms, links = [], []
    p.on_zoom = lambda a, b: zooms.append((a, b))
    p.on_x_range = lambda a, b: links.append((a, b))
    vb.mouseDragEvent(_drag(40.0, at=vb.boundingRect().center()))
    qapp.processEvents()
    (a, b), _ = vb.viewRange()
    assert zooms == [(a, b)] and links == [(a, b)]
