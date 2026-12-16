"""Reproductions: chart curves pop in and out while dragging/zooming after a hub
load (user report against v1.4.0, 2026-12-15).

"When we load data from the hub via the Timeline and then drag and zoom a chart,
the chart lines pop in and out of existence; that looks like data loss. And the
data in the past should always reach the very edge of the graph, or it looks as
if the data only starts there."

Each test drives the real ChartFeed, a real ChartPanel and a real HubReadTier
(its gRPC stub replaced by one over a hub-side ZarrStore) for a REMOTE channel
that only the hub holds, as on a viewer. Read results are delivered by hand, in
the order the test picks, the way ReadService marshals them to the GUI thread.

The invariant all of them check, from the user's side: a write to a curve never
leaves LESS drawn data in a stretch of time where the chart already showed data,
while the store/hub still holds that data (DESIGN §22 I-12). Each test failed
against v1.4.0; the ones the fix has not reached yet are still marked
xfail(strict=True), so a fix turns them into XPASS failures that say "remove the
marker". A fixed test keeps its old xfail reason as its docstring.
"""

import os
import tempfile
import types

import numpy as np
import pytest

grpc = pytest.importorskip("grpc")

from ferrodac.net.readtier import HubReadTier  # noqa: E402
from ferrodac.store import Mode, Resolver, TimeContext, ZarrStore  # noqa: E402
from ferrodac.ui.chartfeed import ChartFeed  # noqa: E402

BASE = 1_000_000.0
KEY = "rem/p"                    # a remote device's channel: only the hub holds it


class _Deadline(grpc.RpcError):
    """What a hub Query that outran its 4 s deadline raises."""

    def code(self):
        return grpc.StatusCode.DEADLINE_EXCEEDED

    def details(self):
        return "Deadline Exceeded"


class _HubStub:
    """The hub's Store service (GetCoverage + Query) over a real hub-side ZarrStore;
    `fail_query` makes the next Query calls time out."""

    def __init__(self, store):
        self.store = store
        self.fail_query = False

    def GetCoverage(self, req, timeout=None):          # noqa: N802 — gRPC stub shape
        return types.SimpleNamespace(intervals=[
            types.SimpleNamespace(t0=a, t1=b) for a, b in self.store.coverage(req.source)])

    def Query(self, req, timeout=None):                # noqa: N802
        if self.fail_query:
            raise _Deadline()
        x, y = self.store.query(req.source, req.t0, req.t1, req.max_points or 2000)
        return types.SimpleNamespace(x=[float(v) for v in x], y=[float(v) for v in y])


class _Reads:
    """ReadService.query / query_display stand-in: requests queue up, the test
    delivers them; `display` records which read each one asked for."""

    def __init__(self):
        self.pending = []                              # (series, t0, t1, mp, on_result)
        self.display = []                              # per request: the display read?
        self.bracket = []                              # ...asked to bracket its edges?

    def query(self, series, t0, t1, mp, key=None, on_result=None, on_error=None):
        self.pending.append((series, t0, t1, mp, on_result))
        self.display.append(False)
        self.bracket.append(False)

    def query_display(self, series, t0, t1, mp, key=None, on_result=None, on_error=None,
                      bracket=False):
        self.pending.append((series, t0, t1, mp, on_result))
        self.display.append(True)
        self.bracket.append(bracket)

    def call(self, fn, *, key, on_result=None, on_error=None):
        pass


class _Replay:
    playback = types.SimpleNamespace(_is_trace=lambda key: False)


@pytest.fixture
def rig(qapp):
    """(tc, panel, feed, reads, resolver, stub): a viewer with an empty local store and
    the hub holding 300 s of 100 Hz data for KEY; a real ChartPanel shows KEY."""
    from ferrodac.ui.panels import ChartPanel
    hub_store = ZarrStore(os.path.join(tempfile.mkdtemp(), "hub"))
    hub_store.add_source(KEY, name="p")
    t = BASE + np.arange(30_000) * 0.01                # BASE .. BASE+300
    hub_store.append(KEY, t, 1.0 + 0.5 * np.sin(t), epoch="e0")
    hub_store.finalize_rollups(KEY)
    chan = grpc.insecure_channel("localhost:9")        # lazy: never connects
    tier = HubReadTier(chan, coverage_ttl=1e9)
    stub = _HubStub(hub_store)
    tier.stub = stub
    tier.coverage_strict(KEY)                          # warm the coverage cache
    resolver = Resolver([ZarrStore(os.path.join(tempfile.mkdtemp(), "local"))])
    resolver.set_remote(tier)
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = ChartPanel()
    panel.add_source(KEY, types.SimpleNamespace(unit="", name="p", label="p"))
    panel.apply_config({"logy": False})
    reads = _Reads()
    feed = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                     reads=lambda: reads, time_context=lambda: tc,
                     replay=lambda: _Replay())
    try:
        yield tc, panel, feed, reads, resolver, stub
    finally:
        chan.close()


