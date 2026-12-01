"""An edited tag colour reaches every chart (user report on 1.0.1: the tag turned red
in the Events list and in one chart, stayed yellow in the others). Marker items are
reused across re-syncs, so the re-sync must restyle a reused line, its label and a
recording region's boundary lines in place — in the time charts and the waterfalls,
and under a hover highlight too."""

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


def _chart(qapp):
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(600, 300)
    p.show()
    return p


def _catalog():
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import RECORDING
    m = MarkerModel()
    tag = m.add(T + 10, label="Turbo Vent Valve Cable Break")
    rec = m.add(T + 30, kind=RECORDING, label="REC", t_end=T + 60)
    return m, tag, rec


def _rgb(qcolor):
    return qcolor.name().lower()


def test_colour_edit_restyles_reused_lines_in_every_chart(qapp):
    from qtpy.QtGui import QColor
    from ferrodac.core.markers import SessionClock
    m, tag, rec = _catalog()
    charts = [_chart(qapp) for _ in range(3)]
    try:
        for c in charts:
            c.attach_session(SessionClock(T), m)
        assert _process_until(qapp, lambda: all(tag in c._marker_lines for c in charts))
        lines = [c._marker_lines[tag][0] for c in charts]
        regions = [c._marker_lines[rec][0] for c in charts]
        assert all(_rgb(ln.pen.color()) == "#ffd54f" for ln in lines)
        m.update(tag, color="#f03e3e", severity="critical")      # the ✎ dialog's edit
        assert _process_until(
            qapp, lambda: all(_rgb(ln.pen.color()) == "#f03e3e" for ln in lines))
        for c, ln in zip(charts, lines, strict=True):
            assert c._marker_lines[tag][0] is ln                 # restyled, not re-created
            assert ln.label.textItem.defaultTextColor() == QColor("#f03e3e") \
                or _rgb(ln.label.color) == "#f03e3e"
        m.update(rec, color="#4dabf7")
        assert _process_until(
            qapp, lambda: all(_rgb(r.lines[0].pen.color()) == "#4dabf7" for r in regions))
        assert all(c._marker_lines[rec][0] is r for c, r in zip(charts, regions, strict=True))
    finally:
        for c in charts:
            c.close()


def test_colour_edit_under_a_hover_highlight_updates_the_restored_pen(qapp):
    from ferrodac.core.markers import SessionClock
    m, tag, rec = _catalog()
    c = _chart(qapp)
    try:
        c.attach_session(SessionClock(T), m)
        assert _process_until(qapp, lambda: tag in c._marker_lines)
        line = c._marker_lines[tag][0]
        m.set_highlight(tag)                                       # the card is hovered
        assert line.pen.widthF() == 3.0
        m.update(tag, color="#f03e3e")
        assert _process_until(qapp, lambda: _rgb(line.pen.color()) == "#f03e3e")
        assert line.pen.widthF() == 3.0                            # still highlighted
        m.set_highlight("")
        assert _rgb(line.pen.color()) == "#f03e3e" and line.pen.widthF() < 3.0
    finally:
        c.close()


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_colour_edit_restyles_the_waterfall_lines(qapp, kind):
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
        mm = MarkerModel()
        a = mm.add(T + 50, "A")
        p.attach_session(types.SimpleNamespace(), mm)
        assert _process_until(qapp, lambda: a in p._marker_lines)
        line = p._marker_lines[a]
        mm.update(a, color="#f03e3e")
        assert _process_until(qapp, lambda: _rgb(line.pen.color()) == "#f03e3e")
        assert p._marker_lines[a] is line
    finally:
        p.close()
