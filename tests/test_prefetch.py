"""Playback prefetch (DESIGN §12.1): the RAM cache tier, the prefetcher that fills
it from the hub ahead of the head, and the tick_play buffer gate.

The whole point: GUI-thread reads stay LOCAL (never block on the socket) yet hub
history is still shown, because the prefetcher pulls it into the local cache; and
replay HOLDS at the buffer edge rather than silently slowing (speed stays honest).
"""

import types

import numpy as np

from ferrodac.core.history import HistoryBuffer
from ferrodac.store import RamTier, Resolver, TimeContext
from ferrodac.store.intervals import intersect, subtract
from ferrodac.store.prefetch import PrefetchCache
from ferrodac.store.prefetcher import PlaybackPrefetcher


# -- interval algebra --------------------------------------------------------
def test_interval_intersect_and_subtract():
    assert intersect([(0, 10)], [(3, 5), (8, 12)]) == [(3, 5), (8, 10)]
    assert subtract([(0, 10)], [(3, 5)]) == [(0, 3), (5, 10)]
    assert subtract([(0, 10)], []) == [(0, 10)]
    assert subtract([(0, 10)], [(0, 10)]) == []
    assert subtract([(0, 10)], [(-5, 2), (8, 20)]) == [(2, 8)]


# -- the cache tier ----------------------------------------------------------
def test_prefetch_cache_tier_protocol():
    c = PrefetchCache()
    t = np.arange(100.0, 110.0, 1.0)
    c.add_scalar("s", t, t * 2, 100.0, 110.0)
    assert c.has("s")
    assert c.coverage("s") == [(100.0, 110.0)]        # the FETCHED range IS the coverage
    rt, rv = c.read_raw("s", 102.0, 105.0)
    assert list(rt) == [102, 103, 104, 105] and list(rv) == [204, 206, 208, 210]
    # a fetched-but-EMPTY span is still "covered", so it is never re-requested
    c.add_scalar("s", [], [], 110.0, 120.0)
    assert c.coverage("s") == [(100.0, 120.0)]
    assert len(c.read_raw("s", 110.0, 120.0)[0]) == 0


def test_prefetch_cache_evicts_far_from_focus():
    c = PrefetchCache(max_bytes=2000, keep_s=200.0)
    for base in (0.0, 1000.0, 2000.0):
        t = np.arange(base, base + 60, 1.0)
        c.add_scalar("s", t, t, base, base + 60)
    c.set_focus(2000.0)
    t = np.arange(2060.0, 2120.0, 1.0)
    c.add_scalar("s", t, t, 2060.0, 2120.0)           # push over the cap → evict far data
    assert len(c.read_raw("s", 0.0, 60.0)[0]) == 0    # dropped (far from focus)
    assert len(c.read_raw("s", 2000.0, 2120.0)[0]) > 0  # kept (near focus)


# -- the prefetcher ----------------------------------------------------------
class _FakeHub:
    """Stand-in HubReadTier: scalar data v = 10·t over [0, 1000] for source 's'."""

    def coverage(self, s):
        return [(0.0, 1000.0)]

    def source_dtype(self, s):
        return "scalar"

    def read_raw(self, s, t0, t1):
        t = np.arange(np.ceil(t0), np.floor(t1) + 1, 1.0)
        return t, t * 10.0

    def read_raw_trace(self, s, t0, t1):
        return []


def _fake_tc(head, playing=False, width=10.0, speed=1.0):
    return types.SimpleNamespace(
        nav=0, playing=playing, head=head, speed=speed,
        window=(head - width, head), subscribe=lambda cb: (lambda: None))


def _wired(head, **tc_kw):
    cache = PrefetchCache()
    resolver = Resolver([])
    resolver.set_prefetch(cache)
    hub = _FakeHub()
    resolver.set_remote(hub)                          # local_only drops hub, keeps cache
    tc = _fake_tc(head, **tc_kw)
    pf = PlaybackPrefetcher(resolver=resolver, hub=hub, cache=cache, tc=tc,
                            sources_fn=lambda: ["s"], now_fn=lambda: 1000.0)
    return pf, cache, resolver


def test_prefetcher_fills_the_parked_window_from_the_hub():
    pf, cache, resolver = _wired(head=500.0)          # parked, window [490,500]
    pf._pass()                                        # one synchronous pass (no thread)
    assert cache.has("s")
    lo, hi = cache.coverage("s")[0]
    assert lo <= 490.0 and hi >= 500.0
    # a LOCAL-ONLY read (the GUI-thread path) now returns the hub data via the cache
    t, v = resolver.read_raw("s", 492.0, 498.0, local_only=True)
    assert len(t) > 0 and np.allclose(v, t * 10.0)


