"""A log Y axis labels at least two ticks at every zoom level (2026-12-16 report:
"when you zoom into the y scale on a log plot you can zoom in between the ticks,
which leads to not seeing any y scale at all anymore").

pyqtgraph's log axis labels whole decades, and the 1..9 multiples only when no
decade tick level fits; a view between two multiples (2.1e-7..2.9e-7 mbar) drew
no label at all, and a view about two decades tall printed all 18 multiples over
each other. ferrodac.ui.logticks picks the ticks instead (decades across two or
more decades; 1-2-5, 1..9, then mantissa steps 0.5, 0.2, 0.1 ... below that) and
panels._LogAxis puts it on the value axis of the chart, the spectrum and the
spectrum over a waterfall. The labels keep pyqtgraph's log style (10⁻⁷, 2·10⁻⁷),
finer ones get the digits their step needs (2.35·10⁻⁷). Linear axes are
pyqtgraph's own."""
import gc
import math
import types

import numpy as np
import pytest

from ferrodac.ui.logticks import log_tick_text, log_ticks

TEXT_PX = 13.0          # a tick label's height as pyqtgraph measures it (0.8 × line)

# (lo, hi) in data units: inside one decade, between two whole multiples, far
# inside a decade, across a decade boundary, one exact decade, just under two
NARROW = [
    (1.5e-7, 9e-7),
    (2.1e-7, 2.9e-7),
    (2.31e-7, 2.36e-7),
    (2.3341e-7, 2.3349e-7),
    (9.7e-8, 1.03e-7),
    (1e-7, 1e-6),
    (1.2e-7, 9.5e-6),
    (2.0e-3, 3.5e-3),
    (0.9, 1.3),
    (1.2e3, 1.9e3),
]
WIDE = [(1e-9, 1e-4), (1e-9, 1e-6), (5e-8, 5e-6), (1e-30, 1e10)]


def _labels(lo, hi, length_px):
    levels = log_ticks(math.log10(lo), math.log10(hi), length_px, TEXT_PX)
    assert levels, (lo, hi, length_px)
    step, values = levels[0]
    return values, [log_tick_text(v, step) for v in values], levels


# -- the tick choice (Qt-free) ------------------------------------------------------

@pytest.mark.parametrize("length_px", [120, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), NARROW + WIDE)
def test_at_least_two_distinct_labels_inside_the_view(lo, hi, length_px):
    values, texts, _ = _labels(lo, hi, length_px)
    a, b = math.log10(lo), math.log10(hi)
    edge = (0.5 * TEXT_PX + 1.0) * (b - a) / length_px     # a label there is clipped
    assert len(values) >= 2, texts
    assert all(a + edge <= v <= b - edge for v in values), texts
    assert values == sorted(values)
    assert len(set(texts)) == len(texts), texts               # neighbours never read alike
    assert all(texts), texts


@pytest.mark.parametrize("length_px", [120, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), WIDE)
def test_two_decades_or_more_label_only_decades(lo, hi, length_px):
    values, texts, _ = _labels(lo, hi, length_px)
    assert all(v == round(v) for v in values), texts          # whole decades only
    assert all("·" not in t for t in texts), texts


@pytest.mark.parametrize("length_px", [120, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), NARROW)
def test_labels_never_crowd(lo, hi, length_px):
    """Consecutive labels stay at least 1.2 label heights apart (the coarsest set
    that still shows two may sit closer only on an axis too short for any other)."""
    values, texts, _ = _labels(lo, hi, length_px)
    px = length_px / (math.log10(hi) - math.log10(lo))
    gaps = [(b - a) * px for a, b in zip(values, values[1:], strict=False)]
    assert min(gaps) >= 1.2 * TEXT_PX or len(values) == 2, (texts, gaps)


def test_a_view_between_two_multiples_labels_mantissa_steps():
    """The report's case: 2.1e-7..2.9e-7 mbar holds no decade and no whole multiple."""
    _, texts, _ = _labels(2.1e-7, 2.9e-7, 330)
    assert texts == ["2.2·10⁻⁷", "2.4·10⁻⁷", "2.6·10⁻⁷", "2.8·10⁻⁷"]
    _, texts, _ = _labels(2.3341e-7, 2.3349e-7, 330)
    assert texts == ["2.3342·10⁻⁷", "2.3344·10⁻⁷", "2.3346·10⁻⁷", "2.3348·10⁻⁷"]


def test_a_taller_axis_labels_a_finer_step():
    _, short, _ = _labels(2.1e-7, 2.9e-7, 150)
    _, tall, _ = _labels(2.1e-7, 2.9e-7, 850)
    assert len(tall) > len(short) >= 2
    assert "2.5·10⁻⁷" in tall


def test_minor_ticks_are_unlabelled_and_never_double_a_label():
    for lo, hi in NARROW + WIDE:
        values, _, levels = _labels(lo, hi, 330)
        for step, minor in levels[1:]:
            assert step is None                       # no text on a minor level
            assert not set(np.round(minor, 9)) & set(np.round(values, 9))
            a, b = math.log10(lo), math.log10(hi)
            assert all(a - 1e-9 <= v <= b + 1e-9 for v in minor)


