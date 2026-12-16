"""A shown data chunk must reach the plot edges (v1.4.0 field report, 2026-12-15).

The report: after loading a past window from the hub through the Timeline and
then dragging / zooming a chart, "the data in the past should always go to the
very edge of the graph or it looks as if the data only starts at that time - but
it is not true, we just do not show the rest".

These pin the edge contract at each layer, against the real pieces (what each
one found when it was written; DESIGN §22 I-12..I-15 fixed all but the waterfall):

- the windowed query (ZarrStore.query, PrefetchCache.query through the Resolver)
  returns only samples INSIDE [t0, t1]: no bracketing sample, so the polyline
  starts after t0 and ends before t1, by an amount that depends on the read level
  (raw: up to one sample interval; a raw fold: half a fold bucket more; a pyramid
  level is padded one bucket and clipped onto the edge, so only it reaches). The
  plain reads keep that answer (pinned); the chart's display read brackets;
- the resolver cannot tell "this span is not loaded (the hub read failed)" from
  "this span holds no data": both come back as the same silent start;
- the chart replaces the WHOLE curve with each zoom re-query's sub-window, so a
  pan or zoom-out shows blank plot beside the old sub-window until the next
  (debounced, possibly hub-bound) re-query lands; a failed hub read blanks the
  curve outright; a zoom on one chart replaces the curves of a chart that was
  never moved (X-link off);
- a parked chart autoranges X to its DATA with padding, never to the window;
- a waterfall bins only the scans inside the window, so the first rows stay blank
  although the scan just before t0 is the last-known spectrum there.

Each test asserts the behaviour the user expects. The one still failing is an
``xfail(strict=True)`` with its mechanism as the reason (the waterfall: not part
of the chart fix); a fixed one keeps its old reason in its docstring.
"""

from __future__ import annotations

import os
import tempfile
import threading
import types

import numpy as np
import pytest

from ferrodac.store import PrefetchCache, Resolver, TimeContext, ZarrStore
from ferrodac.ui.chartfeed import ChartFeed

BASE = 1_000_000.0