class _Unexpected(RuntimeError):
    """A reproduction's precondition failed: a real error, never the expected
    AssertionError (every xfail below is raises=AssertionError)."""


def _require(cond, msg):
    if not cond:
        raise _Unexpected(msg)


def _land(reads, resolver, req):
    """Run one queued request's read — the one it asked for — and deliver its result
    (pool + GUI marshal)."""
    series, t0, t1, mp, on_result = req
    i = reads.pending.index(req)
    if reads.display[i]:
        on_result(resolver.query_display(series, t0, t1, mp, bracket=reads.bracket[i]))
    else:
        on_result(resolver.query(series, t0, t1, mp))


def _drawn(panel, a, b):
    """Finite points the curve item holds in [BASE+a, BASE+b] — what is on screen
    when that stretch is in view."""
    x, y = panel._curves[KEY].getData()
    if x is None or not len(x):
        return 0
    x = np.asarray(x, dtype="f8")
    y = np.asarray(y, dtype="f8")
    return int(((x >= BASE + a) & (x <= BASE + b) & np.isfinite(y)).sum())


def _park(tc, feed, reads, resolver, t0=100.0, t1=200.0):
    """A Timeline window picked on the hub data: park it and land its draw."""
    tc.park_window(BASE + t0, BASE + t1)
    feed.reconcile(force=True)                         # app._replay_reset's redraw
    _require(tc.mode is Mode.PARKED, "not parked")
    _land(reads, resolver, reads.pending[-1])


@pytest.mark.ui
def test_pan_after_a_zoom_reveals_blank_where_data_was_drawn(rig):
    """Was: ChartFeed._query_zoom_curve replaced the WHOLE curve with the visible
    sub-window (set_window_curve, keep_newer=False), so after a zoom the curve was a
    chunk exactly the size of the view: the next pan revealed blank where the chart
    had just drawn data, until the 150 ms debounce + async re-query landed. Fixed:
    the re-query is spliced over its own span (§22 I-12)."""
    tc, panel, feed, reads, resolver, _ = rig
    _park(tc, feed, reads, resolver)
    _require(_drawn(panel, 135, 139.9) > 0, "parked draw missing")   # it shows it
    feed.on_chart_zoom(panel, BASE + 140, BASE + 150)  # zoom settles
    _land(reads, resolver, reads.pending[-1])
    _require(_drawn(panel, 140, 150) > 100, "no zoom detail")       # as intended
    # the user drags 5 s to the left: [135, 140) is in view again, no read yet
    assert _drawn(panel, 135, 139.9) > 0, "the zoom chunk dropped data left of the view"


@pytest.mark.ui
def test_zoom_result_for_a_view_already_left_blanks_the_current_view(rig):
    """Was: a zoom result was applied when it was the newest REQUEST for the (panel,
    key) (I-11 (1)), not when it still matched the view; a drag that paused >150 ms
    and moved on got the curve cut to the range it LEFT, blanking the part of the
    current view the curve covered before the delivery. Fixed: the result is spliced
    over its own span (§22 I-12/I-13)."""
    tc, panel, feed, reads, resolver, _ = rig
    _park(tc, feed, reads, resolver)
    panel.plot.setXRange(BASE + 140, BASE + 150, padding=0)
    feed.on_chart_zoom(panel, BASE + 140, BASE + 150)  # a pause mid-drag: settle fires
    stale = reads.pending[-1]
    panel.plot.setXRange(BASE + 146, BASE + 156, padding=0)   # the drag goes on
    before = _drawn(panel, 150.5, 156)
    _require(before > 0, "nothing drawn in the new view")
    _land(reads, resolver, stale)                      # the [140,150] result lands now
    assert _drawn(panel, 150.5, 156) >= before, "data in view vanished on delivery"