def test_the_prefetcher_reports_where_its_fills_brought_data():
    """take_filled() (ChartFeed.refresh redraws a drawn curve only where a fill brought
    data it does not show): the sample extents of the chunks fetched WITH data since
    the last call; a fetched-but-empty chunk is not reported; each call drains."""
    pf, cache, _ = _wired(head=500.0)
    assert pf.take_filled() == {}
    pf._pass()
    got = pf.take_filled()
    assert list(got) == ["s"]
    lo = min(a for a, _b in got["s"])
    hi = max(b for _a, b in got["s"])
    assert 490.0 <= lo <= 491.0 and hi >= 500.0       # integer-second samples
    assert pf.take_filled() == {}                     # drained
    pf._fetch_chunk("s", "scalar", 600.2, 600.8)      # a chunk with no sample in it
    assert pf.take_filled() == {}


def test_prefetcher_watermark_reaches_lookahead_when_filled():
    pf, cache, _ = _wired(head=500.0, playing=True, speed=1.0)
    pf._pass()
    wm = pf.buffered_until()
    assert wm is not None and wm >= 503.0             # head + realtime look-ahead, filled


def test_runway_ahead_of_head_is_prefetched_so_play_can_advance():
    """The buffer gate holds play at the watermark; if the prefetcher only filled the
    window BEHIND the head (never the runway AHEAD), the watermark would pin AT the
    head and Play would never advance — the reported 'hit play, nothing happens' bug.
    Even PARKED, the runway [head, head+lookahead] must be cached so the watermark
    LEADS the head."""
    pf, cache, _ = _wired(head=500.0)                 # PARKED, window [490,500]
    pf._pass()
    lo, hi = cache.coverage("s")[0]
    assert lo <= 490.0 and hi > 500.0, cache.coverage("s")   # cached PAST the head
    assert pf.buffered_until() > 500.0                # gate leads the head → not pinned


def test_prefetcher_pin_writes_hub_data_into_the_durable_store(tmp_path):
    from ferrodac.store import ZarrStore
    store = ZarrStore(str(tmp_path / "pinned.zarr"))
    pf = PlaybackPrefetcher(resolver=Resolver([]), hub=_FakeHub(),
                            cache=PrefetchCache(), tc=_fake_tc(500.0),
                            sources_fn=lambda: ["s"], store=store)
    assert pf._pin_source("s", 100.0, 110.0, "pin-1")
    t, v = store.read_raw("s", 100.0, 110.0)
    assert len(t) > 0 and np.allclose(v, t * 10.0)    # durable now (survives restart)


# -- review regressions: never silently skip hub data (§12.1) ----------------
def test_rpc_failure_is_retried_but_a_genuine_gap_is_marked():
    """The two 'empties' must be handled oppositely (§12.1): an RPC FAILURE (raises)
    must NOT be cached — retried, never masking real data; a GENUINE no-data range
    (empty result, no error) MUST be cached — so play advances across a <30 s
    recording gap instead of freezing there forever."""
    # (a) a failure raises → not cached, retried
    class _Flaky(_FakeHub):
        fail = True

        def read_raw(self, s, t0, t1):
            if self.fail:
                raise RuntimeError("simulated RPC timeout")     # a FAILURE raises
            return super().read_raw(s, t0, t1)

    cache = PrefetchCache()
    resolver = Resolver([])
    resolver.set_prefetch(cache)
    hub = _Flaky()
    resolver.set_remote(hub)
    pf = PlaybackPrefetcher(resolver=resolver, hub=hub, cache=cache,
                            tc=_fake_tc(500.0), sources_fn=lambda: ["s"],
                            now_fn=lambda: 1000.0)
    pf._pass()
    assert not cache.has("s")                            # failure NOT cached
    hub.fail = False
    pf._pass()
    assert cache.has("s")                                # recovers on retry

    # (b) a genuine gap (empty, no error) IS cached → play doesn't stall on it
    class _GapHub(_FakeHub):
        def read_raw(self, s, t0, t1):                   # no samples in [200,240]
            t, v = super().read_raw(s, t0, t1)
            m = (t < 200.0) | (t > 240.0)
            return t[m], v[m]

    c2 = PrefetchCache()
    r2 = Resolver([])
    r2.set_prefetch(c2)
    g = _GapHub()
    r2.set_remote(g)
    pf2 = PlaybackPrefetcher(resolver=r2, hub=g, cache=c2, sources_fn=lambda: ["s"],
                             tc=_fake_tc(220.0, width=40.0), now_fn=lambda: 1000.0)
    pf2._pass()
    lo, hi = c2.coverage("s")[0]
    assert lo <= 200.0 and hi >= 220.0                   # the empty gap IS marked covered
    assert len(c2.read_raw("s", 205.0, 235.0)[0]) == 0   # reads back empty (a true gap)


