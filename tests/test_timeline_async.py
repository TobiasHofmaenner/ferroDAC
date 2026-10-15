"""Timeline: no coverage or catalog I/O on the GUI thread (UC-10).

The Timeline used to scan coverage synchronously on the GUI thread at open
(one resolver.coverage per source), whenever the source set changed (a hub RPC
per source), and twice per source when the calendar opened; and it listed the
durable store's sources on every 500 ms tick. Now coverage is seeded from the
ReadService cache and filled by its async refresh, the catalog is listed on the
read pool, and the calendar reads the ribbon's coverage.

The resolver and store here are spies that record the thread of every
coverage()/sources() call; the ReadService delivers into a list the test drains
on the main (GUI) thread, the way the app's GuiBridge marshals results.
"""

import threading
import time

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

from ferrodac.store.asyncread import ReadService  # noqa: E402
from ferrodac.store.replay import TimeContext  # noqa: E402


class _Calls:
    def __init__(self):
        self._lock = threading.Lock()
        self.log = []                        # (name, series, thread ident)

    def rec(self, name, series=None):
        with self._lock:
            self.log.append((name, series, threading.get_ident()))

    def on(self, ident):
        with self._lock:
            return [c for c in self.log if c[2] == ident]

    def clear(self):
        with self._lock:
            self.log.clear()


class SpyResolver:
    def __init__(self, cover, calls):
        self.cover = cover
        self.calls = calls

    def coverage(self, series, local_only=False):
        self.calls.rec("coverage" if local_only else "coverage-all-tiers", series)
        return list(self.cover.get(series, []))

    def source_dtype(self, series):
        return "scalar"

    def query(self, series, t0, t1, max_points=2000):
        return np.array([t0, t1]), np.array([1.0, 2.0])


class SpyStore:
    def __init__(self, keys, calls):
        self.keys = list(keys)
        self.calls = calls

    def sources(self):
        self.calls.rec("sources")
        return list(self.keys)