def _slow_store(key="dev/slow", dt=10.0, hours=6.0):
    """A finalized store holding one source at a `dt` s cadence for `hours`."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source(key, name=key)
    t = BASE + np.arange(0.0, hours * 3600.0, dt)
    st.append(key, t, 1.0 + 0.1 * np.sin(t / 300.0), epoch="e0")
    st.finalize_rollups(key)
    return st, t


def _finite_x(res):
    x = np.asarray(res[0], dtype="f8")
    return x[np.isfinite(x)]


# -- 1. the windowed query brackets its window -------------------------------------

_RAW = "raw level: samples strictly inside [t0, t1], no bracketing sample"
_FOLD = "raw fold: bucket time = member mean, the window edges are not re-anchored"
_START = ("pyramid level, window opening inside the recording's first bucket: the "
          "bucket time is its member MEAN, so even the padded + clipped read starts late")

# (t0 offset, span, max_points) and what the PLAIN query's line misses at each edge,
# in seconds (left, right): the answer every non-display reader keeps (pinned below)
_WINDOWS = [
    pytest.param(3607.0, 90.0, 1600, (3.0, 7.0), id="raw-90s"),
    pytest.param(3607.0, 1800.0, 50, (18.0, 22.0), id="fold-30min"),
    pytest.param(3607.0, 4 * 3600.0 - 10.0, 100, (0.0, 0.0), id="pyramid-4h"),
    pytest.param(7.0, 4 * 3600.0 - 10.0, 100, (68.0, 0.0),
                 id="pyramid-at-recording-start"),
]


@pytest.mark.parametrize(("t0_off", "span", "mp", "_plain"), _WINDOWS)
def test_store_query_line_reaches_both_window_edges(t0_off, span, mp, _plain):
    """Data exists on both sides of the window (same contiguous recording), so the
    drawn polyline must reach t0 and t1: a sample at-or-before t0 and one
    at-or-after t1 (the plot clips to its view).

    Was (strict xfails): only a mid-recording pyramid read reached the edges (it
    pads one bucket and clips it onto the edge); a raw read stopped at the first
    sample >= t0 (+3 s here, one sample interval at worst), a raw fold at the first
    bucket MEAN (+18 s), a pyramid read at a recording start at its first bucket
    mean (+68 s) — the edge gap changed with the read level a zoom landed on.
    Fixed for the chart (§22 I-15): its display read brackets the edges.

    REWRITTEN for the fix: the repro asked ZarrStore.query and Resolver.query to
    bracket. The hub's Query servicer IS ZarrStore.query, and every other reader of
    both (exports, analysis, procedures, the Timeline preview) must keep its exact
    answer, so bracketing is an opt-in of the chart's display read
    (Resolver.query_display(bracket=True)). It asserts that read; the plain reads
    are pinned unchanged by test_plain_reads_still_stop_short_of_the_edges."""
    st, _t = _slow_store()                               # 10 s cadence, 6 h
    t0 = BASE + t0_off                                   # 7 s after a sample
    t1 = t0 + span                                       # 3 s before one
    x = _finite_x(Resolver([st]).query_display("dev/slow", t0, t1, mp, bracket=True))
    assert len(x)
    assert x[0] <= t0, f"line starts {x[0] - t0:+.1f} s after the left edge"
    assert x[-1] >= t1, f"line ends {t1 - x[-1]:+.1f} s before the right edge"
    assert x[0] >= t0 - 10.0 and x[-1] <= t1 + 10.0      # ONE sample beyond, no more


@pytest.mark.parametrize(("t0_off", "span", "mp", "plain"), _WINDOWS)
def test_plain_reads_still_stop_short_of_the_edges(t0_off, span, mp, plain):
    """Pin (§22 I-15 is display-only): ZarrStore.query (the hub's Query servicer),
    Resolver.query and the display read without ``bracket`` answer exactly as
    before — the same arrays, the same edge gaps."""
    st, _t = _slow_store()
    t0 = BASE + t0_off
    t1 = t0 + span
    ref = st.query("dev/slow", t0, t1, mp)
    x = _finite_x(ref)
    assert (x[0] - t0, t1 - x[-1]) == pytest.approx(plain)
    for res in (Resolver([st]).query("dev/slow", t0, t1, mp),
                Resolver([st]).query_display("dev/slow", t0, t1, mp)[:2]):
        assert all(np.array_equal(np.asarray(a, "f8"), np.asarray(b, "f8"), equal_nan=True)
                   for a, b in zip(res, ref, strict=True))


def test_prefetch_tier_query_line_reaches_both_window_edges():
    """Was (strict xfail): PrefetchCache.query masks t >= t0 & t <= t1, so the
    hub-filled cache tier had no bracketing sample either. Fixed for the chart:
    its display read brackets the edges from the cache's raw samples (§22 I-15).
    REWRITTEN as above (the bracketing is the display read's opt-in); the cache's
    own query and Resolver.query are pinned unchanged."""
    _st, t = _slow_store()
    pc = PrefetchCache()
    pc.add_scalar("hub/slow", t, np.ones_like(t), float(t[0]), float(t[-1]))
    r = Resolver([])
    r.set_prefetch(pc)
    t0, t1 = BASE + 3607.0, BASE + 3697.0
    x = _finite_x(r.query_display("hub/slow", t0, t1, 1600, bracket=True))
    assert x[0] <= t0 and x[-1] >= t1
    for plain in (r.query("hub/slow", t0, t1, 1600), pc.query("hub/slow", t0, t1, 1600)):
        px = _finite_x(plain)
        assert (px[0] - t0, t1 - px[-1]) == pytest.approx((3.0, 7.0))


def test_bracketing_never_crosses_a_real_gap():
    """I-15: the edge sample is looked for only inside the coverage interval that
    holds the edge — a window opening just after a recording gap starts at the
    recording's first sample, not with a line from the sample before the gap; one
    opening just before a gap ends at the recording's last sample."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/g", name="g")
    a = BASE + np.arange(0.0, 600.0, 1.0)                # [0, 599]
    b = BASE + 1200.0 + np.arange(0.0, 600.0, 1.0)       # [1200, 1799]: a 600 s gap
    st.append("dev/g", a, np.ones_like(a), epoch="e0")
    st.append("dev/g", b, np.full_like(b, 2.0), epoch="e1")
    st.finalize_rollups("dev/g")
    r = Resolver([st])
    x, y, _ = r.query_display("dev/g", BASE + 1100.0, BASE + 1300.0, 400, bracket=True)
    fin = np.isfinite(x)
    assert x[fin][0] == BASE + 1200.0 and np.all(y[fin] == 2.0)
    x, y, _ = r.query_display("dev/g", BASE + 500.5, BASE + 900.0, 400, bracket=True)
    fin = np.isfinite(x)
    assert x[fin][0] == BASE + 500.0                     # the left edge: bracketed
    assert x[fin][-1] == BASE + 599.0 and np.all(y[fin] == 1.0)


# -- 2. "not loaded" vs "no data" --------------------------------------------------

def _hub_tier(store):
    """The REAL HubReadTier (its display-path error -> empty contract) over a fake
    Store stub backed by a real ZarrStore (the hub's Query servicer is store.query)."""
    from ferrodac.net import GRPC_AVAILABLE
    if not GRPC_AVAILABLE:
        pytest.skip("grpcio not installed")
    from ferrodac.net.readtier import HubReadTier

    class Stub:
        fail = False

        def GetCoverage(self, req, timeout=None):            # noqa: N802 — gRPC API
            return types.SimpleNamespace(intervals=[
                types.SimpleNamespace(t0=a, t1=b) for a, b in store.coverage(req.source)])

        def Query(self, req, timeout=None):                  # noqa: N802
            if self.fail:
                raise TimeoutError("DEADLINE_EXCEEDED")
            x, y = store.query(req.source, req.t0, req.t1, req.max_points or 2000)
            return types.SimpleNamespace(x=x, y=y)

    tier = HubReadTier.__new__(HubReadTier)                  # no channel: stub faked
    tier.stub, tier.token, tier.timeout = Stub(), "", 4.0
    tier.bulk_timeout, tier.page_values, tier._dtypes = 30.0, 500_000, None
    tier._cov_ttl, tier._cov_cache, tier._cov_inflight = 3.0, {}, set()
    tier._cov_lock, tier._reads = threading.Lock(), None
    return tier


def _on_worker(fn):
    """Run fn on a worker thread (as the ReadService does): HubReadTier.coverage
    blocks for a fresh answer only off the main thread."""
    box: dict = {}

    def run():
        try:
            box["res"] = ("ok", fn())
        except Exception as exc:                             # noqa: BLE001
            box["res"] = ("raised", type(exc))
    th = threading.Thread(target=run)
    th.start()
    th.join()
    return box["res"]


def _same(a, b) -> bool:
    if a[0] != b[0]:
        return False
    if a[0] == "raised":
        return a[1] is b[1]
    ra, rb = a[1], b[1]
    if not (isinstance(ra, tuple) and isinstance(rb, tuple) and len(ra) == len(rb)):
        return False
    try:
        return all(np.array_equal(np.asarray(p, "f8"), np.asarray(q, "f8"), equal_nan=True)
                   for p, q in zip(ra, rb, strict=True))
    except (TypeError, ValueError):
        return False


def test_a_span_the_hub_failed_to_serve_is_distinguishable_from_a_recording_gap():
    """Window [w0, w1]; the prefetch cache holds only its last 10 minutes (the
    nearest-head chunk). (A) the hub truly has nothing before c — a real gap.
    (B) the hub holds the whole window but its Query timed out. The chart must be
    able to show (A) as a gap and (B) as "loading / retry".

    Was: HubReadTier.query swallowed a failed RPC to empty and Resolver.query
    stitched without marking the span, so both read as identical arrays — a silent
    start at c, no marker. Fixed for the chart: it reads through
    Resolver.query_display, which lists (B)'s span as failed (§22 I-14).

    REWRITTEN for the fix: the repro compared Resolver.query results, whose
    contract (a failed tier reads as no data) every other caller keeps by design.
    It now compares the chart's display read, and pins that query() still answers
    both cases identically. Against the old code it fails on the missing
    Resolver.query_display, so it is an API pin, not a repro. The user-visible
    counterparts (a failed hub span keeps its drawing) are
    test_a_failed_hub_read_never_blanks_a_drawn_curve below and
    test_chart_hub_flicker.py's test_failed_hub_read_keeps_the_previous_drawing /
    test_failed_hub_coverage_read_is_not_drawn_as_no_data."""
    w0, w1 = BASE + 3600.0, BASE + 7200.0
    c = w1 - 600.0
    full, t = _slow_store("hub/p")
    late = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))  # the hub, real gap < c
    late.add_source("hub/p", name="p")
    m = t >= c
    late.append("hub/p", t[m], 1.0 + 0.1 * np.sin(t[m] / 300.0), epoch="e0")
    late.finalize_rollups("hub/p")

    def resolver(hub_store, fail):
        pc = PrefetchCache()
        k = (t >= c) & (t <= w1)
        pc.add_scalar("hub/p", t[k], 1.0 + 0.1 * np.sin(t[k] / 300.0), c, w1)
        hub = _hub_tier(hub_store)
        hub.stub.fail = fail
        r = Resolver([])
        r.set_prefetch(pc)
        r.set_remote(hub)
        return r

    gap = _on_worker(lambda: resolver(late, False).query_display("hub/p", w0, w1, 1600))
    failed = _on_worker(lambda: resolver(full, True).query_display("hub/p", w0, w1, 1600))
    assert gap[0] == failed[0] == "ok"
    assert gap[1][2] == []                             # (A): a gap, nothing failed
    assert failed[1][2] == [(w0, c)]                   # (B): the hub's span failed
    assert not _same(gap, failed)
    # every other reader keeps query()'s contract: a failed tier reads as no data
    plain_gap = _on_worker(lambda: resolver(late, False).query("hub/p", w0, w1, 1600))
    plain_failed = _on_worker(lambda: resolver(full, True).query("hub/p", w0, w1, 1600))
    assert _same(plain_gap, plain_failed)