def test_watermark_holds_after_a_scrub_until_recomputed():
    """A nav bump (scrub) makes the old watermark meaningless; the gate must HOLD at
    the head, not gate against the pre-scrub value (which let play skip hub data)."""
    pf, _cache, _res = _wired(head=500.0, playing=True, speed=1.0)
    pf._pass()
    assert pf.buffered_until() is not None               # fresh for nav=0
    pf.tc.nav = 1                                         # a scrub happened
    assert pf.buffered_until() == pf.tc.head              # stale → HOLD at head
    pf._pass()                                            # recompute for nav=1
    assert pf.buffered_until() is not None                # fresh again


def test_a_source_with_no_hub_coverage_does_not_gate():
    """A source the hub doesn't back (derived processor output, local-only, offline,
    image) must NOT gate the hub buffer — else it pins play at the head forever ('always
    buffering, never advancing'). Its watermark is None, so it drops out of the min."""
    class _NoCov(_FakeHub):
        def coverage(self, s):
            return []

    cache = PrefetchCache()
    resolver = Resolver([RamTier(HistoryBuffer())])
    resolver.set_prefetch(cache)
    hub = _NoCov()
    resolver.set_remote(hub)
    t = np.arange(400.0, 481.0)
    cache.add_scalar("s", t, t, 400.0, 480.0)            # local data runs to 480
    pf = PlaybackPrefetcher(resolver=resolver, hub=hub, cache=cache,
                            tc=_fake_tc(450.0, playing=True), sources_fn=lambda: ["s"],
                            now_fn=lambda: 1000.0)
    pf._pass()
    assert pf.buffered_until() is None                   # no hub data → no gate (free play)


def test_a_non_hub_source_does_not_pin_a_hub_backed_one():
    """The reported 'always buffering' bug: dashboard.source_keys feeds BOTH hub-backed
    AND non-hub (derived/offline) sources to the prefetcher. A non-hub source must not
    drag the gate down to the head — the watermark reflects only the hub-backed one."""
    class _Partial(_FakeHub):
        def coverage(self, s):
            return [(0.0, 1000.0)] if s == "hub/a" else []      # only hub/a is on the hub

        def read_raw(self, s, t0, t1):
            if s != "hub/a":
                return np.array([]), np.array([])
            return super().read_raw(s, t0, t1)

    cache = PrefetchCache()
    resolver = Resolver([])
    resolver.set_prefetch(cache)
    hub = _Partial()
    resolver.set_remote(hub)
    pf = PlaybackPrefetcher(resolver=resolver, hub=hub, cache=cache,
                            tc=_fake_tc(500.0, playing=True),
                            sources_fn=lambda: ["hub/a", "derived/x"],
                            now_fn=lambda: 1000.0)
    pf._pass()
    wm = pf.buffered_until()
    assert wm is not None and wm > 500.0                 # gated by hub/a's runway, not pinned


# -- the backfill follows the display spec (DESIGN §22 I-15, 2026-12-15) -----------
class _CountingHub(_FakeHub):
    """_FakeHub over two sources that counts its reads per source."""

    def __init__(self):
        self.reads: dict = {}

    def read_raw(self, s, t0, t1):
        self.reads[s] = self.reads.get(s, 0) + 1
        return super().read_raw(s, t0, t1)


def _spec_wired(head, spans=(), shown=None, cache=None, width=10.0, charted=None):
    cache = cache if cache is not None else PrefetchCache()
    resolver = Resolver([])
    resolver.set_prefetch(cache)
    hub = _CountingHub()
    resolver.set_remote(hub)
    pf = PlaybackPrefetcher(resolver=resolver, hub=hub, cache=cache,
                            tc=_fake_tc(head, width=width), sources_fn=lambda: ["s", "u"],
                            now_fn=lambda: 1000.0, chunk_s=10.0, per_pass=64,
                            spans_fn=lambda: spans,
                            display_sources_fn=None if shown is None else (lambda: shown),
                            span_sources_fn=None if charted is None else (lambda: charted))
    return pf, cache, hub