def _prefetch_fill(feed, tc):
    """A prefetch chunk landed, through the REAL app glue: MainWindow.
    _on_prefetch_filled coalesces into _flush_prefetch_redraw (150 ms later), which
    hands the charts to ChartFeed."""
    from ferrodac.ui import app as app_mod
    app = types.SimpleNamespace(chart_feed=feed, time_context=tc,
                                _prefetch_redraw_pending=True)
    app_mod.MainWindow._flush_prefetch_redraw(app)


@pytest.mark.ui
def test_prefetch_fill_redraw_removes_data_a_pan_brought_in(rig):
    """Was: every prefetch fill scheduled ChartFeed.reconcile(force=True)
    (app._on_prefetch_filled -> _flush_prefetch_redraw), which redrew the Timeline
    window [tc.window] over the whole curve: data a pan past the window edge had
    brought in popped out again, at a time set by the hub load. Fixed: a fill is not
    navigation, ChartFeed.refresh() leaves a drawn curve alone (§22 I-13).

    REWRITTEN for the fix: the repro modelled a fill as a direct
    reconcile(force=True) — the old mechanism, and navigation now. It drives the
    real app glue a fill runs instead and lands whatever that requested."""
    tc, panel, feed, reads, resolver, _ = rig
    _park(tc, feed, reads, resolver, 100.0, 200.0)
    panel.plot.setXRange(BASE + 80, BASE + 120, padding=0)   # pan left past the window
    feed.on_chart_zoom(panel, BASE + 80, BASE + 120)   # start; the pan settles
    _land(reads, resolver, reads.pending[-1])
    _require(_drawn(panel, 80, 99.9) > 0, "pan re-query drew nothing")
    n0 = len(reads.pending)
    _prefetch_fill(feed, tc)                           # a prefetch chunk landed
    for req in reads.pending[n0:]:
        _land(reads, resolver, req)
    assert _drawn(panel, 80, 99.9) > 0, "data before the window start popped out"


@pytest.mark.ui
def test_prefetch_fill_redraw_drops_the_inflight_zoom_and_reverts_detail(rig):
    """Was: the prefetch-fill reconcile stamped a full-window request on the same
    (panel, key) slot as the zoom, so an in-flight zoom result was dropped as
    superseded and the zoomed view was repainted from the coarse whole-window
    envelope (~1/10 of the points for a 10 % view) until the user moved again.
    Fixed: base and detail have separate slots, and a fill is not navigation
    (§22 I-13).

    REWRITTEN for the fix: the repro modelled a fill as a direct
    reconcile(force=True) — the old mechanism, and navigation now. It drives the
    real app glue a fill runs instead, lands the zoom, then whatever the fill
    requested."""
    tc, panel, feed, reads, resolver, _ = rig
    _park(tc, feed, reads, resolver)
    feed.on_chart_zoom(panel, BASE + 140, BASE + 150)
    zoom = reads.pending[-1]
    n0 = len(reads.pending)
    _prefetch_fill(feed, tc)                           # a prefetch chunk landed meanwhile
    fill = reads.pending[n0:]
    series, t0, t1, mp, _ = zoom
    x = resolver.query(series, t0, t1, mp)[0]          # the zoom read's points in view
    want = int(((x >= BASE + 140) & (x <= BASE + 150)).sum())
    _require(want > 100, "the zoom read holds no detail")
    _land(reads, resolver, zoom)                       # the zoom lands...
    for req in fill:                                   # ...then the fill's draws
        _land(reads, resolver, req)
    assert _drawn(panel, 140, 150) >= want // 2, "zoom detail reverted to the overview"


@pytest.mark.ui
def test_a_failed_hub_query_erases_the_drawn_curve(rig):
    """Was: HubReadTier.query turned a failed/timed-out Query into an EMPTY result,
    Resolver.query returned empty, and the zoom draw replaced the whole curve with
    it: the line vanished and reappeared on the next pan whose hub read succeeded.
    Fixed: the chart reads through Resolver.query_display, which reports the hub's
    span as failed, and the drawing there is kept (§22 I-14)."""
    tc, panel, feed, reads, resolver, stub = rig
    _park(tc, feed, reads, resolver)
    feed.on_chart_zoom(panel, BASE + 140, BASE + 150)
    _land(reads, resolver, reads.pending[-1])
    _require(_drawn(panel, 142, 150) > 100, "zoom detail missing")
    stub.fail_query = True                             # the hub is busy: one deadline
    feed.on_chart_zoom(panel, BASE + 142, BASE + 152)
    _land(reads, resolver, reads.pending[-1])
    assert _drawn(panel, 142, 150) > 0, "a failed hub read erased the visible curve"