# -- 3. the chart: real ChartPanel + ChartFeed ------------------------------------

class _Reads:
    """Hand-fired ReadService.query: `land(i)` runs request i's resolver read on a
    worker thread (as the pool does) and delivers it on this (GUI) thread."""

    def __init__(self, resolver):
        self.resolver = resolver
        self.pending = []

    def query(self, series, t0, t1, mp, key=None, on_result=None, on_error=None):
        self.pending.append((series, t0, t1, mp, on_result, on_error, self.resolver.query))

    def query_display(self, series, t0, t1, mp, key=None, on_result=None, on_error=None,
                      bracket=False):
        """The chart display read (Resolver.query_display, DESIGN §22 I-14; a parked
        chart's read brackets its edges, I-15)."""
        def read(s, a, b, n, r=self.resolver.query_display):
            return r(s, a, b, n, bracket=bracket)
        self.pending.append((series, t0, t1, mp, on_result, on_error, read))

    def call(self, fn, *, key, on_result=None, on_error=None):
        pass

    def land_all(self):
        todo, self.pending = self.pending, []
        for series, t0, t1, mp, on_result, on_error, read in todo:
            kind, res = _on_worker(lambda s=series, a=t0, b=t1, n=mp, r=read:
                                   r(s, a, b, n))
            if kind == "ok":
                on_result(res)
            elif on_error is not None:
                on_error(res)