def _drain(qapp, deferred, cond, timeout=5.0):
    """Pump Qt events (unless qapp is None) and run queued ReadService deliveries
    on this (GUI) thread until cond() holds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if qapp is not None:
            qapp.processEvents()
        while deferred:
            deferred.pop(0)()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def _bars(win, key):
    """The intervals the ribbon currently draws for `key` (() if none)."""
    st = win.ribbon._bar_state.get(key)
    return st[1] if st else ()


def _open(cover, keys, tc=None):
    from ferrodac.ui.timeline import TimelineWindow
    calls = _Calls()
    resolver = SpyResolver(cover, calls)
    store = SpyStore(keys, calls)
    deferred = []
    reads = ReadService(resolver, deliver=deferred.append)
    win = TimelineWindow(resolver, store, tc or TimeContext(), reads=reads)
    return win, reads, calls, store, deferred


def _close(win, reads):
    win.close()
    reads.shutdown()


@pytest.mark.ui
def test_timeline_open_does_no_coverage_io_on_gui_thread(qapp):
    now = time.time()
    cover = {"dev/a": [(now - 3000.0, now - 2000.0), (now - 1000.0, now)],
             "dev/b": [(now - 500.0, now)]}
    main = threading.get_ident()
    win, reads, calls, _store, deferred = _open(cover, list(cover))
    try:
        assert _drain(qapp, deferred,
                      lambda: all(_bars(win, k) for k in cover)), win.ribbon._bar_state
        assert calls.on(main) == [], calls.on(main)       # nothing on the GUI thread
        assert {c[0] for c in calls.log} == {"coverage-all-tiers", "sources"}  # off it
        assert win.ribbon._rows == ["dev/a", "dev/b"]      # the catalog's rows
        for k, ivs in cover.items():
            assert _bars(win, k) == tuple(ivs)
            assert win.ribbon._bars[k].isVisible()
    finally:
        _close(win, reads)


def _age_cache(reads, seconds):
    """Make every cached coverage entry `seconds` older (past any TTL)."""
    with reads._lock:
        for s, (ts, iv) in list(reads._cov_cache.items()):
            reads._cov_cache[s] = (ts - seconds, iv)


def _warm(qapp, reads, deferred, keys):
    """Fetch `keys`' coverage through the ReadService (filling its cache) and
    drain the delivery; returns what was delivered."""
    got = {}
    reads.coverage_many(keys, key="warm", on_result=got.update)
    assert _drain(qapp, deferred, lambda: set(got) == set(keys)), got
    return got


@pytest.mark.ui
def test_timeline_open_seeds_bars_from_the_warm_cache(qapp):
    """A ReadService that already holds coverage (e.g. from an earlier Timeline)
    paints the bars at open, before any delivery and without I/O — even when the
    cached entries are past their TTL. The async refresh then replaces them."""
    from ferrodac.ui.timeline import TimelineWindow
    now = time.time()
    keys = ["dev/a", "dev/b"]
    old = {"dev/a": [(now - 3000.0, now - 2000.0), (now - 1000.0, now - 10.0)],
           "dev/b": [(now - 500.0, now - 10.0)]}
    calls = _Calls()
    resolver = SpyResolver(old, calls)
    store = SpyStore(keys, calls)
    deferred = []
    reads = ReadService(resolver, deliver=deferred.append)
    win = None
    try:
        assert _warm(qapp, reads, deferred, keys) == old
        _age_cache(reads, 3600.0)                          # stale: past the 2 s TTL
        new = {"dev/a": [(now - 3000.0, now)], "dev/b": [(now - 500.0, now)]}
        resolver.cover = new                               # what a fresh read returns
        calls.clear()
        main = threading.get_ident()
        win = TimelineWindow(resolver, store, TimeContext(), reads=reads,
                             sources_fn=lambda: {k: k for k in keys})
        # before draining any delivery: the bars are the cached intervals
        assert win.ribbon._rows == keys
        for k in keys:
            assert _bars(win, k) == tuple(old[k]), win.ribbon._bar_state
            assert win.ribbon._bars[k].isVisible()
        assert calls.on(main) == [], calls.on(main)        # no GUI-thread I/O
        assert [c for c in calls.log if c[0].startswith("coverage")] == []
        # the async refresh (the cache is stale) then fills in the fresh answer
        assert _drain(qapp, deferred,
                      lambda: all(_bars(win, k) == tuple(new[k]) for k in keys)), \
            win.ribbon._bar_state
        assert calls.on(main) == [], calls.on(main)
    finally:
        if win is not None:
            win.close()
        reads.shutdown()


def test_cached_coverage_reads_the_cache_regardless_of_ttl():
    """ReadService.cached_coverage returns the last fetched coverage however old
    (no TTL), a copy, and None for a series never fetched or invalidated. No I/O."""
    now = time.time()
    cover = {"dev/a": [(now - 60.0, now)], "dev/b": [(now - 30.0, now)]}
    calls = _Calls()
    deferred = []
    reads = ReadService(SpyResolver(cover, calls), deliver=deferred.append)
    try:
        assert reads.cached_coverage("dev/a") is None      # never fetched
        _warm(None, reads, deferred, ["dev/a", "dev/b"])
        calls.clear()
        assert reads.cached_coverage("dev/a") == cover["dev/a"]
        assert reads.cached_coverage("dev/never") is None
        _age_cache(reads, 3600.0)                           # past the TTL ...
        assert reads.cached_coverage("dev/a") == cover["dev/a"]   # ... still served
        stale = []                                          # (coverage_many does
        reads.coverage_many(["dev/a"], ttl=2.0, key="t",    # see it as stale)
                            on_result=stale.append)
        assert _drain(None, deferred, lambda: bool(stale))
        assert [c[1] for c in calls.log] == ["dev/a"]
        calls.clear()
        got = reads.cached_coverage("dev/b")
        got.append((0.0, 1.0))                              # a copy: the cache is
        assert reads.cached_coverage("dev/b") == cover["dev/b"]   # untouched
        reads.invalidate("dev/a")
        assert reads.cached_coverage("dev/a") is None
        assert reads.cached_coverage("dev/b") == cover["dev/b"]
        reads.invalidate()
        assert reads.cached_coverage("dev/b") is None
        assert calls.log == []                              # no I/O in any of it
    finally:
        reads.shutdown()


@pytest.mark.ui
def test_source_join_does_not_query_coverage_sync(qapp):
    now = time.time()
    cover = {"dev/a": [(now - 300.0, now)], "dev/new": [(now - 50.0, now)]}
    main = threading.get_ident()
    win, reads, calls, store, deferred = _open(cover, ["dev/a"])
    try:
        assert _drain(qapp, deferred, lambda: bool(_bars(win, "dev/a")))
        calls.clear()
        # no periodic tick from here on: the fill below must come from the
        # coverage refresh _rebuild_sources itself requests, not the 2 s cadence
        win._live_timer.stop()
        store.keys.append("dev/new")                       # a device joined
        win._apply_store_sources(["dev/a", "dev/new"])     # the catalog delivery
        assert "dev/new" in win.ribbon._rows               # its row shows at once
        assert win._cover["dev/new"] == []                 # ... with empty bars
        assert _bars(win, "dev/new") == ()
        assert not win.ribbon._bars["dev/new"].isVisible()
        assert _bars(win, "dev/a") == tuple(cover["dev/a"])   # survivor kept
        assert calls.on(main) == [], calls.on(main)       # no GUI-thread coverage
        assert _drain(qapp, deferred, lambda: bool(_bars(win, "dev/new")),
                      timeout=1.5)
        assert _bars(win, "dev/new") == tuple(cover["dev/new"])   # filled on delivery
        assert calls.on(main) == [], calls.on(main)
    finally:
        _close(win, reads)


@pytest.mark.ui
def test_catalog_is_listed_on_the_2s_cadence(qapp):
    """The store catalog is listed every 4th 500 ms view tick (2 s), not on every
    tick, and off the GUI thread."""
    now = time.time()
    cover = {"dev/a": [(now - 300.0, now)], "dev/b": [(now - 60.0, now)]}
    main = threading.get_ident()
    win, reads, calls, _store, deferred = _open(cover, list(cover))
    try:
        win._live_timer.stop()                              # the test drives the ticks
        assert _drain(qapp, deferred,
                      lambda: win._listed and all(_bars(win, k) for k in cover))
        calls.clear()
        win._cov_ticks = 0

        def sources_calls():
            return [c for c in calls.log if c[0] == "sources"]

        for _ in range(3):
            win._live_tick()
        _drain(qapp, deferred, lambda: False, timeout=0.2)
        assert sources_calls() == []                        # not on ticks 1-3
        win._live_tick()                                    # tick 4 = 2 s
        assert _drain(qapp, deferred, lambda: bool(sources_calls()), timeout=1.5)
        _drain(qapp, deferred, lambda: False, timeout=0.2)
        got = sources_calls()
        assert len(got) == 1, got                           # exactly one listing
        assert got[0][2] != main                            # on the read pool
    finally:
        _close(win, reads)


@pytest.mark.ui
def test_calendar_uses_ribbon_coverage(qapp, monkeypatch):
    from ferrodac.ui import timeline
    now = time.time()
    lo = now - 2 * 86400.0
    cover = {"dev/a": [(lo, lo + 3600.0)], "dev/b": [(now - 600.0, now)]}
    win, reads, calls, _store, deferred = _open(cover, list(cover))
    seen = {}

    class FakeDateJump:
        def __init__(self, earliest, latest, densities, parent=None):
            seen.update(earliest=earliest, densities=densities)

        def exec(self):
            return False

    monkeypatch.setattr(timeline, "DateJumpDialog", FakeDateJump)
    try:
        assert _drain(qapp, deferred, lambda: all(_bars(win, k) for k in cover))
        calls.clear()
        win._open_calendar()
        assert [c for c in calls.log if c[0].startswith("coverage")] == []   # no scan
        assert seen["earliest"] == pytest.approx(lo)       # from the ribbon's coverage
        assert seen["densities"]                           # days tinted from it too
    finally:
        _close(win, reads)


@pytest.mark.ui
def test_live_open_reframes_on_first_coverage_delivery(qapp):
    """Opened live with a cold cache, the first frame has no coverage to go by;
    the first delivery re-frames the live window on the data's real start."""
    now = time.time()
    cover = {"dev/a": [(now - 120.0, now)]}
    tc = TimeContext()
    win, reads, _calls, _store, deferred = _open(cover, list(cover), tc)
    try:
        assert tc.width == pytest.approx(600.0)            # framed blind at open
        assert _drain(qapp, deferred, lambda: bool(_bars(win, "dev/a")))
        assert tc.width == pytest.approx(120.0, abs=5.0)   # session-capped width
        (vx0, _vx1), _ = win.ribbon.getPlotItem().getViewBox().viewRange()
        assert vx0 <= now - 120.0                          # the view reaches the start
        assert tc.following
    finally:
        _close(win, reads)


