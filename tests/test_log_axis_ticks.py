"""A log Y axis labels at least two ticks at every zoom level (2026-12-16 report:
"when you zoom into the y scale on a log plot you can zoom in between the ticks,
which leads to not seeing any y scale at all anymore").

pyqtgraph's log axis labels whole decades, and the 1..9 multiples only when no
decade tick level fits; a view between two multiples (2.1e-7..2.9e-7 mbar) drew
no label at all, and a view about two decades tall printed all 18 multiples over
each other. ferrodac.ui.logticks picks the ticks instead (decades across three or
more decades; below that, per decade of the view, the finest of decades, 1-2-5,
1-2-4-6-8, 1..9, then mantissa steps 0.5, 0.2, 0.1 ... whose labels keep a
common gap) and panels._LogAxis puts it on the value axis of the chart, the
spectrum and the spectrum over a waterfall. Decades and whole multiples keep
pyqtgraph's log style (10⁻⁷, 2·10⁻⁷), finer sets read like a linear axis
(2.35·10⁻⁷, 1.00·10⁻⁶, 0.95, 1013.2). Linear axes are pyqtgraph's own."""
import gc
import math
import random
import time
import types

import numpy as np
import pytest

from ferrodac.ui.logticks import log_tick_texts, log_ticks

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
# three decades or more, with at least three decade labels in view
WIDE = [(1e-9, 1e-4), (3e-10, 3e-6), (1e-30, 1e10)]
# across a decade line (pressures near 1e-7 / 1e-6 mbar, near 1 bar)
STRADDLE = [(8.67e-7, 1.11e-6), (0.84, 1.17), (9.6e-8, 1.06e-7), (0.5, 2.0),
            (80.49, 118.5), (9.87e-10, 1.056e-9)]


def _levels(lo, hi, length_px, text_px=TEXT_PX, fits=None):
    levels = log_ticks(math.log10(lo), math.log10(hi), length_px, text_px, fits)
    assert levels, (lo, hi, length_px)
    return levels


def _labels(lo, hi, length_px, text_px=TEXT_PX):
    levels = _levels(lo, hi, length_px, text_px)
    steps, values = levels[0]
    return values, log_tick_texts(values, steps), levels


def _gaps_px(values, lo, hi, length_px):
    px = length_px / (math.log10(hi) - math.log10(lo))
    return [(b - a) * px for a, b in zip(values, values[1:], strict=False)]


# -- the tick choice (Qt-free) ------------------------------------------------------

@pytest.mark.parametrize("length_px", [120, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), NARROW + WIDE + STRADDLE)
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
def test_several_decades_label_only_decades(lo, hi, length_px):
    values, texts, _ = _labels(lo, hi, length_px)
    assert all(v == round(v) for v in values), texts          # whole decades only
    assert all("·" not in t for t in texts), texts


def test_three_decades_with_two_decade_labels_label_1_2_5_on_a_tall_axis():
    """1e-9..1e-6 shows only 10⁻⁸ and 10⁻⁷ (the ends clip theirs): decades on a
    normal axis, 1-2-5 where those have three label heights of room."""
    _, texts, _ = _labels(1e-9, 1e-6, 330)
    assert texts == ["10⁻⁸", "10⁻⁷"]
    _, texts, _ = _labels(1e-9, 1e-6, 840)
    assert {"2·10⁻⁸", "5·10⁻⁸", "10⁻⁸", "10⁻⁷"} <= set(texts)


@pytest.mark.parametrize(("lo", "hi", "length_px"), [
    (5e-8, 4.9e-6, 340), (5e-8, 5.1e-6, 340), (5.1e-8, 5.8e-6, 840),
    (1e-8, 1e-6, 640), (0.5, 50.0, 640)])