def test_a_decade_view_keeps_its_2_to_9_minor_ticks():
    _, _, levels = _labels(1e-9, 1e-4, 330)
    assert len(levels) == 2
    minor = levels[1][1]
    assert any(abs(v - (-8 + math.log10(2))) < 1e-9 for v in minor)
    assert any(abs(v - (-8 + math.log10(9))) < 1e-9 for v in minor)


def test_degenerate_views_draw_nothing_and_never_raise():
    assert log_ticks(-7.0, -7.0, 300, TEXT_PX) == []
    assert log_ticks(float("nan"), -6.0, 300, TEXT_PX) == []
    assert log_ticks(-7.0, float("inf"), 300, TEXT_PX) == []
    assert log_ticks(-7.0, -6.0, 0, TEXT_PX) == []
    # a view panned far past any double: labels in log10, no overflow
    levels = log_ticks(395.0, 405.0, 300, TEXT_PX)
    texts = [log_tick_text(v, levels[0][0]) for v in levels[0][1]]
    assert "10⁴⁰⁰" in texts
    assert log_ticks(-1e6, 1e6, 300, TEXT_PX)            # absurd zoom-out: still ticks


def test_label_text_keeps_pyqtgraphs_log_style():
    """Decades and whole multiples read exactly as pyqtgraph's log axis wrote them;
    finer labels carry the digits their step needs, plain decimals 1e-4..9.x."""
    assert log_tick_text(-7.0) == "10⁻⁷"
    assert log_tick_text(math.log10(2e-7)) == "2·10⁻⁷"
    assert log_tick_text(math.log10(2e3)) == "2·10³"
    assert log_tick_text(0.0) == "1"
    assert log_tick_text(-3.0) == "0.001"
    assert log_tick_text(math.log10(2e-3)) == "0.002"
    assert log_tick_text(math.log10(2.3e-7), 0.1) == "2.3·10⁻⁷"
    assert log_tick_text(math.log10(2.3e-7), 0.5) == "2.3·10⁻⁷"
    assert log_tick_text(math.log10(2.5e-7), 0.5) == "2.5·10⁻⁷"
    assert log_tick_text(math.log10(2.0e-7), 0.5) == "2.0·10⁻⁷"
    assert log_tick_text(math.log10(2.335e-7), 0.005) == "2.335·10⁻⁷"
    assert log_tick_text(math.log10(2.5e-3), 0.5) == "0.0025"
    assert log_tick_text(-7.0, 0.01) == "10⁻⁷"                 # a decade reads as one
    assert log_tick_text(math.log10(9.99e-8), 0.1) == "10⁻⁷"   # rounds up a decade
    assert log_tick_text(float("nan")) == ""


@pytest.mark.ui
def test_label_text_matches_pyqtgraph_for_decades_and_multiples(qapp):
    import pyqtgraph as pg
    axis = pg.AxisItem("left")
    for k in range(-14, 8):
        for s in range(1, 10):
            v = k + math.log10(s)
            assert log_tick_text(v) == axis.logTickStrings([v], 1.0, None)[0], (k, s)


# -- on the panels (Qt) -----------------------------------------------------------

def _drawn(axis):
    """The tick label texts the axis paints now."""
    from qtpy.QtGui import QPainter, QPixmap
    pm = QPixmap(4, 4)
    painter = QPainter(pm)
    try:
        specs = axis.generateDrawSpecs(painter)
    finally:
        painter.end()
    assert specs is not None
    return [text for _rect, _flags, text in specs[2]]


def _value(text, axis):
    """The data value a label names (an SI-prefixed axis writes it scaled)."""
    sup = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
    if "10" in text and ("·" in text or text.startswith("10") and len(text) > 2):
        mant, _, power = text.rpartition("10")
        v = float(mant.rstrip("·") or 1.0) * 10.0 ** int(power.translate(sup))
    else:
        v = float(text)
    return v / axis.autoSIPrefixScale


def _settle(qapp):
    for _ in range(3):                  # the axis re-sizes to its labels, then lays out
        qapp.processEvents()


