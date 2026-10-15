"""Marker WINDOWING follows the view after navigation (UC-6).

Charts and waterfalls materialize only the markers inside the visible time range
(_budget_markers). A parked or playing view that moves WITHOUT a user gesture — a
park/scrub autorange, zoom_time, a programmatic setXRange, a sliding PLAYING
window — must re-window them, else the panel keeps showing the OLD window's tags
and none of the new one's. LIVE stays as a17359c left it: the live autorange
never re-syncs markers (that churn made the tag lines flash). UI-marked.
"""

import time
import types

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")
pytestmark = pytest.mark.ui

T = 1.7e9                       # window 1: T..T+100 (tag A); window 2: T+1000..T+1100 (tag B)


def _process_until(qapp, cond, timeout=3.0):
    """Pump the event loop until cond() is true (or timeout); returns cond()."""
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _pump(qapp, seconds):
    """Pump the event loop for `seconds` — long enough for the 150 ms re-window timer."""
    _process_until(qapp, lambda: False, timeout=seconds)


def _src():
    return types.SimpleNamespace(name="a", label="a", unit="", dtype="float")


def _count_syncs(monkeypatch, cls):
    """Count every _sync_markers call on `cls` instances. Patched on the CLASS before
    the panel is built, so the bound method the timers/signals connect to is the
    counting one."""
    calls = []
    orig = cls._sync_markers

    def counting(self):
        calls.append(1)
        return orig(self)

    monkeypatch.setattr(cls, "_sync_markers", counting)
    return calls


def _parked_chart(qapp):
    """A shown chart framed on window 1 (autorange), PARKED (live_follow False), with
    tag A in window 1 and tag B in window 2 — only A materialized."""
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(1000, 400)
    p.show()
    p.apply_config({"logy": False})
    p.add_source("dev/a", _src())
    p.set_window_curve("dev/a", T + np.arange(0, 100, 0.1), np.ones(1000))
    vb = p._pi.vb
    assert _process_until(qapp, lambda: T - 10 < vb.viewRange()[0][0] < T + 10
                          and T + 90 < vb.viewRange()[0][1] < T + 110)
    p.live_follow = False                       # parked (ChartFeed.reconcile's flip)
    mm = MarkerModel()
    a = mm.add(T + 50, "A-old-window")
    b = mm.add(T + 1050, "B-new-window")
    p.attach_session(SessionClock(), mm)
    _pump(qapp, 0.05)                           # drain the coalesced markers.changed
    assert a in p._marker_lines and b not in p._marker_lines
    return p, a, b


def test_parked_chart_rewindows_after_programmatic_range(qapp):
    p, a, b = _parked_chart(qapp)
    try:
        p.plot.setXRange(T + 1000, T + 1100, padding=0)   # programmatic: no user gesture
        assert _process_until(qapp, lambda: b in p._marker_lines, timeout=2.0)
        assert a not in p._marker_lines                   # window 1's tag windowed out
    finally:
        p.close()


def test_parked_chart_rewindows_after_park_to_new_window(qapp):
    """The field case: park on another window (clear_history, then the query envelope
    lands and autorange frames it). clear_history syncs against the OLD view; the
    autorange move to the new window must re-window."""
    p, a, b = _parked_chart(qapp)
    try:
        p.clear_history()
        p.set_query_owned(["dev/a"])
        p.set_window_curve("dev/a", T + 1000 + np.arange(0, 100, 0.1), np.ones(1000))
        assert _process_until(qapp, lambda: b in p._marker_lines, timeout=2.0)
        assert a not in p._marker_lines
    finally:
        p.close()


def test_live_chart_never_resyncs_on_autorange(qapp, monkeypatch):
    """LIVE (live_follow True): the X autorange follows 100 streamed batches across
    both tags' windows, and not one marker re-sync runs (a17359c)."""
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.ui.panels import ChartPanel
    calls = _count_syncs(monkeypatch, ChartPanel)
    p = ChartPanel()
    try:
        p.resize(1000, 400)
        p.show()
        p.apply_config({"logy": False})
        p.add_source("dev/a", _src())
        assert p.live_follow is True
        mm = MarkerModel()
        mm.add(T + 50, "A")
        mm.add(T + 1050, "B")
        p.attach_session(SessionClock(), mm)
        p.feed([types.SimpleNamespace(key="dev/a", t=T, value=1.0, status=0)])
        _pump(qapp, 0.3)                        # settle: first frame + coalesced changed
        calls.clear()
        for i in range(100):                    # T .. T+1100, 11 s per batch
            p.feed([types.SimpleNamespace(key="dev/a", t=T + i * 11 + j, value=1.0,
                                          status=0) for j in range(1, 12)])
            qapp.processEvents()
            time.sleep(0.005)
        vb = p._pi.vb
        assert _process_until(qapp, lambda: vb.viewRange()[0][1] >= T + 1090)
        _pump(qapp, 0.3)                        # > the 150 ms re-window timer
        assert calls == []
        assert not p._marker_win_timer.isActive()
    finally:
        p.close()


def test_zoom_in_twofold_rewindows(qapp, monkeypatch):
    """A zoom-in inside the windowed span does not re-sync until it narrows the view
    to half the span or less (the cap/label budget may then show other tags); that
    zoom re-syncs exactly once."""
    from ferrodac.ui.panels import ChartPanel
    calls = _count_syncs(monkeypatch, ChartPanel)
    p, _a, _b = _parked_chart(qapp)
    try:
        _pump(qapp, 0.3)
        calls.clear()
        p.plot.setXRange(T + 20, T + 80, padding=0)       # inside the span, 60 % wide
        _pump(qapp, 0.4)
        assert calls == []
        p.plot.setXRange(T + 40, T + 60, padding=0)       # < half the windowed span
        _pump(qapp, 0.4)
        assert len(calls) == 1
    finally:
        p.close()


@pytest.mark.parametrize("kind", ["waterfall", "specwf"])
def test_waterfall_rewindows_after_zoom_time(qapp, kind):
    """Waterfalls window markers on their TIME (Y) axis: after zoom_time to window 2 a
    parked waterfall materializes window 2's tag."""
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
        vb = (p.plot if kind == "waterfall" else p.p_wf).getViewBox()
        assert _process_until(qapp, lambda: T - 10 < vb.viewRange()[1][0] < T + 10
                              and T + 90 < vb.viewRange()[1][1] < T + 110)
        p.live_follow = False                   # parked
        mm = MarkerModel()
        a = mm.add(T + 50, "A-old-window")
        b = mm.add(T + 1050, "B-new-window")
        p.attach_session(types.SimpleNamespace(), mm)
        _pump(qapp, 0.05)
        assert a in p._marker_lines and b not in p._marker_lines
        p.zoom_time(T + 1000, T + 1100)
        assert _process_until(qapp, lambda: b in p._marker_lines, timeout=2.0)
        assert a not in p._marker_lines
    finally:
        p.close()