def test_two_to_three_decades_keep_enough_labels(lo, hi, length_px):
    """The review's cliff: two decades and a bit labelled only two decades on a
    400 or 900 px chart (2 labels where 4.9e-6 gave 5). Now the label count tracks
    the axis length on either side of two decades, uncrowded."""
    values, texts, _ = _labels(lo, hi, length_px)
    assert len(values) >= min(6, length_px // 100), texts
    assert min(_gaps_px(values, lo, hi, length_px)) >= 1.2 * TEXT_PX, texts
    a = _labels(5e-8, 4.9e-6, 340)[1]
    assert len(a) == len(_labels(5e-8, 5.1e-6, 340)[1])


@pytest.mark.parametrize("length_px", [200, 340, 840])
def test_zooming_in_changes_the_label_count_smoothly(length_px):
    """Wheel notches (×0.87 each) from five decades to a millionth of one: never
    fewer than two labels, never crowded, and no notch more than triples or
    thirds the count (the review saw 2 → 11 in one notch)."""
    lo, hi = -9.0, -4.0
    counts = []
    for _ in range(100):
        c = lo + 0.42 * (hi - lo)
        lo, hi = c - (c - lo) * 0.87, c + (hi - c) * 0.87
        steps, values = log_ticks(lo, hi, length_px, TEXT_PX)[0]
        px = length_px / (hi - lo)
        assert len(values) >= 2, (lo, hi)
        assert min(b - a for a, b in zip(values, values[1:], strict=False)) * px >= TEXT_PX
        texts = log_tick_texts(values, steps)
        assert len(set(texts)) == len(texts), texts
        counts.append(len(values))
    assert max(max(a, b) / min(a, b) for a, b in zip(counts, counts[1:], strict=False)) <= 3.0


@pytest.mark.parametrize("length_px", [120, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), NARROW + STRADDLE)
def test_labels_never_crowd(lo, hi, length_px):
    """Consecutive labels stay at least 1.2 label heights apart."""
    values, texts, _ = _labels(lo, hi, length_px)
    assert min(_gaps_px(values, lo, hi, length_px)) >= 1.2 * TEXT_PX, texts


@pytest.mark.parametrize(("lo", "hi", "length_px", "text_px"), [
    (10 ** 4.9982, 10 ** 5.0216, 200, 12.0),       # 9.98·10⁴ sat 7 px under 10⁵
    (10 ** -17.3103, 10 ** -16.7422, 100, 12.0),   # 6..9·10⁻¹⁸ 8 px apart
    (0.034, 0.105, 88, TEXT_PX),                   # 0.08 over 0.09
    (6.8, 1117.0, 88, TEXT_PX),                    # 1-2-5 12 px apart
    (9.87e-10, 1.056e-9, 88, TEXT_PX),             # 9.95·10⁻¹⁰ over 10⁻⁹
    (9.95e-10, 1.03e-9, 204, TEXT_PX)])            # 0.998 over 1
def test_short_axes_near_a_decade_line_never_overlap(lo, hi, length_px, text_px):
    """The review's overlapping cases: labels just under a decade line sit ten
    times closer than above it; the first set that showed two was taken however
    crowded. Now they keep 1.2 label heights."""
    values, texts, _ = _labels(lo, hi, length_px, text_px)
    assert len(values) >= 2, texts
    assert min(_gaps_px(values, lo, hi, length_px)) >= 1.2 * text_px, texts


@pytest.mark.parametrize("length_px", [88, 118, 158, 204, 330])
def test_views_across_a_decade_line_never_overlap(length_px):
    rng = random.Random(length_px)
    for _ in range(400):
        span = 10 ** rng.uniform(-4, 0.3)
        lo = rng.randint(-12, 4) - rng.uniform(0.05, 0.95) * span
        steps, values = log_ticks(lo, lo + span, length_px, TEXT_PX)[0]
        px = length_px / span
        assert len(values) >= 2, (lo, span)
        assert min(b - a for a, b in zip(values, values[1:], strict=False)) * px >= TEXT_PX, \
            (lo, span, log_tick_texts(values, steps))


@pytest.mark.parametrize("length_px", [250, 330, 850])
@pytest.mark.parametrize(("lo", "hi"), STRADDLE)
def test_a_view_across_a_decade_line_labels_both_sides(lo, hi, length_px):
    """A view crossing a decade line labelled one side only: the same mantissa
    step is ten times sparser above the line (9.0, 9.5, 10⁻⁶ then nothing over
    the top 43 % of 8.67e-7..1.11e-6). Each side over a third of the axis now
    holds a label of its own (the line's label is on neither side)."""
    values, texts, _ = _labels(lo, hi, length_px)
    a, b, k = math.log10(lo), math.log10(hi), math.ceil(math.log10(lo))
    if k - a > (b - a) / 3:
        assert any(v < k - 1e-12 for v in values), texts
    if b - k > (b - a) / 3:
        assert any(v > k + 1e-12 for v in values), texts


@pytest.mark.parametrize("length_px", [150, 204, 330, 840])
def test_random_views_across_a_decade_line_label_both_large_sides(length_px):
    rng = random.Random(7 * length_px)
    for _ in range(300):
        span = 10 ** rng.uniform(-4, -0.05)
        k = rng.randint(-12, 4)
        lo = k - rng.uniform(0.34, 0.66) * span
        hi = lo + span
        steps, values = log_ticks(lo, hi, length_px, TEXT_PX)[0]
        texts = log_tick_texts(values, steps)
        assert any(v < k - 1e-12 for v in values), (10 ** lo, 10 ** hi, texts)
        assert any(v > k + 1e-12 for v in values), (10 ** lo, 10 ** hi, texts)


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
    for lo, hi in NARROW + WIDE + STRADDLE:
        values, _, levels = _labels(lo, hi, 330)
        for steps, minor in levels[1:]:
            assert steps is None                      # no text on a minor level
            assert not set(np.round(minor, 9)) & set(np.round(values, 9))
            assert minor == sorted(set(minor))
            a, b = math.log10(lo), math.log10(hi)
            assert all(a - 1e-9 <= v <= b + 1e-9 for v in minor)


@pytest.mark.parametrize(("lo", "hi", "length_px"), [
    (1e-7, 1e-6, 330), (1e-7, 1e-6, 840), (1.04e-7, 3.47e-6, 840), (0.9, 1.3, 150),
    (1.5e-7, 9e-7, 840), (3e-7, 9e-7, 840), (2.1e-7, 2.9e-7, 850)])
def test_minor_ticks_finer_than_whole_multiples_never_hatch(lo, hi, length_px):
    """The review: under 1..9 labels a minor tick every 0.2 drew grid lines 3 px
    apart at the top of each decade. Minor ticks finer than whole multiples now
    keep 6 px at their closest."""
    _, _, levels = _labels(lo, hi, length_px)
    for _steps, minor in levels[1:]:
        whole = [v for v in minor if abs(10 ** (v - math.floor(v + 1e-12)) % 1.0) < 1e-6
                 or abs(10 ** (v - math.floor(v + 1e-12)) % 1.0 - 1.0) < 1e-6]
        finer = sorted(set(minor) - set(whole))
        if len(finer) > 1:
            assert min(_gaps_px(finer, lo, hi, length_px)) >= 6.0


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
    steps, values = log_ticks(395.0, 405.0, 300, TEXT_PX)[0]
    assert "10⁴⁰⁰" in log_tick_texts(values, steps)
    assert log_ticks(-1e6, 1e6, 300, TEXT_PX)            # absurd zoom-out: still ticks


@pytest.mark.parametrize("args", [(-200.0, 200.0, 10, 13.0), (-400.0, 400.0, 12, 13.0),
                                  (-7.9, -6.0, 8, 13.0), (-1e6, 1e6, 40, 13.0),
                                  (-7.0, -7.0 + 3e-14, 300, 13.0)])
def test_a_far_too_short_axis_never_raises_nor_floods(args):
    """The review: 10 ** (hi - k) overflowed past 308 decades (a traceback on every
    paint), and an 8 px axis got the finest step's 3549 ticks."""
    t0 = time.perf_counter()
    levels = log_ticks(*args)
    assert time.perf_counter() - t0 < 0.05
    assert sum(len(values) for _steps, values in levels) <= 100


def test_deep_zooms_keep_two_labels_down_to_double_precision():
    for span in (1e-6, 1e-8, 1e-10, 1e-11, 1e-12):
        lo = math.log10(2.3345e-7) - span / 2
        steps, values = log_ticks(lo, lo + span, 330, TEXT_PX)[0]
        texts = log_tick_texts(values, steps)
        assert len(values) >= 2 and len(set(texts)) == len(texts), (span, texts)


def test_a_label_set_that_does_not_fit_gives_way_to_one_that_does():
    """An axis of fixed width says what fits (the spectrum over a waterfall): the
    finest set that fits wins; when no set of two labels fits, the coarsest."""
    def texts(lo, hi, fits=None):
        steps, values = _levels(lo, hi, 850, fits=fits)[0]
        return log_tick_texts(values, steps)

    def short(values, steps):
        return all(len(t) <= 4 for t in log_tick_texts(values, steps))
    assert texts(0.2, 0.24)[:2] == ["0.205", "0.210"]           # unconstrained
    assert texts(0.2, 0.24, short) == ["0.21", "0.22", "0.23"]
    assert texts(2.3e-7, 2.32e-7, lambda *_: False) == \
        ["2.305·10⁻⁷", "2.310·10⁻⁷", "2.315·10⁻⁷"]


def test_label_text_keeps_pyqtgraphs_log_style_for_decades_and_multiples():
    def text(value, step=1.0, shift=0.0):
        return log_tick_texts([math.log10(value)], [step], shift)[0]
    assert text(1e-7) == "10⁻⁷"
    assert text(2e-7) == "2·10⁻⁷"
    assert text(2e3) == "2·10³"
    assert text(1.0) == "1"
    assert text(1e-3) == "0.001"
    assert text(2e-3) == "0.002"
    assert text(2e-9, shift=9.0) == "2"                      # an SI prefix's scale
    assert log_tick_texts([float("nan")], [1.0]) == [""]


def test_finer_labels_read_like_a_linear_axis():
    """Finer labels carry the digits their decade's step needs; the decade line
    among them carries as many ("1.00·10⁻⁷", not "10⁻⁷"), and from 0.0001 to
    9999 they are plain decimals (the review: "1.0130·10³" on a chart at
    atmosphere, "0.85, 0.90, 0.95, 1")."""
    def texts(pairs, shift=0.0):
        return log_tick_texts([math.log10(v) for v, _ in pairs], [s for _, s in pairs], shift)
    assert texts([(2.3e-7, 0.1), (2.5e-7, 0.5), (2.0e-7, 0.5)]) == \
        ["2.3·10⁻⁷", "2.5·10⁻⁷", "2.0·10⁻⁷"]
    assert texts([(2.335e-7, 0.005)]) == ["2.335·10⁻⁷"]
    assert texts([(9.9e-8, 0.1), (1e-7, 0.01), (1.01e-7, 0.01)]) == \
        ["9.9·10⁻⁸", "1.00·10⁻⁷", "1.01·10⁻⁷"]
    assert texts([(0.95, 0.5), (1.0, 0.05), (1.05, 0.05)]) == ["0.95", "1.00", "1.05"]
    assert texts([(1013.0, 0.0002), (1013.2, 0.0002)]) == ["1013.0", "1013.2"]
    assert texts([(2.5e-3, 0.5)]) == ["0.0025"]
    assert texts([(233.4502e-9, 1e-6)], shift=9.0) == ["233.4502"]   # SI-scaled spectrum
    assert texts([(9.99e-8, 0.1)]) == ["1.0·10⁻⁷"]          # rounds up a decade
    assert _labels(1012.8, 1013.7, 330)[1] == ["1013.0", "1013.2", "1013.4", "1013.6"]
    assert _labels(0.84, 1.17, 330)[1] == ["0.9", "1.0", "1.1"]


@pytest.mark.ui
def test_label_text_matches_pyqtgraph_for_decades_and_multiples(qapp):
    import pyqtgraph as pg
    axis = pg.AxisItem("left")
    for k in range(-14, 8):
        for s in range(1, 10):
            v = k + math.log10(s)
            assert log_tick_texts([v], [1.0]) == axis.logTickStrings([v], 1.0, None), (k, s)


# -- on the panels (Qt) -----------------------------------------------------------

def _specs(axis):
    """(rect, text) of every tick label the axis paints now."""
    from qtpy.QtGui import QPainter, QPixmap
    pm = QPixmap(4, 4)
    painter = QPainter(pm)
    try:
        specs = axis.generateDrawSpecs(painter)
    finally:
        painter.end()
    assert specs is not None
    return [(rect, text) for rect, _flags, text in specs[2]]


def _drawn(axis):
    """The tick label texts the axis paints now."""
    return [text for _rect, text in _specs(axis)]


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
    for _ in range(4):                  # the axis re-sizes to its labels, then lays out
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


def _log_chart(qapp, shown, w=640, h=400):
    """A shown log chart in mbar with a pump-down to a 2.33e-7 mbar plateau."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("g/p", types.SimpleNamespace(name="p", label="p", unit="mbar",
                                              dtype="float"))
    assert p._logy                                       # pressure → log by default
    shown(p, w, h)
    t = np.arange(600.0)
    y = 2.333e-7 * (1 + 0.006 * np.sin(t / 7.0)) + 3e-4 * np.exp(-t / 30.0)
    p.feed([Reading("g", "p", 1.7e9 + float(ti), float(yi))
            for ti, yi in zip(t, y, strict=True)])
    _settle(qapp)
    return p


def _no_overlap(specs):
    rects = sorted((r for r, _t in specs), key=lambda r: r.top())
    return all(a.bottom() <= b.top() + 0.5 for a, b in zip(rects, rects[1:], strict=False))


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
@pytest.mark.parametrize(("lo", "hi"), [(1e-9, 1e-4), (3e-10, 3e-6)])
def test_a_log_chart_over_several_decades_labels_only_decades(qapp, shown, lo, hi):
    p = _log_chart(qapp, shown)
    p.plot.setYRange(math.log10(lo), math.log10(hi), padding=0)
    _settle(qapp)
    texts = _drawn(p.plot.getAxis("left"))
    assert len(texts) >= 2, texts
    assert all("·" not in t for t in texts), texts


@pytest.mark.ui
@pytest.mark.parametrize(("w", "h", "lo", "hi"), [
    (640, 400, 5e-8, 5e-6), (640, 400, 5e-8, 5.1e-6), (640, 900, 5.1e-8, 5.8e-6),
    (640, 900, 1e-9, 1e-6)])
def test_a_log_chart_over_two_to_three_decades_labels_1_2_5_uncrowded(
        qapp, shown, w, h, lo, hi):
    """5e-8..5e-6 printed 17 multiples over each other on a 400 px chart (main),
    then only 10⁻⁷ and 10⁻⁶, even on a 900 px chart (the review's cliff)."""
    p = _log_chart(qapp, shown, w, h)
    p.plot.setYRange(math.log10(lo), math.log10(hi), padding=0)
    _settle(qapp)
    specs = _specs(p.plot.getAxis("left"))
    texts = [t for _r, t in specs]
    assert len(texts) >= (5 if h >= 900 else 4), texts
    assert {"2·10⁻⁷", "5·10⁻⁷"} <= set(texts) or {"2·10⁻⁸", "5·10⁻⁸"} <= set(texts), texts
    assert _no_overlap(specs), texts


@pytest.mark.ui
@pytest.mark.parametrize("h", [160, 400])
@pytest.mark.parametrize(("lo", "hi"), [(8.67e-7, 1.11e-6), (9.6e-8, 1.06e-7),
                                        (9.87e-10, 1.056e-9)])
def test_a_log_chart_across_a_decade_line_labels_both_sides_unoverlapped(
        qapp, shown, h, lo, hi):
    """A gauge hovering at a decade line: labels only below it (the top 43 % of
    8.67e-7..1.11e-6 bare), and on a short chart 9.95·10⁻¹⁰ printed over 10⁻⁹.
    Each side over a third of the axis now holds a label, none overlapping."""
    p = _log_chart(qapp, shown, 640, h)
    p.plot.setYRange(math.log10(lo), math.log10(hi), padding=0)
    _settle(qapp)
    axis = p.plot.getAxis("left")
    specs = _specs(axis)
    texts = [t for _r, t in specs]
    assert len(texts) >= 2, texts
    k = 10.0 ** math.ceil(math.log10(lo))
    below = math.log10(k / lo) / math.log10(hi / lo)
    if below > 1 / 3:
        assert any(_value(t, axis) < k * (1 - 1e-9) for t in texts), texts
    if below < 2 / 3:
        assert any(_value(t, axis) > k * (1 + 1e-9) for t in texts), texts
    assert _no_overlap(specs), texts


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
        specs = _specs(axis)
        texts = [t for _r, t in specs]
        assert len(texts) >= 2, (notch, 10 ** y0, 10 ** y1, texts)
        assert len(set(texts)) == len(texts), (notch, texts)
        assert _no_overlap(specs), (notch, texts)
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


@pytest.mark.ui
@pytest.mark.parametrize("point_size", [None, 14.0])
def test_the_spectrum_over_a_waterfall_keeps_labels_on_its_fixed_width_axis(
        qapp, shown, point_size):
    """The review: the spectrum over a waterfall has a fixed 74 px axis (aligned
    with the waterfall's), and pyqtgraph drops a label wider than that, so a deep
    zoom ("2.334502·10²") or a 14 pt font ("1.08·10²") drew no label at all. Its
    labels now pick what fits, both axes widen together when nothing does, and
    narrow again when zoomed out."""
    from qtpy.QtGui import QFont

    from ferrodac.ui.panels import SpectrumWaterfallPanel
    old = QFont(qapp.font())
    if point_size:
        big = QFont(old)
        big.setPointSizeF(point_size)
        qapp.setFont(big)
    try:
        swf = shown(SpectrumWaterfallPanel(), 640, 700)
        _settle(qapp)
        axis, wf_axis = swf.p_spec.getAxis("left"), swf.p_wf.getAxis("left")
        c = math.log10(2.3345e-7)
        for rel in (3e-2, 1e-3, 1e-5, 1e-6, 1e-7):
            lo, hi = c + math.log10(1 - rel), c + math.log10(1 + rel)
            swf.p_spec.setYRange(lo, hi, padding=0)
            _settle(qapp)
            texts = _drawn(axis)
            assert len(texts) >= 2, (rel, texts)
            assert len(set(texts)) == len(texts), (rel, texts)
            assert all(10 ** lo <= _value(t, axis) <= 10 ** hi for t in texts), texts
            assert axis.width() == wf_axis.width()          # the plots stay aligned
        swf.p_spec.setYRange(c - 1.0, c + 1.0, padding=0)
        _settle(qapp)
        assert axis.width() == wf_axis.width()
        if point_size is None:
            assert axis.width() == swf._AXIS_W
    finally:
        qapp.setFont(old)