@pytest.mark.ui
def test_live_open_keeps_a_user_moved_ribbon(qapp):
    """A user who pans/zooms the ribbon before the first delivery keeps that view:
    the re-frame is skipped."""
    now = time.time()
    cover = {"dev/a": [(now - 120.0, now)]}
    tc = TimeContext()
    win, reads, _calls, _store, deferred = _open(cover, list(cover), tc)
    try:
        vb = win.ribbon.getPlotItem().getViewBox()
        vb.sigRangeChangedManually.emit([True, False])      # a mouse pan/zoom
        before = vb.viewRange()[0]
        assert _drain(qapp, deferred, lambda: bool(_bars(win, "dev/a")))
        assert tc.width == pytest.approx(600.0)             # not re-framed
        # absolute: the default relative tolerance is ~±1800 s on an epoch
        # timestamp, wide enough to pass a re-framed (~500 s shifted) view
        assert vb.viewRange()[0] == pytest.approx(before, abs=1e-3)
    finally:
        _close(win, reads)


@pytest.mark.ui
def test_headless_timeline_reads_local_tiers_inline(qapp):
    """Without a ReadService (headless) the catalog is listed and coverage read
    inline at open, from the LOCAL tiers only (never a hub tier's per-source
    RPC), and the saved/default checked sources are restored at open."""
    from ferrodac.ui.timeline import TimelineWindow
    now = time.time()
    cover = {"dev/a": [(now - 300.0, now)], "dev/b": [(now - 60.0, now)]}
    calls = _Calls()
    resolver = SpyResolver(cover, calls)
    win = TimelineWindow(resolver, SpyStore(list(cover), calls), TimeContext())
    try:
        assert win.ribbon._rows == ["dev/a", "dev/b"]       # rows at open
        for k, ivs in cover.items():
            assert _bars(win, k) == tuple(ivs)              # bars at open
        cov_calls = {c[0] for c in calls.log if c[0].startswith("coverage")}
        assert cov_calls == {"coverage"}                    # local_only, every one
        assert win._charts                                  # checked restore ran
        win._rebuild_sources()                              # the "All" path
        assert {c[0] for c in calls.log if c[0].startswith("coverage")} == {"coverage"}
    finally:
        win.close()