def test_the_backfill_follows_what_the_parked_charts_show():
    """The parked charts' base spans (the window and the view with margins,
    ChartFeed.prefetch_spans) are backfilled too — after the window itself — so a pan
    past the window edge reads locally; nothing past now."""
    pf, cache, _hub = _spec_wired(500.0, spans=[(300.0, 520.0), (900.0, 1200.0)])
    pf._pass()
    cov = cache.coverage("s")
    assert cov[0][0] <= 300.0 and any(a <= 490.0 and b >= 520.0 for a, b in cov)
    assert any(a <= 900.0 for a, b in cov) and max(b for _a, b in cov) <= 1000.0


def test_the_backfill_reads_only_the_routed_sources():
    """Phase 2 reads only the sources routed somewhere (a display or a processor);
    the play runway (phase 1, the gate) still covers every source."""
    pf, cache, hub = _spec_wired(500.0, shown=["s"])
    pf._pass()
    lo_s = min(a for a, _b in cache.coverage("s"))
    lo_u = min(a for a, _b in cache.coverage("u"))
    assert lo_s <= 490.0                                 # the window: backfilled
    assert lo_u >= 500.0                                 # the runway only


def test_the_chart_margins_are_backfilled_only_for_the_curves_the_charts_draw():
    """Review of phase B: the margins past the window (the charts' base spans) are
    backfilled only for the curves the parked charts draw there (ChartFeed.
    prefetch_keys) — a trace on a waterfall (it bins only the window) or a gauge's
    value reads the window, never the margins: a trace's margin was 2x the window's
    trace data in extra hub reads, competing with the chart's own reads. If the
    call fails, no margin is backfilled (the chart reads them itself)."""
    pf, cache, hub = _spec_wired(500.0, spans=[(300.0, 520.0)], charted=["s"])
    pf._pass()
    assert min(a for a, _b in cache.coverage("s")) <= 300.0     # the chart's margin
    assert min(a for a, _b in cache.coverage("u")) >= 490.0     # the window only
    pf, cache, hub = _spec_wired(500.0, spans=[(300.0, 520.0)], charted=["s"])

    def broken():
        raise RuntimeError("gone")
    pf.span_sources_fn = broken
    pf._pass()
    assert min(a for a, _b in cache.coverage("s")) >= 490.0     # the window only


def test_the_backfill_falls_back_to_every_source_when_the_routes_are_unavailable():
    """display_sources_fn is the Dashboard's (called on the prefetch worker): if it
    raises, the pass backfills every source, as before, instead of failing."""
    pf, cache, _hub = _spec_wired(500.0)

    def broken():
        raise RuntimeError("dictionary changed size during iteration")
    pf.display_sources_fn = broken
    pf._pass()
    assert min(a for a, _b in cache.coverage("u")) <= 490.0


def test_a_window_bigger_than_the_cache_settles_instead_of_thrashing():
    """The backfill stops before the cache is full: a window that does not fit is
    filled up to the cap once, and later passes neither evict nor refetch (they used
    to trim around the head and fetch the evicted chunks again, every pass)."""
    cache = PrefetchCache(max_bytes=8000, keep_s=1800.0)  # ~500 samples (t, v: 16 B)
    pf, cache, hub = _spec_wired(500.0, cache=cache, width=400.0)
    for _ in range(4):
        pf._pass()
    n = dict(hub.reads)
    assert cache.full() and cache._bytes <= cache._max
    for _ in range(4):
        pf._pass()
    assert hub.reads == n                                # settled: no refetch


def test_eviction_keeps_what_the_charts_show_first():
    """Over the cap, data outside the protected spans (what the charts show, the
    runway) and the focus neighbourhood goes first; a full cache of a window no
    chart shows any more is dropped so the new one can fill."""
    c = PrefetchCache(max_bytes=3000, keep_s=60.0)        # 3 × 60 samples fit, 4 do not
    for base in (0.0, 1000.0, 2000.0):
        t = np.arange(base, base + 60, 1.0)
        c.add_scalar("s", t, t, base, base + 60)
    c.set_focus(2000.0)
    c.set_protect([(1000.0, 1060.0)])
    t = np.arange(2060.0, 2120.0, 1.0)
    c.add_scalar("s", t, t, 2060.0, 2120.0)              # over the cap
    assert len(c.read_raw("s", 0.0, 60.0)[0]) == 0       # unprotected, far: dropped
    assert len(c.read_raw("s", 1000.0, 1060.0)[0]) > 0   # protected: kept
    c.set_protect([(2000.0, 2120.0)])                    # navigated: [1000, 1060] unshown
    c.evict_unprotected()
    assert len(c.read_raw("s", 1000.0, 1060.0)[0]) == 0
    assert len(c.read_raw("s", 2000.0, 2120.0)[0]) > 0