class _Replay:
    class playback:                                          # noqa: N801
        @staticmethod
        def _is_trace(_k):
            return False


def _chart(qapp, key):
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.resize(900, 300)
    p.show()
    p.add_source(key, types.SimpleNamespace(unit="", name=key, label=key))
    p.apply_config({"logy": False})
    qapp.processEvents()
    return p


def _rig(qapp, resolver, key, n_panels=1, w=(BASE, BASE + 3600.0)):
    """Parked on window `w` with the owned envelopes drawn (what a Timeline load
    does: park_window -> _replay_reset -> clear_history + reconcile(force))."""
    panels = [_chart(qapp, key) for _ in range(n_panels)]
    reads = _Reads(resolver)
    tc = TimeContext(width=w[1] - w[0], now_fn=lambda: w[1] + 3600.0)
    cf = ChartFeed(panels=lambda: panels, resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _Replay())
    cf._is_derived = lambda _k: False
    tc.park_window(*w)
    for p in panels:
        p.clear_history()
    cf.reconcile(force=True)
    reads.land_all()
    qapp.processEvents()
    return panels, reads, tc, cf


def _view(p):
    (a, b), _ = p._pi.vb.viewRange()
    return a, b


def _gesture(qapp, cf, p, lo, hi):
    """A settled user pan/zoom: X moved, then the debounced zoom re-query."""
    p.plot.setXRange(lo, hi, padding=0)
    qapp.processEvents()
    cf.on_chart_zoom(p, lo, hi)