@pytest.mark.ui
def test_saved_checks_restored_when_the_catalog_lands(qapp):
    """The checked-source restore waits for the store listing (a saved source may
    exist only in the store), and a window closed before the listing lands keeps
    the saved selection rather than saving an empty one."""
    import json

    from qtpy.QtCore import Qt

    from ferrodac.ui._common import app_settings
    now = time.time()
    cover = {"dev/a": [(now - 300.0, now)], "dev/b": [(now - 60.0, now)]}
    app_settings().setValue("timeline/state",
                            json.dumps({"checked": ["dev/b"], "speed": 4.0}))
    win, reads, _calls, _store, deferred = _open(cover, list(cover))
    try:
        assert win._src_list.count() == 0                   # catalog not listed yet
        assert _drain(qapp, deferred, lambda: "dev/b" in win._charts)
        checked = {win._src_list.item(i).data(Qt.UserRole)
                   for i in range(win._src_list.count())
                   if win._src_list.item(i).checkState() == Qt.Checked}
        assert checked == {"dev/b"}                         # the saved one, no defaults
    finally:
        _close(win, reads)

    win, reads, _calls, _store, deferred = _open(cover, list(cover))
    _close(win, reads)                                      # before any delivery
    saved = json.loads(app_settings().value("timeline/state", ""))
    assert saved["checked"] == ["dev/b"]