def _live_tick(feed, tc):
    """The 500 ms live tick, through the REAL app glue: MainWindow._tc_live_tick
    slides the window and trims the panels behind it."""
    from ferrodac.ui import app as app_mod
    app = types.SimpleNamespace(
        time_context=tc, chart_feed=feed,
        dashboard=types.SimpleNamespace(set_time_window=lambda a, b: None))
    app_mod.MainWindow._tc_live_tick(app)


@pytest.mark.ui
def test_live_trim_removes_history_a_zoom_just_drew(rig):
    """Was: a zoom/pan past the live window's start re-queried and drew that
    history, then the 500 ms live tick (app._tc_live_tick -> Dashboard.trim_live ->
    ChartPanel.trim_to(tc.window[0])) cut it off again; every settle re-drew it,
    every tick removed it. Fixed: the tick trims through ChartFeed.trim_live, and a
    chart whose view the user holds keeps one view width left of it (§22 I-6/I-12).

    REWRITTEN for the fix: the repro modelled the tick as a direct
    panel.trim_to(tc.window[0]), the old mechanism. It drives the real tick
    (MainWindow._tc_live_tick) instead, after the pan that holds the view."""
    tc, panel, feed, reads, resolver, _ = rig
    _require(tc.mode is Mode.LIVE, "not live")         # window [200, 300], following
    panel.plot.setXRange(BASE + 150, BASE + 250, padding=0)   # the user's pan holds X
    feed.on_chart_zoom(panel, BASE + 150, BASE + 250)  # ...and settles in the past
    _land(reads, resolver, reads.pending[-1])
    _require(_drawn(panel, 150, 199.9) > 0, "live re-query drew nothing")
    _live_tick(feed, tc)                               # the next live tick
    assert _drawn(panel, 150, 199.9) > 0, "history left of the live window popped out"


@pytest.mark.ui
def test_play_tick_trims_through_chartfeed_and_keeps_a_held_view(rig):
    """The play tick slides the window like the live tick, through the REAL app glue
    (MainWindow._tc_play_tick -> ChartFeed.trim_live, §22 I-6/I-12): a chart whose X
    the user holds keeps the stretch it shows left of the window; a chart following
    on autorange is cut at the window start."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui import app as app_mod
    from ferrodac.ui.panels import ChartPanel
    _tc, _panel, _feed, reads, resolver, _ = rig
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 1000)
    tc.park_window(BASE + 100, BASE + 200)
    tc.play()
    _require(tc.mode is Mode.PLAYING, "not playing")
    held, follow = ChartPanel(), ChartPanel()
    for p in (held, follow):
        p.add_source("dev/p", types.SimpleNamespace(unit="", name="p", label="p"))
        p.apply_config({"logy": False})
    feed = ChartFeed(panels=lambda: [held, follow], resolver=lambda: resolver,
                     reads=lambda: reads, time_context=lambda: tc,
                     replay=lambda: _Replay())
    feed.reconcile()                                   # → PLAYING: the feed owns all
    for p in (held, follow):                           # what Play swept so far
        p.feed([Reading("dev", "p", BASE + t, 1.0) for t in range(201)])
    held.plot.setXRange(BASE + 20, BASE + 60, padding=0)   # the user's zoom holds X
    _require(held.held_x_range() is not None and follow.held_x_range() is None,
             "the held/following setup did not take")
    app = types.SimpleNamespace(
        time_context=tc, chart_feed=feed, _play_wall=None,
        dashboard=types.SimpleNamespace(set_time_window=lambda a, b: None))
    app_mod.MainWindow._tc_play_tick(app)              # one 50 ms play frame
    t0 = tc.window[0]
    _require(t0 > BASE + 100, "the play tick did not slide the window")
    hx = np.asarray(held._buf["dev/p"].x)
    fx = np.asarray(follow._buf["dev/p"].x)
    assert np.sum((hx >= BASE + 20) & (hx <= BASE + 60)) == 41, (
        "the play tick trimmed the stretch a held chart shows")
    assert len(fx) and fx[0] >= t0 and fx[-1] == BASE + 200, (
        f"the following chart was not cut at the window start {t0 - BASE:.2f}: "
        f"[{fx[0] - BASE:.2f}, {fx[-1] - BASE:.2f}]")