def _drawn_edges(p, key):
    x = np.asarray(p._buf[key].x)
    return (float(x[0]), float(x[-1])) if len(x) else (np.inf, -np.inf)


def test_pan_into_the_past_after_a_zoom_keeps_the_left_edge_drawn(qapp):
    """Was: a zoom re-query REPLACED the whole curve with its sub-window
    (set_window_curve, owned): a pan showed blank plot until the next debounced
    re-query landed. Fixed: it is spliced over its own span (§22 I-12)."""
    st, _ = _slow_store("dev/a", dt=1.0, hours=1.0)
    (p,), reads, _tc, cf = _rig(qapp, Resolver([st]), "dev/a")
    _gesture(qapp, cf, p, BASE + 1800.0, BASE + 1860.0)
    reads.land_all()                                   # the 60 s detail landed
    p.plot.setXRange(BASE + 1770.0, BASE + 1830.0, padding=0)   # drag 30 s back
    qapp.processEvents()                               # (re-query not landed yet)
    first, _last = _drawn_edges(p, "dev/a")
    assert first <= _view(p)[0], (
        f"the line starts {first - _view(p)[0]:.0f} s into the view")


def test_zoom_out_after_a_zoom_keeps_the_window_drawn(qapp):
    """Was: a zoom re-query REPLACED the whole curve with its sub-window: zooming
    back out showed only that sliver. Fixed: it is spliced (§22 I-12)."""
    st, _ = _slow_store("dev/a", dt=1.0, hours=1.0)
    (p,), reads, _tc, cf = _rig(qapp, Resolver([st]), "dev/a")
    _gesture(qapp, cf, p, BASE + 1800.0, BASE + 1860.0)
    reads.land_all()
    p.plot.setXRange(BASE, BASE + 3600.0, padding=0)  # wheel back out
    qapp.processEvents()
    first, last = _drawn_edges(p, "dev/a")
    assert first <= BASE + 1.0 and last >= BASE + 3598.0, (
        f"drawn [{first - BASE:.0f}, {last - BASE:.0f}] of a [0, 3600] view")


def test_a_failed_hub_read_never_blanks_a_drawn_curve(qapp):
    """Was: HubReadTier.query turned a failed RPC into an empty result and ChartFeed
    applied it as the owned curve: the drawn line vanished until a later query
    succeeded. Fixed: the display read reports the span as failed and the drawing
    there is kept (§22 I-14)."""
    hub_store, _ = _slow_store("hub/p", dt=1.0, hours=1.0)
    hub = _hub_tier(hub_store)
    r = Resolver([])
    r.set_remote(hub)
    (p,), reads, _tc, cf = _rig(qapp, r, "hub/p")
    assert len(p._buf["hub/p"]) > 1000                 # the parked window is drawn
    hub.stub.fail = True                               # the hub is busy: deadline
    _gesture(qapp, cf, p, BASE + 1000.0, BASE + 1100.0)
    reads.land_all()
    qapp.processEvents()
    a, b = _view(p)
    x = np.asarray(p._buf["hub/p"].x)
    assert ((x >= a) & (x <= b)).sum() > 10, "the curve vanished from the view"


def _dashboard_zoom(cf, p, lo, hi, linked):
    """The settled gesture through the REAL Dashboard glue (Dashboard._chart_zoomed,
    View ▸ Link time axes on or off) into ChartFeed.on_chart_zoom."""
    from ferrodac.ui.workspace import Dashboard
    dash = types.SimpleNamespace(on_chart_zoom=cf.on_chart_zoom, x_link_enabled=linked)
    Dashboard._chart_zoomed(dash, p, lo, hi)