def test_a_full_cache_of_protected_data_is_not_rebuilt_on_every_pass():
    """Once the cache is nearly full the prefetcher calls evict_unprotected() on every
    pass (4x a second). With everything protected there is nothing to drop, and the
    arrays are left as they are: rebuilding them (a boolean mask and a copy of every
    cached series, under the lock the GUI thread's has()/coverage() take) cost tens of
    ms per pass for a cache of a few hundred MiB."""
    cache = PrefetchCache(max_bytes=8000, keep_s=1800.0)
    pf, cache, _hub = _spec_wired(500.0, cache=cache, width=400.0)
    for _ in range(4):
        pf._pass()
    assert cache.full()
    arrays = {s: cache._sc[s] for s in cache._sc}
    cov = {s: cache.coverage(s) for s in cache._sc}
    for _ in range(3):
        pf._pass()
    assert arrays and all(cache._sc[s] is arrays[s] for s in arrays)   # not rebuilt
    assert {s: cache.coverage(s) for s in cache._sc} == cov


def test_pin_only_fetches_what_the_store_lacks_no_duplication(tmp_path):
    """Pin must subtract the durable coverage (idempotent, no boundary dup) — else
    an overlap duplicates every sample in the permanent record."""
    from ferrodac.store import ZarrStore
    store = ZarrStore(str(tmp_path / "pin.zarr"))
    store.add_source("s")
    lt = np.arange(100.0, 151.0)
    store.append("s", lt, lt * 10.0, epoch="local")      # [100,150] already durable
    pf = PlaybackPrefetcher(resolver=Resolver([]), hub=_FakeHub(),
                            cache=PrefetchCache(), tc=_fake_tc(500.0),
                            sources_fn=lambda: ["s"], store=store)
    assert pf._pin_source("s", 100.0, 200.0, "pin-1")    # pins only the [150,200] gap
    t, _v = store.read_raw("s", 100.0, 200.0)
    assert len(t) == len(np.unique(t))                   # NO duplicate rows
    n = len(t)
    assert pf._pin_source("s", 100.0, 200.0, "pin-2") is False   # re-pin: idempotent no-op
    assert len(store.read_raw("s", 100.0, 200.0)[0]) == n


def test_pin_epoch_names_unique_across_instances(tmp_path):
    """The pin sequence restarts at 1 in every prefetcher (one per hub connect):
    two pins of the same t0 from two instances used to share the epoch name, so
    the second tail-appended into the first's epoch (store-F26)."""
    import time

    from ferrodac.store import ZarrStore
    store = ZarrStore(str(tmp_path / "pin.zarr"))

    def pf():
        return PlaybackPrefetcher(resolver=Resolver([]), hub=_FakeHub(),
                                  cache=PrefetchCache(), tc=_fake_tc(500.0),
                                  sources_fn=lambda: ["s"], store=store)

    assert pf().pin_sync(100.0, 110.0) == 1
    time.sleep(0.002)                                    # a later millisecond
    assert pf().pin_sync(100.0, 120.0) == 1              # pins only (110, 120]
    eps = [ep for (k, ep) in store.epoch_lengths() if k == "s"]
    assert len(eps) == 2 and len(set(eps)) == 2, eps
    assert all(ep.startswith("pin-100-") for ep in eps)
    assert store.syncable_epoch_lengths() == {}          # hub data: never uploaded


# -- the tick gate -----------------------------------------------------------
def test_tick_play_holds_at_the_buffer_watermark_then_resumes():
    tc = TimeContext(now_fn=lambda: 1_000_000.0)
    tc.head, tc.width = 100.0, 10.0
    tc.playing, tc.following, tc.speed = True, False, 10.0
    tc.set_buffer_gate(lambda: 105.0)                 # buffered only to 105
    tc.tick_play(1.0)                                 # wants +10 → 110, gated
    assert tc.head == 105.0 and tc.buffering          # HELD at the edge, honest speed
    tc.tick_play(1.0)                                 # still gated at 105 → no further
    assert tc.head == 105.0 and tc.buffering
    tc.set_buffer_gate(lambda: 500.0)                 # buffer caught up
    tc.tick_play(1.0)                                 # +10 → 115, ungated
    assert tc.head == 115.0 and not tc.buffering


def test_no_gate_means_free_play():
    tc = TimeContext(now_fn=lambda: 1_000_000.0)
    tc.head, tc.playing, tc.following, tc.speed = 100.0, True, False, 5.0
    tc.tick_play(1.0)                                 # no gate installed → advances fully
    assert tc.head == 105.0 and not tc.buffering