@pytest.fixture
def shown(qapp):
    """``shown(panel, w, h)`` shows a panel at w × h px for the test; every panel
    shown is closed and deleted when the test ends (none repaints in later tests)."""
    from qtpy.QtCore import QCoreApplication, QEvent
    made = []

    def show(panel, w, h):
        panel.resize(w, h)
        panel.show()
        made.append(panel)
        return panel

    yield show
    for panel in made:
        panel.close()
        panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _log_chart(qapp, shown):
    """A shown log chart in mbar with a pump-down to a 2.33e-7 mbar plateau."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("g/p", types.SimpleNamespace(name="p", label="p", unit="mbar",
                                              dtype="float"))
    assert p._logy                                       # pressure → log by default
    shown(p, 640, 400)
    t = np.arange(600.0)
    y = 2.333e-7 * (1 + 0.006 * np.sin(t / 7.0)) + 3e-4 * np.exp(-t / 30.0)
    p.feed([Reading("g", "p", 1.7e9 + float(ti), float(yi))
            for ti, yi in zip(t, y, strict=True)])
    _settle(qapp)
    return p


@pytest.mark.ui
@pytest.mark.parametrize(("lo", "hi"), [(1.5e-7, 9e-7), (2.1e-7, 2.9e-7), (2.31e-7, 2.36e-7),
                                        (2.3341e-7, 2.3349e-7), (9.7e-8, 1.03e-7)])
def test_a_log_chart_zoomed_inside_a_decade_shows_two_labels(qapp, shown, lo, hi):
    p = _log_chart(qapp, shown)
    p.plot.setYRange(math.log10(lo), math.log10(hi), padding=0)
    _settle(qapp)
    axis = p.plot.getAxis("left")
    texts = _drawn(axis)
    assert len(texts) >= 2, texts
    assert len(set(texts)) == len(texts), texts
    assert all(lo <= _value(t, axis) <= hi for t in texts), texts


@pytest.mark.ui
@pytest.mark.parametrize(("lo", "hi"), [(1e-9, 1e-4), (1e-9, 1e-6), (5e-8, 5e-6)])
def test_a_log_chart_over_decades_labels_only_decades(qapp, shown, lo, hi):
    """Two decades or more read as decades: no 1..9 multiples printed over each
    other (5e-8..5e-6 printed 17 of them on a 400 px chart before)."""
    p = _log_chart(qapp, shown)
    p.plot.setYRange(math.log10(lo), math.log10(hi), padding=0)
    _settle(qapp)
    texts = _drawn(p.plot.getAxis("left"))
    assert len(texts) >= 2, texts
    assert all("·" not in t for t in texts), texts


@pytest.mark.ui
def test_wheel_zooming_the_y_axis_never_loses_the_labels(qapp, shown):
    """The report's gesture: the wheel over the Y axis of a log chart, notch by notch
    from five decades down to a few per mille of one; every step keeps two labels."""
    from qtpy.QtCore import QPointF
    p = _log_chart(qapp, shown)
    axis = p.plot.getAxis("left")
    vb = p._pi.vb
    p.plot.setYRange(-9.0, -4.0, padding=0)
    _settle(qapp)
    size = axis.size()
    for notch in range(32):
        at = axis.mapToScene(QPointF(0.5 * size.width(), 0.42 * size.height()))
        ev = types.SimpleNamespace(delta=lambda: 120, pos=lambda a=at: axis.mapFromScene(a),
                                   scenePos=lambda a=at: a,
                                   accept=lambda: None, ignore=lambda: None)
        axis.wheelEvent(ev)
        _settle(qapp)
        y0, y1 = vb.viewRange()[1]
        texts = _drawn(axis)
        assert len(texts) >= 2, (notch, 10 ** y0, 10 ** y1, texts)
        assert len(set(texts)) == len(texts), (notch, texts)
    assert vb.viewRange()[1][1] - vb.viewRange()[1][0] < 0.01   # zoomed far in


@pytest.mark.ui
def test_a_linear_chart_axis_is_pyqtgraphs_own(qapp, shown):
    import pyqtgraph as pg
    p = _log_chart(qapp, shown)
    p.apply_config({"logy": False})
    axis = p.plot.getAxis("left")
    plain = pg.AxisItem("left")
    for lo, hi, size in [(0.0, 1.0, 300), (-3.5, 12.25, 500), (2.3e-7, 2.4e-7, 200)]:
        ours = axis.tickValues(lo, hi, size)
        want = plain.tickValues(lo, hi, size)
        assert ours == want
        for (spacing, values), (_s, _v) in zip(ours, want, strict=True):
            assert axis.tickStrings(values, 1.0, spacing) == \
                plain.tickStrings(values, 1.0, spacing)


@pytest.mark.ui
def test_spectrum_panels_log_axis_labels_inside_a_decade(qapp, shown):
    from ferrodac.ui.panels import SpectrumPanel, SpectrumWaterfallPanel
    sp = shown(SpectrumPanel(), 640, 400)
    swf = shown(SpectrumWaterfallPanel(), 640, 700)
    _settle(qapp)
    for plot in (sp.plot.getPlotItem(), swf.p_spec):
        plot.setYRange(math.log10(2.1e-9), math.log10(2.9e-9), padding=0)
    _settle(qapp)
    for axis in (sp.plot.getAxis("left"), swf.p_spec.getAxis("left")):
        texts = _drawn(axis)                  # (the spectrum's own auto SI prefix
        assert len(texts) >= 2, texts         # may write 2.2 on an "(x1e-09)" axis)
        assert len(set(texts)) == len(texts), texts
        assert all(2.1e-9 <= _value(t, axis) <= 2.9e-9 for t in texts), texts