def test_a_zoom_on_one_chart_leaves_an_unlinked_chart_drawn(qapp):
    """Was: ChartFeed.on_chart_zoom re-queries EVERY chart for the gesture's range,
    so with View > Link time axes off a chart that never moved got its curve
    replaced by a sliver (and an autoranging one refitted its view onto it). Fixed
    by the splice (§22 I-12): the unmoved chart keeps its curve; and since phase C
    (C2) an unlinked chart is not re-queried at all: its curve stays exactly as it
    was, and the moved chart's range never enters its spec."""
    st, _ = _slow_store("dev/a", dt=0.1, hours=1.0)   # the base is coarser
    (pa, pb), reads, _tc, cf = _rig(qapp, Resolver([st]), "dev/a", n_panels=2)
    b0, b1 = _view(pb)
    xb, yb = (np.array(v) for v in (pb._buf["dev/a"].x, pb._buf["dev/a"].y))
    spec_b = cf._view.get(id(pb))                          # its framed window
    pa.plot.setXRange(BASE + 1000.0, BASE + 1100.0, padding=0)   # pb is NOT moved
    qapp.processEvents()
    _dashboard_zoom(cf, pa, BASE + 1000.0, BASE + 1100.0, linked=False)
    reads.land_all()
    qapp.processEvents()
    first, last = _drawn_edges(pb, "dev/a")
    assert first <= BASE + 1.0 and last >= BASE + 3598.0, (
        f"unlinked chart now draws [{first - BASE:.0f}, {last - BASE:.0f}]")
    assert _view(pb) == (b0, b1)
    buf = pb._buf["dev/a"]
    assert np.array_equal(buf.x, xb) and np.array_equal(buf.y, yb), (
        "the unlinked chart's curve was re-drawn for the other chart's range")
    assert cf._view.get(id(pb)) == spec_b == (BASE, BASE + 3600.0)
    assert cf._view[id(pa)] == (BASE + 1000.0, BASE + 1100.0)


def test_a_zoom_on_a_linked_chart_re_queries_its_siblings(qapp):
    """The control for C2: with View ▸ Link time axes on, the siblings moved with the
    gesture (the X-link), so each is re-queried for the new range and draws its
    detail there."""
    st, _ = _slow_store("dev/a", dt=0.1, hours=1.0)   # the base is coarser
    (pa, pb), reads, _tc, cf = _rig(qapp, Resolver([st]), "dev/a", n_panels=2)
    for p in (pa, pb):                                     # the X-link moved both
        p.plot.setXRange(BASE + 1000.0, BASE + 1100.0, padding=0)
    qapp.processEvents()
    _dashboard_zoom(cf, pa, BASE + 1000.0, BASE + 1100.0, linked=True)
    reads.land_all()
    qapp.processEvents()
    for p in (pa, pb):
        x = np.asarray(p._buf["dev/a"].x)
        assert ((x >= BASE + 1000.0) & (x <= BASE + 1100.0)).sum() >= 900   # 10 Hz detail
        assert cf._view[id(p)] == (BASE + 1000.0, BASE + 1100.0)


def test_a_parked_window_is_drawn_edge_to_edge(qapp):
    """Was: a parked chart autoranged X to its DATA with pyqtgraph's padding (charts
    ignored set_time_window) and the query had no bracketing samples: the line
    stopped short of both edges. Fixed: a navigation frames the chart on exactly
    the window, its base reaches one window width past it and the parked read
    brackets its edges (§22 I-15)."""
    st, _ = _slow_store()                              # 10 s cadence, 6 h
    w = (BASE + 3607.0, BASE + 7203.0)                 # data on both sides
    (p,), _reads, _tc, _cf = _rig(qapp, Resolver([st]), "dev/slow", w=w)
    a, b = _view(p)
    first, last = _drawn_edges(p, "dev/slow")
    assert first <= a and last >= b, (
        f"view [{a - w[0]:+.0f}, {b - w[1]:+.0f}] vs window; line "
        f"[{first - a:+.1f} s from left, {b - last:+.1f} s from right]")


# -- 4. waterfalls ------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason="_time_binned keeps only scans with t0 <= t <= "
                   "t1 (and query_trace reads exactly [t0, t1]): the rows before the "
                   "first in-window scan stay blank though the scan before t0 holds there")
def test_waterfall_holds_the_scan_before_the_window_into_its_first_rows(qapp):
    from ferrodac.ui.panels import _time_binned
    t0, t1 = BASE + 5.0, BASE + 305.0                  # a scan every 10 s from BASE
    scans = [(BASE + 10.0 * i, np.full(8, float(i), np.float32)) for i in range(32)]
    img, m = _time_binned(scans, t0, t1, 300)          # 1 row per second
    assert m == 8
    assert np.isfinite(img[0]).all(), "the first rows are blank before the first scan"
