"""ChartFeed.reconcile — the named-mode display state machine (DESIGN §22 I-6/I-8).

Drives the real ChartFeed + TimeContext + store/resolver through the full
transition cycle against a fake panel, Qt-free. Every assertion here encodes a
guard that used to be distributed across app.py/panels.py (the `_windowed` set,
clear-on-Play, the `own` flag) and is now a reconcile transition. This is the
seed of the §22.2 step-6 selftest harness.
"""
import contextlib
import os
import signal
import tempfile
import types

import numpy as np
import pytest

from ferrodac.store import Mode, Resolver, TimeContext, ZarrStore
from ferrodac.ui.chartfeed import ChartFeed

BASE = 1_000_000.0


class _FakePlot:
    def width(self):
        return 800


class _FakePanel:
    """Mimics ChartPanel's ownership/draw surface (set_query_owned semantics
    included: keys leaving the set are recorded as cleared)."""

    def __init__(self):
        self._query_owned = set()
        self.plot = _FakePlot()
        self.drawn = {}
        self.drawn_y = {}
        self.cleared = []

    def curve_keys(self):
        return ["dev/a", "derived/x"]          # one stored scalar + one derived

    def set_query_owned(self, keys):
        new = {k for k in keys if k in self.curve_keys()}
        for k in self._query_owned - new:
            self.cleared.append(k)
        self._query_owned = new

    def set_window_curve(self, key, x, y, keep_newer=False, span=None, keep=()):
        self.drawn[key] = len(x)
        self.drawn_y[key] = np.asarray(y, dtype="f8")
        self.keep = getattr(self, "keep", {})
        self.keep[key] = keep_newer
        self.spans = getattr(self, "spans", {})
        self.spans[key] = (span, list(keep))     # None, () = the whole curve (I-12)


class _FakePlayback:
    def _is_trace(self, k):
        return False


class _FakeReplay:
    playback = _FakePlayback()


def _rig():
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: None, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    return tc, panel, cf


def test_parked_owns_and_draws_stored_scalars_only():
    tc, panel, cf = _rig()
    assert tc.mode is Mode.LIVE
    cf.reconcile()                             # startup tick: LIVE, nothing owned
    assert panel._query_owned == set() and panel.drawn == {}
    tc.park(BASE + 150)
    cf.reconcile(force=True)                   # scrub → PARKED
    assert tc.mode is Mode.PARKED
    assert panel._query_owned == {"dev/a"}     # derived/x stays on the feed path
    assert panel.drawn.get("dev/a", 0) > 100   # pixel-budgeted envelope drawn


def test_idle_reconcile_is_a_noop():
    tc, panel, cf = _rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    before = dict(panel.drawn)
    cf.reconcile()
    cf.reconcile()                             # transport ticks, nothing changed
    assert panel.drawn == before               # no re-query per tick


def test_play_redraws_the_window_envelope_unowned():
    """Hitting Play releases query-ownership (so advance()/the live tail append) and
    REDRAWS the window's historic envelope UN-OWNED — the whole selected window stays
    visible with the playhead sweeping across it. Regression: since §22 step 4 the
    re-stream stopped refeeding raw scalars, so the old 'clear on Play and let the
    re-stream rebuild it' left the chart blank down to the swept sliver. The release
    still happens exactly once, not per play tick."""
    tc, panel, cf = _rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    tc.play()
    cf.reconcile()
    assert tc.mode is Mode.PLAYING
    assert panel._query_owned == set()         # un-owned: feed/advance append on top
    assert panel.cleared == ["dev/a"]          # ownership released once (buffer cleared)
    assert panel.drawn.get("dev/a", 0) > 100   # …then the envelope is REDRAWN (visible)
    drawn_before = panel.drawn["dev/a"]
    cf.reconcile()                             # later ticks: no-op, no re-clear/redraw
    assert panel.cleared == ["dev/a"] and panel.drawn["dev/a"] == drawn_before


def test_pause_redraws_the_owned_parked_envelope():
    """Pausing (PLAYING→PARKED) must restore the owned window envelope on the next
    reconcile — the per-frame play-tick reconcile catches this transition. Regression:
    the chart stayed blank after pause because Play had cleared it and no redraw ran."""
    tc, panel, cf = _rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    tc.play()
    cf.reconcile()                             # PLAYING: envelope drawn un-owned
    tc.pause()
    assert tc.mode is Mode.PARKED              # frozen (no nav → no reset path)
    cf.reconcile()                             # the play-tick's per-frame reconcile
    assert panel._query_owned == {"dev/a"}     # re-owned by the parked query
    assert panel.drawn.get("dev/a", 0) > 100   # …and redrawn — not left blank


def test_repark_after_pause_reowns_and_redraws():
    tc, panel, cf = _rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    tc.play()
    cf.reconcile()
    tc.pause()
    assert tc.mode is Mode.PARKED              # frozen; no reset fires (as before)
    tc.park(BASE + 100)
    cf.reconcile(force=True)                   # navigation → reset path
    assert panel._query_owned == {"dev/a"}
    assert panel.drawn.get("dev/a", 0) > 100


def test_golive_draws_historic_envelope_unowned():
    """Go-live / grow-extend-back: the window's history is drawn from the query
    with the key NOT owned, so feed() keeps appending the live tail on top."""
    tc, panel, cf = _rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    tc.follow_now()
    cf.reconcile(force=True)                   # the reset path fires on go-live
    assert tc.mode is Mode.LIVE
    assert panel._query_owned == set()
    assert panel.drawn.get("dev/a", 0) > 0     # history under the live tail


# -- §22 step 3: the two feed streams through one forwarding point ---------------

class _FeedPanel(_FakePanel):
    def __init__(self):
        super().__init__()
        self.fed = []

    def feed(self, batch):
        self.fed.extend(batch)


def _stream_rig(reads=None, panel=None, wrap=lambda resolver: resolver):
    """The real store + TimeContext + ReplayController behind a ChartFeed. `reads`
    is the ReadService stand-in (None = headless/synchronous), `panel` the feed
    target, `wrap` decorates the resolver (a thread spy)."""
    from ferrodac.core.bus import Bus
    from ferrodac.core.reading import Reading
    from ferrodac.store import ReplayController
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(1000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    engine_bus = Bus()
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    ctl = ReplayController(engine_bus, st, tc, sources=lambda: ["dev/a"])
    panel = panel if panel is not None else _FeedPanel()
    resolver = wrap(Resolver([st]))
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: ctl)
    cf.attach(engine_bus, ctl.bus)
    return engine_bus, tc, ctl, panel, cf, Reading


def test_live_tail_reaches_panels_from_engine_exactly_once():
    """LIVE raw rides the engine bus straight to panels via ChartFeed._forward;
    the playback bus stays idle (the old mirror was a nested drain per tick)."""
    engine_bus, tc, ctl, panel, cf, Reading = _stream_rig()
    engine_bus.publish(Reading("dev", "a", BASE + 300, 42.0))
    engine_bus.drain()
    hits = [r for r in panel.fed if r.value == 42.0]
    assert len(hits) == 1                       # exactly once — no double-feed
    assert ctl.bus.drain() == []                # playback bus never saw raw live


def test_raw_restream_never_reaches_panels_but_drives_processors():
    """§22 step 4 (I-9): replay serves analysis, not pixels. The parked re-stream's
    raw scalars reach playback-bus subscribers (processors) but are filtered out of
    the panel forward — parked curves are query-drawn by reconcile instead."""
    engine_bus, tc, ctl, panel, cf, Reading = _stream_rig()
    processed = []
    ctl.bus.subscribe(lambda b: processed.extend(b))   # the processor-side sink
    tc.park(BASE + 50)                          # scrub → controller re-streams the
    #                                             window synchronously (no runner)
    assert len(processed) > 100                 # analysis re-experienced the slice
    assert panel.fed == []                      # pixels never saw raw historic data


def test_live_is_gated_out_of_parked_panels():
    """While parked/playing, live acquisition continues on the engine bus but must
    not pollute the historic view (the gate the old _on_live provided)."""
    engine_bus, tc, ctl, panel, cf, Reading = _stream_rig()
    tc.park(BASE + 50)
    panel.fed.clear()
    engine_bus.publish(Reading("dev", "a", BASE + 300, 42.0))
    engine_bus.drain()
    assert panel.fed == []                      # parked chart ignored the live tick
    tc.follow_now()
    engine_bus.publish(Reading("dev", "a", BASE + 301, 43.0))
    engine_bus.drain()
    assert [r.value for r in panel.fed if r.value == 43.0] == [43.0]   # live again


def test_derived_readings_forward_from_playback_bus_in_any_mode():
    from ferrodac.core.bus import Bus
    from ferrodac.core.reading import Reading
    engine_bus, playback = Bus(), Bus()
    panel = _FeedPanel()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: None,
                   reads=lambda: None, time_context=lambda: None,
                   replay=lambda: None)
    cf.attach(engine_bus, playback, is_derived=lambda k: k == "proc/out")
    playback.publish(Reading("proc", "out", BASE, 1.5))       # derived → forwarded
    playback.publish(Reading("dev", "a", BASE, 9.9))          # raw → filtered out
    playback.drain()
    assert [r.value for r in panel.fed] == [1.5]


def test_advance_appends_playing_slice_through_the_owner():
    """PLAYING: the newly-entered slice reaches chart curves via ChartFeed.advance
    (synthetic readings through feed), not the re-stream."""
    engine_bus, tc, ctl, panel, cf, Reading = _stream_rig()
    cf.advance(BASE + 10, BASE + 12)            # a 2 s play-step slice
    got = [r for r in panel.fed if BASE + 10 <= r.t <= BASE + 12]
    assert 15 <= len(got) <= 25                 # 10 Hz data → ~20 samples
    assert [r.t for r in got] == sorted(r.t for r in got)


def test_degraded_mode_single_bus_no_double_feed():
    """No durable store → no playback bus: attach(engine, None) must deliver
    exactly once (guard against a future double-subscription regression)."""
    from ferrodac.core.bus import Bus
    from ferrodac.core.reading import Reading
    bus = Bus()
    panel = _FeedPanel()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: None,
                   reads=lambda: None, time_context=lambda: None,
                   replay=lambda: None)
    cf.attach(bus, None)
    bus.publish(Reading("dev", "a", BASE, 7.0))
    bus.drain()
    assert len([r for r in panel.fed if r.value == 7.0]) == 1


def test_forward_isolates_a_broken_panel():
    """One raising panel must not starve the others — same isolation the Bus
    gives its inline sinks."""
    from ferrodac.core.bus import Bus
    from ferrodac.core.reading import Reading

    class _Broken:
        def feed(self, batch):
            raise RuntimeError("boom")

    bus = Bus()
    good = _FeedPanel()
    cf = ChartFeed(panels=lambda: [_Broken(), good], resolver=lambda: None,
                   reads=lambda: None, time_context=lambda: None,
                   replay=lambda: None)
    cf.attach(bus, None)
    bus.publish(Reading("dev", "a", BASE, 5.0))
    bus.drain()
    assert len(good.fed) == 1                   # the broken sibling didn't block it


# -- §22 step 5: one envelope representation end-to-end (I-10) -------------------

def test_backfill_draws_the_envelope_not_a_halved_midline():
    """Regression (artifact E): the route backfill used to collapse the min/max
    envelope to its midline, HALVING every spike — the same recorded spike showed
    full height parked but half height when backfilled. A chart backfill now draws
    the same envelope polyline every other query path uses, owned iff PARKED."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(100_000) * 0.1
    v = np.ones(100_000)
    v[50_000] = 42.0                              # one lone spike on a flat baseline
    st.append("dev/a", t, v, epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=t[-1] - BASE + 10, now_fn=lambda: t[-1] + 1)
    panel = _FeedPanel()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: None, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 5000)
    cf.backfill_route("dev/a", panel)
    assert panel.drawn_y["dev/a"].max() == 42.0   # midline would have shown 21.5
    assert "dev/a" in panel._query_owned          # parked → the query owns it
    assert panel.fed == []                        # drawn, not fed

    panel2 = _FeedPanel()
    cf2 = ChartFeed(panels=lambda: [panel2], resolver=lambda: Resolver([st]),
                    reads=lambda: None, time_context=lambda: tc,
                    replay=lambda: _FakeReplay())
    tc.follow_now()
    cf2.backfill_route("dev/a", panel2)
    assert panel2.drawn_y["dev/a"].max() == 42.0
    assert "dev/a" not in panel2._query_owned     # live → un-owned, tail appends


# -- §22 step 6: the full transition matrix + zoom supersession ------------------

class _FakeReads:
    """Mimics ReadService.query/.call signatures: async, coalesced by ticket key —
    the test fires results by hand to model in-flight/stale deliveries."""

    def __init__(self):
        self.pending = []                       # (series, t0, t1, mp, on_result)
        self.errors = []                        # the matching on_error callbacks
        self.calls = []                         # call(): (fn, on_result, on_error, key)
        self.keys = []                          # the matching supersession keys

    def query(self, series, t0, t1, mp, key=None, on_result=None, on_error=None,
              bracket=False):
        self.pending.append((series, t0, t1, mp, on_result))
        self.errors.append(on_error)
        self.keys.append(key)

    # the chart display read (ReadService.query_display, §22 I-14; a parked chart's
    # read brackets its edges, I-15): the same queue; a test delivers a plain (x, y)
    # or an (x, y, failed) triple by hand
    query_display = query

    def call(self, fn, *, key, on_result=None, on_error=None):
        self.calls.append((fn, on_result, on_error, key))

    def run(self, i):
        """Run call #i's work fn (here, on the test thread) and deliver its result
        or error — what the pool + the GUI marshal do in the app."""
        fn, on_result, on_error, _ = self.calls[i]
        try:
            res = fn()
        except Exception as exc:                # noqa: BLE001 — routed like the service
            if on_error is not None:
                on_error(exc)
            return
        if on_result is not None:
            on_result(res)


def test_zoom_requeries_owned_curves_and_discards_stale_results():
    """Fix B + the stale-zoom class (commits 558a488, 1303e36): a settled zoom on
    a parked chart re-queries the visible sub-window at pixel budget; a result
    landing AFTER go-live released ownership must be discarded, never painted."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    reads = _FakeReads()
    panel = _FeedPanel()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    cf.on_chart_zoom(panel, BASE + 10, BASE + 20)
    assert [p[0] for p in reads.pending] == ["dev/a"]   # LIVE → re-queried UN-OWNED
    assert panel._query_owned == set()                  # (2026-12-02; was a no-op)
    reads.pending.clear()

    tc.park(BASE + 150)
    cf.reconcile(force=True)                    # parked → dev/a owned; the window
    assert len(reads.pending) == 1              # draw is ASYNC now (ReadService)
    series, q0, q1, mp, deliver = reads.pending[0]
    assert series == "dev/a"
    deliver(Resolver([st]).query(series, q0, q1, mp))
    full = panel.drawn["dev/a"]
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)
    assert len(reads.pending) == 2              # one owned curve → one re-query
    series, q0, q1, mp, deliver = reads.pending[1]
    # the view and one view width each side, at the view's density (§22 I-13/I-15)
    assert series == "dev/a" and (q0, q1, mp) == (BASE + 90, BASE + 120, 4800)
    deliver(Resolver([st]).query(series, q0, q1, mp))
    assert panel.drawn["dev/a"] != full         # finer sub-window painted

    cf.on_chart_zoom(panel, BASE + 120, BASE + 130)      # stale-delivery case:
    _, _, _, _, stale = reads.pending[2]
    tc.follow_now()
    cf.reconcile(force=True)                    # go-live releases ownership...
    before = dict(panel.drawn)
    stale(Resolver([st]).query("dev/a", BASE + 120, BASE + 130, 100))
    assert panel.drawn == before                # ...so the stale result is dropped


def test_full_transition_matrix_invariants():
    """The scripted walk (§22 step 6): every mode transition of the display state
    machine, with the two structural invariants checked after each step —
    (a) ownership == stored scalars iff PARKED, (b) live engine data reaches
    panels iff LIVE. Each leg encodes a 2026-06/07 regression class."""
    from ferrodac.core.reading import Reading
    engine_bus, tc, ctl, panel, cf, _ = _stream_rig()
    ctl.on_reset = lambda: cf.reconcile(force=True)      # what app._replay_reset does
    live_t = [BASE + 300]

    def check(step, mode):
        cf.reconcile()                          # what the transport ticks do
        assert tc.mode is mode, step
        want = {"dev/a"} if mode is Mode.PARKED else set()
        assert panel._query_owned == want, f"{step}: owned={panel._query_owned}"
        n0 = len(panel.fed)
        live_t[0] += 1.0
        engine_bus.publish(Reading("dev", "a", live_t[0], 1.23))
        engine_bus.drain()
        grew = len(panel.fed) > n0
        assert grew == (mode is Mode.LIVE), f"{step}: live leak/starve (grew={grew})"

    check("startup", Mode.LIVE)
    tc.park(BASE + 50);        check("scrub", Mode.PARKED)          # d23e1ff
    tc.play();                 check("play", Mode.PLAYING)          # 2b500ca
    tc.pause();                check("pause", Mode.PARKED)
    tc.park(BASE + 20);        check("re-scrub", Mode.PARKED)       # 7d56ea7 era
    tc.play();                 check("re-play", Mode.PLAYING)
    while tc.playing:                                                # catch up to now
        tc.tick_play(1e6)
    check("caught-up-to-live", Mode.LIVE)                           # 1303e36
    tc.park(BASE + 80);        check("park-again", Mode.PARKED)
    tc.follow_now();           check("go-live", Mode.LIVE)          # 0dd6072


# -- I-11: the async delivery invariant (ui-charts-4) ------------------------------

def test_superseded_window_result_dropped_at_delivery():
    """I-11 (1): a window result applies only if it is the NEWEST request issued for
    its (panel, key), checked at delivery on the GUI thread. Two reconciles race; the
    newer result lands first, then the older one arrives late and must be dropped."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    st.append("dev/a", BASE + np.arange(3000) * 0.1, np.ones(3000), epoch="e0")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    cf.reconcile(force=True)                    # a second navigation before delivery
    assert [p[0] for p in reads.pending] == ["dev/a", "dev/a"]
    (_, o0, o1, _, older), (_, n0, n1, _, newer) = reads.pending
    newer((np.linspace(n0, n1, 7), np.ones(7)))
    assert panel.drawn["dev/a"] == 7
    older((np.linspace(o0, o1, 3), np.ones(3)))  # the stale one lands last
    assert panel.drawn["dev/a"] == 7            # …and is dropped, not painted


def _ui_rig():
    """A REAL ChartPanel (linear Y) over a 300 s / 10 Hz store of ones, a hand-fired
    FakeReads, and a TimeContext whose clock the test advances (now[0])."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1            # history BASE..BASE+300
    st.append("dev/a", t, np.ones_like(t), epoch="e0")
    st.finalize_rollups("dev/a")
    now = [BASE + 300.0]
    tc = TimeContext(width=100.0, now_fn=lambda: now[0])
    panel = ChartPanel()
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    return st, tc, now, panel, reads, cf


@pytest.mark.ui
def test_unowned_envelope_keeps_tail_that_arrived_in_flight(qapp):
    """I-11 (2), the t_livehole repro: the go-live reset submits the window envelope
    UN-OWNED; 3 s of live tail (a 5.0 'spike') lands while it is in flight. The late
    envelope used to clear the buffer — the last x went 303.0 → 299.9, the spike was
    lost, and the feed's monotonic guard then left a permanent hole. It must replace
    only samples up to its own last sample and keep the newer tail."""
    from ferrodac.core.reading import Reading
    st, tc, now, panel, reads, cf = _ui_rig()
    tc.follow_now()
    panel.clear_history()
    cf.reconcile(force=True)                    # go-live reset: async envelope submitted
    assert len(reads.pending) == 1
    for _ in range(30):                         # live tail arrives while in flight
        now[0] += 0.1
        panel.feed([Reading("dev", "a", now[0], 5.0)])
    series, q0, q1, mp, deliver = reads.pending[-1]
    deliver(Resolver([st]).query(series, q0, q1, mp))   # the envelope lands late
    b = panel._buf["dev/a"]
    assert b.x[-1] == now[0]                    # the live tail end survived
    assert int((b.y == 5.0).sum()) == 30        # …with every spike sample
    assert b.x[0] < q1                          # and the history is drawn under it
    assert np.all(np.diff(b.x) > 0)             # time order kept across the seam


@pytest.mark.ui
def test_play_slices_survive_late_backdrop(qapp):
    """I-11 (2), PLAYING: Play submits the window backdrop un-owned; advance()
    appends the play slices past t1 while it is in flight. The late backdrop must
    land UNDER those slices, not erase them."""
    st, tc, now, panel, reads, cf = _ui_rig()
    tc.park(BASE + 150)
    cf.reconcile(force=True)                    # PARKED: owned request (left in flight)
    tc.play()
    cf.reconcile()                              # PARKED→PLAYING: un-owned backdrop
    assert tc.mode is Mode.PLAYING and panel._query_owned == set()
    series, q0, q1, mp, deliver = reads.pending[-1]
    cf.advance(q1, q1 + 2.0)                    # the playhead walks on: slices > t1
    reads.run(0)                                # …and its (async) slice read lands
    b = panel._buf["dev/a"]
    played = b.x[b.x > q1].copy()
    assert len(played) >= 15                    # 10 Hz → ~20 samples appended
    deliver(Resolver([st]).query(series, q0, q1, mp))
    b = panel._buf["dev/a"]
    assert np.isin(played, b.x).all()           # every play slice survived
    assert b.x[0] < q1                          # the backdrop is drawn under them
    assert np.all(np.diff(b.x) > 0)


@pytest.mark.ui
def test_owned_envelope_still_replaces_whole_curve(qapp):
    """I-11 (3): a PARKED (owned) result replaces the WHOLE curve — whatever the
    buffer held (here a live tail newer than the parked window) is gone."""
    from ferrodac.core.reading import Reading
    st, tc, now, panel, reads, cf = _ui_rig()
    panel.feed([Reading("dev", "a", BASE + 290.0 + i * 0.1, 5.0) for i in range(30)])
    assert len(panel._buf["dev/a"]) == 30
    tc.park(BASE + 150)
    cf.reconcile(force=True)                    # owned: the feed is gated off
    assert panel._query_owned == {"dev/a"}
    series, q0, q1, mp, deliver = reads.pending[-1]
    env_x, env_y = Resolver([st]).query(series, q0, q1, mp)
    deliver((env_x, env_y))
    b = panel._buf["dev/a"]
    assert not (b.y == 5.0).any()               # the pre-existing points are replaced
    assert b.x[-1] <= q1
    assert len(b) == int(np.isfinite(np.asarray(env_x, dtype="f8")).sum())


def test_draws_pending_tracks_inflight_and_errors():
    """ui-charts-2: draws_pending() counts the window/zoom draws still in flight, so a
    recording plot export can wait for them. A submit opens one per (panel, key); the
    CURRENT result closes it (a superseded one does not, its newer request is still
    open); a failed read closes it too, so an error never leaves the export waiting."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    st.append("dev/a", BASE + np.arange(3000) * 0.1, np.ones(3000), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    assert cf.draws_pending() == 0
    tc.park(BASE + 150)
    cf.reconcile(force=True)                    # parked: one stored curve → one query
    assert cf.draws_pending() == 1
    series, q0, q1, mp, deliver = reads.pending[-1]
    deliver(Resolver([st]).query(series, q0, q1, mp))
    assert cf.draws_pending() == 0              # the current result closes it

    cf.reconcile(force=True)                    # two navigations before delivery
    cf.reconcile(force=True)
    assert cf.draws_pending() == 1              # one open draw per (panel, key)
    (_, o0, o1, _, older), (_, n0, n1, _, newer) = reads.pending[-2:]
    older((np.linspace(o0, o1, 3), np.ones(3)))
    assert cf.draws_pending() == 1              # superseded: the newer one is open
    newer((np.linspace(n0, n1, 7), np.ones(7)))
    assert cf.draws_pending() == 0

    cf.reconcile(force=True)
    assert cf.draws_pending() == 1
    reads.errors[-1](RuntimeError("store read failed"))
    assert cf.draws_pending() == 0              # an error closes it as well

    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)   # a zoom re-query counts too, and
    assert cf.draws_pending() == 2              # the failed base's one more attempt (I-14)
    for on_error in reads.errors[-2:]:
        on_error(RuntimeError("store read failed"))
    assert cf.draws_pending() == 0


def test_inflight_draws_do_not_keep_their_panel_alive():
    """A window/zoom draw's callbacks hold the panel WEAKLY. A read worker drops
    them, and a panel whose last reference went with them would be finalised on
    that worker thread; Qt objects destroyed there crash Qt later (the recording
    plot export's off-screen copies hit this). A panel gone before delivery is
    simply not drawn, and the draw still settles."""
    import gc
    import weakref
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    st.append("dev/a", BASE + np.arange(3000) * 0.1, np.ones(3000), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panels = [_FakePanel()]
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: panels, resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 150)
    cf.reconcile(force=True)                    # a window draw in flight
    cf.on_chart_zoom(panels[0], BASE + 100, BASE + 110)   # and a zoom re-query
    assert len(reads.pending) == 2
    ref = weakref.ref(panels[0])
    panels.clear()
    gc.collect()
    assert ref() is None                        # the callbacks did not keep it alive
    for series, q0, q1, mp, deliver in reads.pending:
        deliver(Resolver([st]).query(series, q0, q1, mp))   # lands on nothing
    assert cf.draws_pending() == 0
# -- UC-11: advance() is an async single-flight pump (ui-charts-11) -----------------

class _GuardedFeedPanel(_FeedPanel):
    """Records every fed reading (`fed`) and, per key, what ChartPanel.feed's
    monotonic guard keeps (`kept`: a sample at or before the curve's last x is
    dropped) — the contract the pump's inclusive, contiguous slices rely on."""

    def __init__(self):
        super().__init__()
        self.kept = {}

    def feed(self, batch):
        super().feed(batch)
        for r in batch:
            k = self.kept.setdefault(r.key, [])
            if not k or r.t > k[-1]:
                k.append(r.t)


def test_advance_async_single_flight_coalesces_in_order():
    """With a ReadService, advance() never reads on the GUI thread: ONE slice read
    is in flight, the slices the playhead walks meanwhile coalesce into the next
    read, and the tail lands in time order with no gap at either seam. Regression:
    the per-tick resolver reads ran inline (35-259 ms per tick for 4 curves)."""
    reads = _FakeReads()
    _, tc, ctl, panel, cf, _ = _stream_rig(reads, panel=_GuardedFeedPanel())
    cf.advance(BASE + 10, BASE + 12)
    cf.advance(BASE + 12, BASE + 14)
    cf.advance(BASE + 14, BASE + 16)
    assert len(reads.calls) == 1                # single flight: 12..16 waits, coalesced
    assert panel.fed == []                      # nothing was read inline
    reads.run(0)                                # 10..12 lands → the pending range goes
    assert len(reads.calls) == 2
    reads.run(1)
    assert len(reads.calls) == 2                # nothing left to pump
    raw = [r.t for r in panel.fed]
    assert raw == sorted(raw)                   # delivered in time order
    kept = np.array(panel.kept["dev/a"])
    assert np.all(np.diff(kept) > 0)            # strictly increasing
    assert kept[0] == pytest.approx(BASE + 10) and kept[-1] == pytest.approx(BASE + 16)
    assert np.diff(kept).max() < 0.1 + 1e-6     # 10 Hz: no hole at either seam
    assert len(kept) == 61                      # every sample of [10, 16], once


def test_advance_results_dropped_after_navigation():
    """A slice read in flight when navigation resets the display (reconcile(force))
    is dropped at delivery; the new play session pumps at once and a stale delivery
    does not release ITS single-flight slot."""
    reads = _FakeReads()
    _, tc, ctl, panel, cf, _ = _stream_rig(reads)
    cf.advance(BASE + 10, BASE + 12)
    cf.reconcile(force=True)                    # navigation: a new session (gen)
    cf.advance(BASE + 20, BASE + 22)            # submits at once — not stuck behind
    assert len(reads.calls) == 2                # the stale read
    reads.run(0)                                # the stale slice lands late…
    assert panel.fed == []                      # …and is dropped, never fed
    cf.advance(BASE + 22, BASE + 24)            # the new read is still in flight →
    assert len(reads.calls) == 2                # coalesced, not a second flight
    reads.run(1)
    assert len(reads.calls) == 3                # 22..24 submitted on delivery
    reads.run(2)
    ts = [r.t for r in panel.fed]
    assert ts and min(ts) >= BASE + 20 and max(ts) <= BASE + 24


def test_advance_read_error_keeps_the_pump_running():
    """A failed slice read delivers nothing but frees the slot: what accumulated
    meanwhile is submitted, and the pump keeps advancing."""
    reads = _FakeReads()
    _, tc, ctl, panel, cf, _ = _stream_rig(reads)
    cf.advance(BASE + 10, BASE + 12)
    cf.advance(BASE + 12, BASE + 14)
    _, _, on_error, _ = reads.calls[0]
    on_error(RuntimeError("store hiccup"))
    assert panel.fed == []
    assert len(reads.calls) == 2                # the accumulated range was submitted
    reads.run(1)
    ts = [r.t for r in panel.fed]
    assert ts and min(ts) >= BASE + 12 and max(ts) <= BASE + 14


def test_advance_reads_off_gui_thread():
    """The slice read runs on the ReadService pool; the panel is fed only when the
    delivery runs on the consumer (GUI) thread."""
    import threading
    import time

    from ferrodac.store.asyncread import ReadService

    class _Spy:
        def __init__(self, inner):
            self.inner, self.threads = inner, []

        def knows(self, *a, **kw):
            return self.inner.knows(*a, **kw)

        def read_raw(self, *a, **kw):
            self.threads.append(threading.current_thread())
            return self.inner.read_raw(*a, **kw)

    queued = []                                 # the deferred GUI marshal
    spies = []
    reads = ReadService(None, deliver=queued.append)
    try:
        _, tc, ctl, panel, cf, _ = _stream_rig(
            reads, wrap=lambda r: spies.append(_Spy(r)) or spies[-1])
        spy = spies[0]
        cf.advance(BASE + 10, BASE + 12)
        deadline = time.monotonic() + 10.0
        while not queued and time.monotonic() < deadline:
            time.sleep(0.005)
        assert queued, "the slice read never completed"
        assert panel.fed == []                  # not fed from the worker
        assert spy.threads
        assert all(t is not threading.main_thread() for t in spy.threads)
        assert all(t.name.startswith("fd-read") for t in spy.threads)
        queued.pop(0)()                         # the GUI thread runs the delivery
        got = [r for r in panel.fed if BASE + 10 <= r.t <= BASE + 12]
        assert 15 <= len(got) <= 25             # 10 Hz data → ~20 samples
    finally:
        reads.shutdown()




# -- ui-charts-9: the route backfill rides ReadService, never the GUI thread -------

class _SpyResolver:
    """Raises on ANY use: the route backfill's data reads must not run on the
    calling (GUI) thread — the hub tier's blocking RPC lives behind them. (The
    trace/scalar dtype probe goes through replay.playback, faked here.)"""

    def __getattr__(self, name):
        raise AssertionError(f"resolver.{name} called on the calling thread")


class _ValuePanel:
    """A feed-only value display (7-seg / bars): no set_window_curve."""

    def __init__(self):
        self.fed = []

    def feed(self, batch):
        self.fed.extend(batch)


@pytest.mark.parametrize("parked", [False, True])
def test_backfill_is_async(parked):
    """Routing a source onto a display used to run a synchronous, hub-capable
    resolver.query on the GUI thread (64-608 ms per route, a 4 s RPC timeout on a
    stalled hub). The chart backfill is now one ReadService request under the SAME
    key the parked window draw uses; ownership is still assigned synchronously
    (PARKED → owned). A value display submits its own request."""
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    if parked:
        tc.park(BASE + 150)
    panel = _FeedPanel()
    vpanel = _ValuePanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel, vpanel], resolver=lambda: _SpyResolver(),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    cf.backfill_route("dev/a", panel)
    assert reads.keys == [("chart-win", id(panel), "dev/a")]
    assert panel.drawn == {} and panel.fed == []         # nothing drawn until delivery
    assert panel._query_owned == ({"dev/a"} if parked else set())
    cf.backfill_route("dev/a", vpanel)
    assert reads.keys[-1] == ("backfill-val", id(vpanel), "dev/a")
    assert vpanel.fed == []


@pytest.mark.ui
def test_backfill_parked_derived_key_stays_on_the_feed_path(qapp):
    """PARKED ownership is decided BEFORE the async read, so the old "no stored data →
    not owned" check is replaced by the derived-key rule: a stored key routed while
    parked is query-owned at once, a DERIVED key (processor output, never stored) is
    not — else feed() would gate off the only path its readings take (the playback
    bus) and the routed curve would stay blank while parked."""
    from ferrodac.core.bus import Bus
    from ferrodac.core.reading import Reading
    st, tc, now, panel, reads, cf = _ui_rig()
    panel.add_source("proc/out", types.SimpleNamespace(unit="", name="out", label="out"))
    engine_bus, playback = Bus(), Bus()
    cf.attach(engine_bus, playback, is_derived=lambda k: k == "proc/out")
    tc.park(BASE + 150)
    assert tc.mode is Mode.PARKED
    cf.backfill_route("dev/a", panel)
    cf.backfill_route("proc/out", panel)
    assert "dev/a" in panel._query_owned                 # stored → the query owns it
    assert "proc/out" not in panel._query_owned          # derived → the feed does
    assert [k[2] for k in reads.keys] == ["dev/a", "proc/out"]
    playback.publish(Reading("proc", "out", BASE + 120.0, 1.5))
    playback.drain()                                     # the re-run processor emits
    b = panel._buf["proc/out"]
    assert len(b) == 1 and b.y[-1] == 1.5                # …and it reached the curve
    deliver = reads.pending[-1][4]
    deliver((np.array([]), np.array([])))                # nothing stored for it
    assert len(panel._buf["proc/out"]) == 1              # the fed sample survives


@pytest.mark.ui
def test_backfill_live_tail_survives_late_delivery(qapp):
    """LIVE: the backfill envelope lands after live points were fed onto the chart;
    it is un-owned (I-11 (2)), so it goes UNDER the tail instead of erasing it."""
    from ferrodac.core.reading import Reading
    st, tc, now, panel, reads, cf = _ui_rig()
    assert tc.mode is Mode.LIVE
    cf.backfill_route("dev/a", panel)                    # submitted, not yet drawn
    assert len(reads.pending) == 1 and len(panel._buf["dev/a"]) == 0
    for _ in range(30):                                  # live tail while in flight
        now[0] += 0.1
        panel.feed([Reading("dev", "a", now[0], 5.0)])
    series, q0, q1, mp, deliver = reads.pending[-1]
    deliver(Resolver([st]).query(series, q0, q1, mp))    # the backfill lands late
    b = panel._buf["dev/a"]
    assert int((b.y == 5.0).sum()) == 30                 # every live point survived
    assert b.x[-1] == now[0]
    assert b.x[0] < q1                                   # history drawn under the tail
    assert np.all(np.diff(b.x) > 0)


def test_backfill_parked_superseded_by_reconcile():
    """PARKED: a navigation (reconcile(force)) after the backfill was submitted
    issues a newer request for the same (panel, key); the backfill result arriving
    after it is dropped (I-11 (1)) rather than painting the old window."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    st.append("dev/a", BASE + np.arange(3000) * 0.1, np.ones(3000), epoch="e0")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FeedPanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 150)
    cf.backfill_route("dev/a", panel)
    assert panel._query_owned == {"dev/a"}
    cf.reconcile(force=True)                             # navigation before delivery
    assert reads.keys == [("chart-win", id(panel), "dev/a")] * 2
    (_, o0, o1, _, old), (_, n0, n1, _, new) = reads.pending
    new((np.linspace(n0, n1, 7), np.ones(7)))
    assert panel.drawn["dev/a"] == 7
    old((np.linspace(o0, o1, 3), np.ones(3)))            # the backfill lands last
    assert panel.drawn["dev/a"] == 7                     # …and is dropped


@pytest.mark.ui
def test_value_display_backfill_never_overwrites_newer_live(qapp):
    """A value display's backfill feeds only the window's last sample, and the
    panel's per-key time guard keeps a newer live value: the late backfill (t older,
    value 3) must not replace the live 7."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import NumericPanel
    st, tc, now, _chart, reads, _cf = _ui_rig()
    panel = NumericPanel()
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    cf.backfill_route("dev/a", panel)
    assert reads.keys[-1] == ("backfill-val", id(panel), "dev/a")
    now[0] += 1.0
    panel.feed([Reading("dev", "a", now[0], 7.0)])       # live lands first
    _, q0, q1, mp, deliver = reads.pending[-1]
    deliver((np.array([q1 - 2.0, q1 - 1.0]), np.array([1.0, 3.0])))
    assert panel._readouts["dev/a"].lcd.value() == 7.0


@pytest.mark.ui
def test_value_display_backfill_shows_last_bucket_mid(qapp):
    """Positive path: with no live value yet, a value display's backfill shows the
    window's LAST bucket — the mid of its (min, max) pair, at that pair's t — skipping
    the trailing NaN gap marker; not the NaN, the first sample, the last raw sample
    or a whole-window value."""
    from ferrodac.ui.panels import BarsPanel, NumericPanel
    st, tc, now, _chart, reads, _cf = _ui_rig()
    num, bars = NumericPanel(), BarsPanel()
    for p in (num, bars):
        p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    cf = ChartFeed(panels=lambda: [num, bars], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    for p in (num, bars):
        cf.backfill_route("dev/a", p)
        assert reads.keys[-1] == ("backfill-val", id(p), "dev/a")
        _, q0, q1, mp, deliver = reads.pending[-1]
        deliver((np.array([q0 + 1.0, q1 - 1.0, q1 - 1.0, np.nan]),
                 np.array([1.0, 4.0, 6.0, np.nan])))
        assert p._last_t.get("dev/a") == q1 - 1.0
    assert num._readouts["dev/a"].lcd.value() == 5.0
    assert bars._vals["dev/a"] == 5.0


@pytest.mark.ui
def test_value_display_time_guard_resets(qapp):
    """The NumericPanel/BarsPanel time guard drops an older sample (a same-t re-emit,
    e.g. a processor re-run, still updates), and is reset by clear_history (the head
    jumped to a new slice) and by re-adding the source."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import BarsPanel, NumericPanel
    src = types.SimpleNamespace(unit="", name="a", label="a")
    num, bars = NumericPanel(), BarsPanel()

    def shown():
        return num._readouts["dev/a"].lcd.value(), bars._vals["dev/a"]

    for p in (num, bars):
        p.add_source("dev/a", src)
        p.feed([Reading("dev", "a", BASE + 10, 7.0)])
        p.feed([Reading("dev", "a", BASE + 5, 3.0)])     # older: dropped
    assert shown() == (7.0, 7.0)
    for p in (num, bars):
        p.feed([Reading("dev", "a", BASE + 10, 8.0)])    # same t: updates
    assert shown() == (8.0, 8.0)
    for p in (num, bars):
        p.clear_history()                                # head jumped: new slice
        p.feed([Reading("dev", "a", BASE + 5, 3.0)])
    assert shown() == (3.0, 3.0)
    for p in (num, bars):
        p.remove_source("dev/a")
        p.add_source("dev/a", src)
        p.feed([Reading("dev", "a", BASE + 1, 2.0)])
    assert shown() == (2.0, 2.0)


# -- hub-only curves in the parked draw (coarse zoom on a hub viewer, 2026-12-02) ------

class _RemoteTier:
    """A hub-like tier: coverage() but no has(), a windowed query(). Holds one series."""

    def __init__(self, series, t, v):
        self.series, self.t, self.v = series, np.asarray(t, "f8"), np.asarray(v, "f8")
        self.queries = []

    def coverage(self, series):
        return [(float(self.t[0]), float(self.t[-1]))] if series == self.series else []

    def query(self, series, t0, t1, max_points=2000):
        self.queries.append((series, t0, t1, max_points))
        if series != self.series:
            return np.array([]), np.array([])
        m = (self.t >= t0) & (self.t <= t1)
        return self.t[m], self.v[m]

    def read_raw(self, series, t0, t1):
        return self.query(series, t0, t1)[:2]


def test_parked_draw_owns_and_draws_hub_only_curves_and_zoom_requeries_them():
    """A curve held only by the hub tier was left out of the parked draw (a
    local-only presence filter from the synchronous days), so a park never redrew
    it and a zoom never re-resolved it: the chart kept magnifying the route-time
    envelope. The draw is async and hub-capable, so the hub-only curve is owned,
    queried over the parked window at pixel budget, and re-queried on zoom."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    remote = _RemoteTier("hub/b", t, np.cos(t))
    resolver = Resolver([st])
    resolver.set_remote(remote)
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    panel.curve_keys = lambda: ["dev/a", "hub/b", "derived/x"]
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    cf._is_derived = lambda k: k.startswith("derived/")      # what attach() wires in the app
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    assert tc.mode is Mode.PARKED
    assert panel._query_owned == {"dev/a", "hub/b"}          # derived/x stays on the feed
    pend = {p[0]: p for p in reads.pending}
    assert set(pend) == {"dev/a", "hub/b"}
    series, t0, t1, mp, on_result = pend["hub/b"]
    assert (t0, t1) == tuple(tc.window) and mp == 1600       # 2 × the 800 px plot
    on_result(resolver.query(series, t0, t1, mp))            # the pool's answer lands
    assert panel.drawn["hub/b"] > 100                         # drawn, from the hub tier
    assert remote.queries and remote.queries[-1][0] == "hub/b"
    # a manual zoom re-queries the hub-only curve at the visible sub-window
    reads.pending.clear()
    cf.on_chart_zoom(panel, BASE + 120, BASE + 130)
    zoomed = [p for p in reads.pending if p[0] == "hub/b"]
    # the view [120, 130] and one view width each side, at its density (§22 I-15)
    assert zoomed and zoomed[0][1:4] == (BASE + 110, BASE + 140, 4800)
    # and nothing is known about a key no tier holds: it is owned, asked, and draws empty
    panel.curve_keys = lambda: ["nobody/here"]
    reads.pending.clear()
    cf.reconcile(force=True)
    (series, t0, t1, mp, on_result), = [p for p in reads.pending if p[0] == "nobody/here"]
    on_result(resolver.query(series, t0, t1, mp))
    assert panel.drawn["nobody/here"] == 0


def test_live_zoom_into_the_past_requeries_under_the_live_tail():
    """LIVE used to ignore a manual zoom: a zoom into an old stretch of a long grow window
    kept magnifying the route-time envelope (minutes per point). Now the visible range is
    re-queried for every stored curve (local or hub-only), clipped to the live edge, and
    drawn un-owned under the live tail; a parked chart's owned path is unchanged."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    remote = _RemoteTier("hub/b", t, np.cos(t))
    resolver = Resolver([st])
    resolver.set_remote(remote)
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    panel.curve_keys = lambda: ["dev/a", "hub/b", "derived/x"]
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    cf._is_derived = lambda k: k.startswith("derived/")
    assert tc.mode is Mode.LIVE and tc.following
    cf.on_chart_zoom(panel, BASE + 120, BASE + 130)          # zoomed into the past
    pend = {p[0]: p for p in reads.pending}
    assert set(pend) == {"dev/a", "hub/b"}                    # derived/x: feed path
    assert pend["hub/b"][1:4] == (BASE + 120, BASE + 130, 1600)
    assert panel._query_owned == set()                        # LIVE: nothing owned
    for key in ("dev/a", "hub/b"):
        series, t0, t1, mp, on_result = pend[key]
        on_result(resolver.query(series, t0, t1, mp))
        assert panel.drawn[key] > 50 and panel.keep[key] is True   # under the tail
    # a range past the live edge is clipped to it
    reads.pending.clear()
    cf.on_chart_zoom(panel, BASE + 250, BASE + 400)
    assert {p[1:3] for p in reads.pending} == {(BASE + 250, BASE + 300)}
    for series, t0, t1, mp, on_result in reads.pending:      # they land
        on_result(resolver.query(series, t0, t1, mp))
    # a result that lands after the chart was parked (owner redraws) is dropped
    reads.pending.clear()
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)
    series, t0, t1, mp, on_result = [p for p in reads.pending if p[0] == "dev/a"][0]
    panel.set_query_owned({"dev/a"})                          # parked meanwhile
    panel.drawn.clear()
    on_result(resolver.query(series, t0, t1, mp))
    assert "dev/a" not in panel.drawn


# -- §22 I-12/I-13/I-14: the v1.4.0 hub-load flicker (2026-12-15) ---------------------
# After a Timeline load from the hub, dragging / zooming made whole chart lines vanish
# and come back. The repros live in test_chart_hub_flicker.py, test_chart_flicker_
# writepaths.py and test_chart_window_edges.py; these pin each invariant in isolation.

class _Later:
    """The `later` single-shot ChartFeed retries through (the app: QTimer.singleShot);
    the test fires the scheduled callbacks by hand."""

    def __init__(self):
        self.due = []                              # (ms, fn)

    def __call__(self, ms, fn):
        self.due.append((ms, fn))

    def fire(self):
        due, self.due = self.due, []
        for _ms, fn in due:
            fn()
        return [ms for ms, _fn in due]


def _flicker_rig(later=None, keys=("dev/a",)):
    """A REAL ChartPanel over a 300 s / 100 Hz store (y = 1), parked on [50, 150]
    with the window draw landed (an envelope coarser than the data, so a zoom
    re-query returns finer detail); hand-fired reads; optional retry scheduler."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    t = BASE + np.arange(30_000) * 0.01
    for k in keys:
        st.add_source(k, name=k)
        st.append(k, t, np.ones_like(t), epoch="e0")
        st.finalize_rollups(k)
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = ChartPanel()
    for k in keys:
        panel.add_source(k, types.SimpleNamespace(unit="", name=k, label=k))
    panel.apply_config({"logy": False})
    reads = _FakeReads()
    resolver = Resolver([st])
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay(), later=later)
    tc.park_window(BASE + 50, BASE + 150)
    cf.reconcile(force=True)
    for series, q0, q1, mp, deliver in list(reads.pending):
        deliver(resolver.query_display(series, q0, q1, mp))
    reads.pending.clear(), reads.errors.clear(), reads.keys.clear()
    return st, tc, panel, reads, resolver, cf


def _in(panel, key, a, b):
    x = np.asarray(panel._buf[key].x)
    return int(((x >= BASE + a) & (x <= BASE + b)).sum())


@pytest.mark.ui
def test_splice_replaces_only_its_span_keeps_x_sorted_and_kept_sigma(qapp):
    """I-12 at the panel: set_window_curve(span=) replaces the buffered samples inside
    its span only; the rest stays drawn, x stays sorted (the feed's monotonic guard
    and the σ band rely on it), kept samples keep their inline σ."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    p.apply_config({"logy": False})
    p.feed([Reading("dev", "a", BASE + i, 1.0, sigma=0.5) for i in range(101)])
    p.set_window_curve("dev/a", BASE + np.arange(40, 60.01, 0.1), np.full(201, 2.0),
                       span=(BASE + 40, BASE + 60))
    b = p._buf["dev/a"]
    assert np.all(np.diff(b.x) > 0)
    inside = (b.x >= BASE + 40) & (b.x <= BASE + 60)
    assert inside.sum() == 201 and np.all(b.y[inside] == 2.0)
    assert (b.x < BASE + 40).sum() == 40 and (b.x > BASE + 60).sum() == 40
    assert np.all(b.sigma[~inside] == 0.5)               # kept samples keep their σ
    assert np.all(np.isnan(b.sigma[inside]))             # a query envelope has none
    # a keep span holds what was drawn there; the result's samples there are dropped
    p.set_window_curve("dev/a", BASE + np.arange(0, 100.01, 1.0), np.full(101, 3.0),
                       span=(BASE, BASE + 100), keep=[(BASE + 45, BASE + 55)])
    b = p._buf["dev/a"]
    held = (b.x >= BASE + 45) & (b.x <= BASE + 55)
    assert np.all(b.y[held] == 2.0) and np.all(b.y[~held] == 3.0)
    assert np.all(np.diff(b.x) > 0)
    # an empty result over a span empties only that span
    p.set_window_curve("dev/a", [], [], span=(BASE + 10, BASE + 20))
    assert _in(p, "dev/a", 10, 20) == 0 and _in(p, "dev/a", 0, 9.9) == 10


@pytest.mark.ui
def test_splice_under_the_live_tail_keeps_the_newer_samples(qapp):
    """I-12 + I-13 (2): an un-owned (LIVE) splice stops at its own last sample, so the
    live tail that is newer than the result stays; before its span stays too."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    p.apply_config({"logy": False})
    p.feed([Reading("dev", "a", BASE + i, 1.0) for i in range(101)])
    p.set_window_curve("dev/a", BASE + np.arange(50, 90.01, 0.5), np.full(81, 2.0),
                       keep_newer=True, span=(BASE + 50, BASE + 100))
    b = p._buf["dev/a"]
    assert np.all(np.diff(b.x) > 0)
    assert _in(p, "dev/a", 91, 100) == 10 and np.all(b.y[b.x > BASE + 90] == 1.0)
    assert _in(p, "dev/a", 0, 49.9) == 50
    p.set_window_curve("dev/a", [], [], keep_newer=True, span=(BASE, BASE + 100))
    assert len(p._buf["dev/a"]) == len(b)                # nothing to place: unchanged


def _cap_panel():
    """A real ChartPanel with one curve, its buffer at the CurveBuffer's real cap."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    p.apply_config({"logy": False})
    return p


@contextlib.contextmanager
def _returns_within(seconds):
    """Fail instead of hanging the run when the block does not return (POSIX)."""
    if not hasattr(signal, "setitimer"):
        yield
        return

    def _boom(*_a):
        raise TimeoutError("did not return")
    old = signal.signal(signal.SIGALRM, _boom)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


@pytest.mark.ui
def test_a_coarse_splice_over_a_buffer_near_its_cap_keeps_the_curve_s_left_edge(qapp):
    """A parked chart's details accumulate in its buffer (I-12): about twenty deep-zoom
    reads fill it near its 120k cap. A zoom-out then splices its coarse detail over the
    whole window, keeping the finer pieces: kept + new passed the cap in ONE append,
    which kept only that batch's newest samples, so the line's first hours vanished.
    Appended in pieces, the overflow coarsens the curve and keeps its whole span."""
    p = _cap_panel()
    p.set_query_owned(["dev/a"])
    xb = BASE + np.linspace(0, 8 * 3600, 6000)
    p.set_window_curve("dev/a", xb, np.sin(xb))
    pieces = []
    for i in range(19):                                    # side-by-side fine details
        a = BASE + 3600 + i * 1000.0
        x = np.linspace(a, a + 1000.0, 6200)
        p.set_window_curve("dev/a", x, np.cos(x), span=(a, a + 1000.0), keep=[])
        pieces.append((a, a + 1000.0))
    buf = p._buf["dev/a"]
    assert len(buf) > 0.99 * buf.cap                       # the precondition: near the cap
    x = BASE + np.linspace(-8 * 3600, 16 * 3600, 6000)     # the zoom-out's coarse detail
    p.set_window_curve("dev/a", x, np.sin(x), span=(x[0], x[-1]), keep=pieces)
    assert len(buf) <= buf.cap
    assert buf.x[0] == x[0] and buf.x[-1] == x[-1]         # the whole span is drawn
    assert np.all(np.diff(buf.x) >= 0)
    assert _in(p, "dev/a", 3600, 3600 + 19_000) > 6000     # the fine pieces, coarsened


@pytest.mark.ui
@pytest.mark.parametrize("keep_newer", [False, True], ids=["owned", "live"])
def test_a_splice_before_a_full_buffer_returns(qapp, keep_newer):
    """A buffer at exactly its cap (a LIVE grow chart, or details on a parked one) and
    a detail that lands wholly before its first sample: the whole buffer is the
    splice's tail, appended after the detail in one batch of exactly the cap, which
    made CurveBuffer.append loop forever (the GUI froze)."""
    p = _cap_panel()
    if not keep_newer:
        p.set_query_owned(["dev/a"])
    buf = p._buf["dev/a"]
    x = BASE + np.arange(buf.cap, dtype="f8")
    buf.append(x, np.sin(x))
    xd = BASE - 5000 + np.arange(100, dtype="f8") * 10
    with _returns_within(10.0):
        p.set_window_curve("dev/a", xd, np.cos(xd), keep_newer=keep_newer,
                           span=(xd[0], xd[-1]))
    assert len(buf) <= buf.cap
    assert buf.x[0] == xd[0] and buf.x[-1] == x[-1]
    assert np.all(np.diff(buf.x) >= 0)


@pytest.mark.ui
def test_a_whole_live_draw_under_a_full_tail_returns(qapp):
    """The LIVE whole-curve draw (keep_newer, no span) re-appends the kept newer tail
    after the envelope: a tail of the whole capped buffer hung the same way."""
    p = _cap_panel()
    buf = p._buf["dev/a"]
    x = BASE + np.arange(buf.cap, dtype="f8")
    buf.append(x, np.sin(x))
    xe = BASE - 5000 + np.arange(100, dtype="f8") * 10
    with _returns_within(10.0):
        p.set_window_curve("dev/a", xe, np.cos(xe), keep_newer=True)
    assert len(buf) <= buf.cap
    assert buf.x[0] == xe[0] and buf.x[-1] == x[-1]


def test_navigation_drops_a_detail_in_flight():
    """I-13 (1): a navigation (forced or mode-changing reconcile) starts a new
    generation; a zoom result still in flight is dropped when it lands."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    st.append("dev/a", BASE + np.arange(3000) * 0.1, np.ones(3000), epoch="e0")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    _, q0, q1, mp, deliver = reads.pending[-1]
    deliver(Resolver([st]).query(_, q0, q1, mp))
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)
    zoom = reads.pending[-1][4]
    assert cf.draws_pending() == 1
    tc.park(BASE + 120)
    cf.reconcile(force=True)                             # navigation
    assert cf.draws_pending() == 1                       # the new base only
    before = dict(panel.drawn)
    zoom((np.linspace(BASE + 100, BASE + 110, 9), np.ones(9)))
    assert panel.drawn == before                         # dropped at delivery


@pytest.mark.ui
def test_zoom_detail_is_spliced_and_a_late_base_never_overwrites_it(qapp):
    """I-12/I-13: the zoom result lands over its own span (the window envelope stays
    around it), the detail and base slots never supersede each other, and a base
    result landing after the detail keeps the detail's span."""
    st, tc, panel, reads, resolver, cf = _flicker_rig()
    coarse = _in(panel, "dev/a", 90, 100)
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    assert reads.keys[-1] == ("chart-zoom", id(panel), "dev/a")
    zoom = reads.pending[-1]
    cf.refresh()                                         # a fill: the curve is drawn
    assert len(reads.pending) == 1                       # → nothing re-requested
    cf._base_ok.clear()                                  # (as if its base had failed)
    cf.refresh()
    assert reads.keys[-1] == ("chart-win", id(panel), "dev/a")
    base = reads.pending[-1]
    assert cf.draws_pending() == 2                       # one per slot, both open
    series, q0, q1, mp, deliver = zoom
    deliver(resolver.query_display(series, q0, q1, mp))
    fine = _in(panel, "dev/a", 90, 100)
    assert fine > coarse                                 # the detail landed...
    assert _in(panel, "dev/a", 50, 89.9) > 0             # ...over its span only
    series, q0, q1, mp, deliver = base
    deliver(resolver.query_display(series, q0, q1, 50))  # a coarse base lands last
    assert _in(panel, "dev/a", 90, 100) == fine          # the detail stays
    assert cf.draws_pending() == 0


@pytest.mark.ui
def test_refresh_redraws_only_curves_whose_window_draw_is_incomplete(qapp):
    """I-13: a prefetch fill is not navigation. refresh() leaves a drawn curve alone
    and re-requests (spliced over the window) only a curve whose base drew nothing or
    failed; one already in flight is not asked twice; PLAYING does nothing."""
    st, tc, panel, reads, resolver, cf = _flicker_rig(keys=("dev/a", "dev/b", "dev/c"))
    cf.refresh()
    assert reads.pending == []                           # every curve is drawn
    # dev/b's base comes back empty (nothing there, e.g. not yet on any tier), dev/c's
    # fails: a fill now asks for both, once
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    pend = {p[0]: (p, e) for p, e in zip(reads.pending, reads.errors, strict=True)}
    (s, q0, q1, mp, deliver), _ = pend["dev/a"]
    deliver(resolver.query_display(s, q0, q1, mp))
    pend["dev/b"][0][4]((np.array([]), np.array([]), []))
    pend["dev/c"][1](RuntimeError("hub timeout"))
    reads.pending.clear(), reads.errors.clear(), reads.keys.clear()
    cf.refresh()
    assert sorted(p[0] for p in reads.pending) == ["dev/b", "dev/c"]
    assert all(k[0] == "chart-win" for k in reads.keys)
    cf.refresh()                                         # in flight: not asked twice
    assert len(reads.pending) == 2
    tc.play()
    cf.reconcile()                                       # the mode flip: its backdrop
    reads.pending.clear()
    cf.refresh()
    assert reads.pending == []                           # PLAYING: refresh does nothing


@pytest.mark.ui
def test_a_fill_re_reads_an_empty_curve_only_when_it_brought_that_source_data(qapp):
    """Review of the fix: a fill re-read EVERY curve drawn empty (a charted source the
    hub does not hold), once per prefetch pass for the whole backfill, its hatched
    in-flight band blinking over the chart each time. With where the fills brought
    data (PlaybackPrefetcher.take_filled), a curve drawn empty is read again only when
    a fill brought ITS source data in its base span; and a re-read over a span the
    slot already served in this generation draws no loading band."""
    st, tc, panel, reads, resolver, cf = _flicker_rig(keys=("dev/a", "dev/b"))
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    pend = {p[0]: p for p in reads.pending}
    s, q0, q1, mp, deliver = pend["dev/a"]
    deliver(resolver.query_display(s, q0, q1, mp))
    pend["dev/b"][4]((np.array([]), np.array([]), []))      # dev/b: nothing there
    reads.pending.clear(), reads.errors.clear(), reads.keys.clear()
    cf.refresh({})                                           # a fill with no data
    cf.refresh({"dev/a": [(BASE + 90, BASE + 100)]})         # another source's data
    cf.refresh({"dev/b": [(BASE + 400, BASE + 500)]})        # outside its base span
    assert reads.pending == []
    cf.refresh({"dev/b": [(BASE + 90, BASE + 100)]})         # its data in its base span
    assert [p[0] for p in reads.pending] == ["dev/b"]
    assert panel.pending_band() == []                        # served before: no band
    cf.refresh()                                             # not known: as before
    assert len(reads.pending) == 1                           # (in flight: not twice)


@pytest.mark.ui
def test_data_the_hub_receives_after_the_base_read_is_drawn_on_the_next_fill(qapp):
    """Review of the fix: refresh() left every drawn curve alone, so data the hub
    received after the curve's base read (a window ending near now, an hour an
    acquisition PC is still uploading) never reached a parked chart until a
    navigation; the old fill redraw showed it. A fill that brought data the curve
    draws nothing near re-reads its base (spliced: nothing drawn is lost); a fill the
    curve already draws is no reason to read it again."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="dev/a")
    t = BASE + np.arange(0, 100, 0.01)                       # the hub holds [0, 100)
    st.append("dev/a", t, np.ones_like(t), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    from ferrodac.ui.panels import ChartPanel
    panel = ChartPanel()
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    reads = _FakeReads()
    resolver = Resolver([st])
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park_window(BASE + 50, BASE + 150)
    panel.clear_history()
    cf.reconcile(force=True)
    _deliver_all(reads, resolver)
    assert _in(panel, "dev/a", 60, 99) > 0 and _in(panel, "dev/a", 101, 150) == 0
    n = len(reads.pending)
    cf.refresh({"dev/a": [(BASE + 60, BASE + 90)]})          # drawn already
    assert len(reads.pending) == n
    t2 = BASE + np.arange(100, 140, 0.01)                    # the late upload lands
    st.append("dev/a", t2, np.ones_like(t2), epoch="e1")
    st.finalize_rollups("dev/a")
    cf.refresh({"dev/a": [(BASE + 100, BASE + 140)]})
    assert [k[0] for k in reads.keys[n:]] == ["chart-win"]
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 101, 139) > 0                 # the late data is drawn
    assert _in(panel, "dev/a", 60, 99) > 0                   # and what was there stays
    # a fill landing while that read is in flight: read once more after it lands
    n = len(reads.pending)
    t3 = BASE + np.arange(140, 150, 0.01)
    st.append("dev/a", t3, np.ones_like(t3), epoch="e2")
    st.finalize_rollups("dev/a")
    cf._late_due.clear()
    tag = (id(panel), "dev/a", "base")
    cf._query_window_curve(panel, "dev/a", *cf._base_spec(panel, tc), True, whole=False)
    assert tag in cf._win_req                                # a base read in flight
    cf.refresh({"dev/a": [(BASE + 140, BASE + 150)]})
    assert len(reads.pending) == n + 1                       # not twice at once...
    _deliver_all(reads, resolver, since=n)
    assert len(reads.pending) == n + 2                       # ...but once more after it
    _deliver_all(reads, resolver, since=n + 1)
    assert _in(panel, "dev/a", 141, 149) > 0
    assert len(reads.pending) == n + 2


def _late_rig(spans, rate=100.0, window=(50, 150)):
    """A REAL ChartPanel over a store (the hub's copy) holding dev/a (y = 1) at `rate`
    Hz over `spans` [(a, b), ...] (seconds after BASE), parked on `window` with the
    window draw landed; hand-fired reads. upload(a, b) appends the late data."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="dev/a")
    epochs = iter(range(100))

    def upload(a, b):
        t = BASE + np.arange(a, b, 1.0 / rate)
        st.append("dev/a", t, np.ones_like(t), epoch=f"e{next(epochs)}")
        st.finalize_rollups("dev/a")
        return {"dev/a": [(float(t[0]), float(t[-1]))]}     # what the fill reports
    for a, b in spans:
        upload(a, b)
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = ChartPanel()
    panel.resize(900, 300)
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    reads = _FakeReads()
    resolver = Resolver([st])
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park_window(BASE + window[0], BASE + window[1])
    panel.clear_history()
    cf.reconcile(force=True)
    _deliver_all(reads, resolver)
    return panel, reads, resolver, cf, upload


def _zoom(cf, panel, reads, resolver, lo, hi):
    """A settled gesture onto [lo, hi], its reads served; returns their slot names."""
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + lo, BASE + hi)
    _deliver_all(reads, resolver, since=n)
    return [k[0] for k in reads.keys[n:]]


def _widest_step(panel, key, a, b):
    x = np.asarray(panel._buf[key].x)
    x = x[(x >= BASE + a) & (x <= BASE + b)]
    return float(np.max(np.diff(x))) if x.size > 1 else float("inf")


@pytest.mark.ui
def test_late_data_inside_a_zoomed_view_is_drawn_on_the_fill(qapp):
    """Gate blocker (late round): the hub holds data up to 100 s, the user zooms onto
    [100, 110] (the detail reads [90, 120]: drawn up to 100 s) and the rest uploads
    late. The fill re-read the base, but a base keeps every detail piece (I-12) and
    the piece held samples, so the late data inside it was dropped; a nudge inside
    the last detail asked nothing (_detail_covers). The view stayed empty past 100 s
    until a large gesture, and once the coverage had the data the line was drawn
    straight across it. The fill now reads the detail again and the view shows it."""
    panel, reads, resolver, cf, upload = _late_rig([(0, 100)])
    _zoom(cf, panel, reads, resolver, 100, 110)
    assert _in(panel, "dev/a", 100.5, 110) == 0
    filled = upload(100, 140)
    n = len(reads.pending)
    cf.refresh(filled)
    assert "chart-zoom" in [k[0] for k in reads.keys[n:]]
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 100.5, 110) > 900            # the view's detail
    assert _widest_step(panel, "dev/a", 99, 111) < 0.1     # no stretch bridged
    for lo in (101, 103, 97):                               # nudges inside the detail
        _zoom(cf, panel, reads, resolver, lo, lo + 10)
        assert _in(panel, "dev/a", max(lo, 100.5), lo + 10) > 0
    n = len(reads.pending)
    cf.refresh(filled)                                      # drawn now: nothing to read
    assert len(reads.pending) == n


@pytest.mark.ui
def test_late_data_inside_a_finer_detail_piece_is_drawn_on_the_fill(qapp):
    """Gate blocker, the same with a zoom-out between: the user zoomed deep into the
    upload edge (a fine detail piece [98.5, 101.5]), then out; the coarser detail
    keeps the finer piece (I-12), so a re-read of the current view alone left the
    late data out of it — a 1.5 s hole bridged in the view."""
    panel, reads, resolver, cf, upload = _late_rig([(0, 100)])
    _zoom(cf, panel, reads, resolver, 99.5, 100.5)
    _zoom(cf, panel, reads, resolver, 90, 120)
    filled = upload(100, 140)
    n = len(reads.pending)
    cf.refresh(filled)
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 100.1, 101.4) > 50
    assert _widest_step(panel, "dev/a", 90, 120) < 0.1


@pytest.mark.ui
@pytest.mark.parametrize("zoomed", [False, True])
def test_a_backlog_inside_a_gap_the_chart_drew_is_drawn_on_the_fill(qapp, zoomed):
    """Gate should (late round): an acquisition PC re-uploads the minute it was
    offline. The fill's stretch [40, 60] has drawn samples next to both its ends,
    and refresh() looked only at the ends: "drawn", never read again (zoomed, a
    nudge inside the detail asked nothing either). A stretch the curve draws nothing
    in is late data wherever it lies in the fill. Drawn, the same fill reads nothing."""
    panel, reads, resolver, cf, upload = _late_rig([(0, 40), (60, 300)], rate=10.0,
                                                   window=(0, 100))
    if zoomed:
        _zoom(cf, panel, reads, resolver, 30, 70)
    assert _in(panel, "dev/a", 40.5, 59.5) == 0
    filled = upload(40, 60)
    n = len(reads.pending)
    cf.refresh(filled)
    asked = [k[0] for k in reads.keys[n:]]
    assert "chart-win" in asked and ("chart-zoom" in asked) == zoomed
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 40.5, 59.5) > 150
    n = len(reads.pending)
    cf.refresh(filled)
    assert len(reads.pending) == n


def test_refresh_draws_a_hub_key_the_navigation_could_not_see():
    """A chart parked before the hub tier was attached left a hub-only curve un-owned
    and undrawn; the old fill redraw (reconcile(force=True)) happened to draw it.
    refresh() still does: a stored key with no base draw is owned and requested."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    resolver = Resolver([st])
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = _FakePanel()
    panel.curve_keys = lambda: ["dev/a", "hub/b"]
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park(BASE + 150)
    cf.reconcile(force=True)
    assert panel._query_owned == {"dev/a"}               # no hub yet: hub/b unseen
    s, q0, q1, mp, deliver = reads.pending[-1]
    deliver(resolver.query(s, q0, q1, mp))
    resolver.set_remote(_RemoteTier("hub/b", t, np.cos(t)))   # the hub connects
    reads.pending.clear()
    cf.refresh()                                         # the first prefetch fill
    assert panel._query_owned == {"dev/a", "hub/b"}
    assert [p[0] for p in reads.pending] == ["hub/b"]
    s, q0, q1, mp, deliver = reads.pending[-1]
    deliver(resolver.query_display(s, q0, q1, mp))
    assert panel.drawn["hub/b"] > 100
    assert panel.spans["hub/b"][0] == (q0, q1)           # spliced over the window


@pytest.mark.ui
def test_a_failed_read_keeps_the_drawing_retries_then_marks_failed_to_load(qapp):
    """I-14: a failed zoom read keeps what the curve showed, retries with backoff from
    the wanted view, shows "loading" from the second failure and "failed to load" once
    the retries ran out — the drawing still kept. A success clears the label."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    drawn = _in(panel, "dev/a", 90, 100)
    assert drawn > 0
    cf.on_chart_zoom(panel, BASE + 80, BASE + 90)
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)       # the wanted view: it waits for
    assert len(reads.pending) == 1                       #   the read in flight (I-13)
    reads.errors[-1](RuntimeError("hub timeout"))        # that one fails: the newer view
    assert reads.pending[-1][1:3] == (BASE + 80, BASE + 110)   # is the slot's read now,
    assert later.due == [] and panel.load_state("dev/a") is None   # no retry of the old
    delays = []
    for _ in range(4):
        reads.errors[-1](RuntimeError("hub timeout"))
        assert _in(panel, "dev/a", 90, 100) == drawn     # the drawing is kept
        assert cf.draws_pending() == (1 if len(delays) < 3 else 0)
        delays += later.fire()
        assert reads.pending[-1][1:3] == (BASE + 80, BASE + 110)   # from the view
        #                                         (and one view width each side, I-15)
    assert delays == [250, 1000, 4000]
    assert panel.load_state("dev/a") == "failed"
    assert "Failed to load" in panel.load_text() and "dev/a" in panel.load_text()
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)       # a new gesture re-arms it
    s, q0, q1, mp, deliver = reads.pending[-1]
    deliver(resolver.query_display(s, q0, q1, mp))
    assert panel.load_state("dev/a") is None and panel.load_text() == ""
    assert _in(panel, "dev/a", 90, 100) > drawn


@pytest.mark.ui
def test_the_load_label_fits_the_plot_and_lists_the_curves_in_legend_order(qapp):
    """Review nits: on a dashboard tile with real curve names the label ran past the
    plot's right edge, cut mid-word; its names came in the order the curves failed
    (and could change between renders); "failed to load" gave no hint how to retry.
    The label is elided to the plot area, names in curve order, with the hint. Gate
    nit: elided at the right edge, the names pushed the hint out of a tile; a text
    that does not fit counts the curves, the hint kept."""
    from qtpy.QtWidgets import QApplication
    from ferrodac.ui.panels import ChartPanel
    names = ["Chamber pressure (PKR 251)", "Foreline pressure (TPR 280)",
             "Turbo speed (HiPace 300)", "Gauge 4 (CMR 361)"]
    p = ChartPanel()
    for i, n in enumerate(names):
        p.add_source(f"lab/p{i + 1}", types.SimpleNamespace(unit="", name=n, label=n))
    p.resize(420, 300)
    p.show()
    QApplication.processEvents()
    for k in ("lab/p3", "lab/p2", "lab/p4", "lab/p1"):    # failing out of order
        p.set_load_state(k, "failed")
    QApplication.processEvents()
    full = p.load_text()
    assert full == ("⚠ Failed to load " + ", ".join(names) + " — pan or zoom to retry")
    vb = p._pi.vb.sceneBoundingRect()
    lbl = p._load_lbl
    assert lbl.width() <= vb.width()
    assert lbl.text() == "⚠ 4 curves failed to load — pan or zoom to retry"
    p.set_load_state("lab/p1", "loading")
    QApplication.processEvents()
    assert lbl.width() <= vb.width() and "pan or zoom to retry" in lbl.text()
    p.set_load_state("lab/p1", "failed")
    p.resize(1600, 300)                                     # room enough: the whole text
    QApplication.processEvents()
    assert lbl.text() == full
    p.close()


@pytest.mark.ui
def test_the_first_retry_is_quiet_and_navigation_cancels_retries(qapp):
    """I-14: one failure that heals on the first retry shows no label at all; a
    navigation drops a scheduled retry and clears the labels."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    reads.errors[-1](RuntimeError("hub timeout"))
    assert panel.load_state("dev/a") is None             # quiet while retry #1 is due
    later.fire()
    reads.errors[-1](RuntimeError("hub timeout"))
    assert panel.load_state("dev/a") == "loading"
    assert "Loading dev/a" in panel.load_text()
    n = len(reads.pending)
    tc.park_window(BASE + 100, BASE + 200)
    panel.clear_history()
    cf.reconcile(force=True)                             # navigation
    assert panel.load_state("dev/a") is None
    m = len(reads.pending)
    assert m == n + 1                                    # its own base draw
    later.fire()                                         # the old retry fires...
    assert len(reads.pending) == m                       # ...and is dropped
    assert cf.draws_pending() == 1


@pytest.mark.ui
def test_a_partly_failed_read_splices_what_was_served(qapp):
    """I-14 with I-12: a display read that served part of its span (the local tier)
    and failed the rest (the hub) draws the served part and keeps the drawing in the
    failed span."""
    st, tc, panel, reads, resolver, cf = _flicker_rig()
    before = _in(panel, "dev/a", 95, 100)
    cf.on_chart_zoom(panel, BASE + 80, BASE + 100)
    s, q0, q1, mp, deliver = reads.pending[-1]
    x, y, _ = resolver.query_display(s, q0, q1, mp)
    served = np.asarray(x) <= BASE + 95
    deliver((np.asarray(x)[served], np.asarray(y)[served], [(BASE + 95, BASE + 100)]))
    assert _in(panel, "dev/a", 95, 100) == before        # the failed span: kept
    assert _in(panel, "dev/a", 80, 94.9) > 100           # the served span: detail
    assert panel.load_state("dev/a") == "failed"         # no retries configured


def _deliver_all(reads, resolver, since=0):
    """Serve every request queued from index `since` on, through the display read."""
    for s, q0, q1, mp, deliver in list(reads.pending[since:]):
        deliver(resolver.query_display(s, q0, q1, mp))


def _fail_all(reads, since=0):
    for on_error in list(reads.errors[since:]):
        on_error(RuntimeError("hub timeout"))


@pytest.mark.ui
def test_a_keep_span_with_nothing_drawn_takes_the_result(qapp):
    """I-12 at the panel: keep means keep what is DRAWN. A keep span over which the
    buffer holds no sample (a buffer re-made or emptied since the span was named)
    takes the result's samples, so it can never blank the user's view."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    p.apply_config({"logy": False})
    p.set_window_curve("dev/a", BASE + np.arange(0, 100.01, 1.0), np.full(101, 3.0),
                       keep=[(BASE + 45, BASE + 55)])          # onto an empty buffer
    assert _in(p, "dev/a", 45, 55) == 11 and len(p._buf["dev/a"]) == 101
    p.set_window_curve("dev/a", BASE + np.arange(0, 100.01, 0.5), np.full(201, 4.0),
                       span=(BASE, BASE + 100), keep=[(BASE + 45, BASE + 55)])
    b = p._buf["dev/a"]
    held = (b.x >= BASE + 45) & (b.x <= BASE + 55)
    assert held.sum() == 11 and np.all(b.y[held] == 3.0)       # drawn there: kept
    assert np.all(b.y[~held] == 4.0) and np.all(np.diff(b.x) > 0)


@pytest.mark.ui
def test_a_re_route_after_a_zoom_draws_the_view(qapp):
    """Review blocker (phase A): a rename, a route toggle, a ⚙ relabel or a
    collaborator's source_names.json re-routes a curve (remove_source + add_source +
    backfill_route). Its fresh buffer must not inherit the old curve's detail span:
    the base draw kept that span and dropped every sample in the user's view."""
    st, tc, panel, reads, resolver, cf = _flicker_rig()
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    _deliver_all(reads, resolver)
    assert _in(panel, "dev/a", 90, 100) > 900                  # the detail landed
    n = len(reads.pending)
    panel.remove_source("dev/a")
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="A", label="A"))
    cf.backfill_route("dev/a", panel)
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 90, 100) > 0                    # the view is drawn
    assert _in(panel, "dev/a", 50, 89.9) > 0 and _in(panel, "dev/a", 100.1, 150) > 0


@pytest.mark.ui
def test_a_failed_detail_never_blanks_the_view_under_a_later_base(qapp):
    """Review blocker (phase A): a detail read the hub failed (delivered as failed
    spans) drew nothing finer there, so a base landing after it must fill the view —
    it used to keep the failed detail's span and leave the view blank."""
    st, tc, panel, reads, resolver, cf = _flicker_rig()
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)                                   # navigation: base in flight
    base = reads.pending[-1]
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    s, q0, q1, mp, deliver = reads.pending[-1]
    deliver((np.array([]), np.array([]), [(q0, q1)]))          # the detail: all failed
    s, q0, q1, mp, deliver = base
    deliver(resolver.query_display(s, q0, q1, mp))             # the base: served
    assert _in(panel, "dev/a", 90, 100) > 0
    assert _in(panel, "dev/a", 60, 89.9) > 0


@pytest.mark.ui
def test_after_both_slots_failed_a_fill_draws_the_view_and_clears_the_label(qapp):
    """Review blocker + should (phase A): the hub is down at navigation, the user zooms,
    base and detail both run out of retries; the hub recovers and a prefetch fill
    lands. The fill gives each failed slot one more attempt: the whole window is
    drawn, the view included, and "failed to load" goes away."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    for _ in range(12):                    # 1 + 3 retries per slot, one retry read at a
        _fail_all(reads)                   #   time (a settled read's on_error is a no-op)
        if not later.fire():
            break
    assert panel.load_state("dev/a") == "failed" and cf.draws_pending() == 0
    n = len(reads.pending)
    cf.refresh()                                               # the hub answers again
    assert sorted(k[0] for k in reads.keys[n:]) == ["chart-win", "chart-zoom"]
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 90, 100) > 900                  # the view: detail
    assert _in(panel, "dev/a", 60, 89.9) > 0 and _in(panel, "dev/a", 100.1, 160) > 0
    assert panel.load_state("dev/a") is None and panel.load_text() == ""


@pytest.mark.ui
def test_a_gesture_gives_a_failed_base_one_more_attempt(qapp):
    """Review should (phase A): the base ran out of retries; the hub comes back and the
    user zooms out to the whole window. The gesture re-asks the base too, so the
    label goes away with the data instead of outliving the recovery."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    for _ in range(4):
        _fail_all(reads, since=len(reads.errors) - 1)
        later.fire()
    assert panel.load_state("dev/a") == "failed"
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + 60, BASE + 160)
    assert sorted(k[0] for k in reads.keys[n:]) == ["chart-win", "chart-zoom"]
    _deliver_all(reads, resolver, since=n)
    assert panel.load_state("dev/a") is None
    assert _in(panel, "dev/a", 60, 160) > 2000


@pytest.mark.ui
def test_one_retry_read_is_in_flight_at_a_time(qapp):
    """Review of the fix: every (curve, slot) ran its own retry chain, and on a hung
    hub each retry held one of the ReadService's two workers for the RPC deadline (4
    curves x base + detail: both busy ~40 s after a gesture, local reads starved). A
    retry due while another retry's read is in flight waits its own delay again,
    still due ("loading"); it is sent once that read has landed or failed."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later, keys=("dev/a", "dev/b"))
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    n = len(reads.pending)
    _fail_all(reads, since=n - 2)                       # both details fail
    assert sorted(later.fire()) == [250, 250]
    assert len(reads.pending) == n + 1                  # one retry read is sent...
    assert later.due and later.due[0][0] == 250         # ...the other waits again
    assert cf.draws_pending() == 2                      # (in flight + still due)
    later.fire()
    assert len(reads.pending) == n + 1                  # still in flight: waits again
    _deliver_all(reads, resolver, since=n)              # the retry lands
    later.fire()
    assert len(reads.pending) == n + 2                  # now the other one is sent
    assert {p[0] for p in reads.pending[n:]} == {"dev/a", "dev/b"}
    _deliver_all(reads, resolver, since=n + 1)
    assert cf.draws_pending() == 0 and later.due == []


@pytest.mark.ui
def test_a_gesture_leaves_a_failed_detail_to_its_due_retry(qapp):
    """Merge-gate should (soak): on a hung hub every gesture re-armed every failed
    curve's detail and sent it at once, so each hub curve held a read worker for the
    RPC deadline all the time (a probe read queued behind them waited 16.6 s median,
    5.4 s on main). While a failed detail's retry is due, a gesture asks nothing for
    it: the retry, one read at a time per feed, reads the wanted view — the last
    gesture's."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later, keys=("dev/a", "dev/b"))
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    n = len(reads.pending)
    _fail_all(reads, since=n - 2)                       # both details fail: retries due
    for lo in (60, 70, 120, 75):                        # gestures, far and near
        cf.on_chart_zoom(panel, BASE + lo, BASE + lo + 10)
    assert reads.keys[n:] == []                         # nothing sent meanwhile
    later.fire()                                        # due: one retry read at a time,
    assert [p[1:3] for p in reads.pending[n:]] == [(BASE + 65, BASE + 95)]   # the view
    _deliver_all(reads, resolver, since=n)
    later.fire()
    assert [p[1:3] for p in reads.pending[n + 1:]] == [(BASE + 65, BASE + 95)]
    _deliver_all(reads, resolver, since=n + 1)
    assert {p[0] for p in reads.pending[n:]} == {"dev/a", "dev/b"}
    assert cf.draws_pending() == 0 and later.due == []
    assert _in(panel, "dev/a", 75, 85) > 900 and _in(panel, "dev/b", 75, 85) > 900


@pytest.mark.ui
def test_gestures_on_a_hung_hub_do_not_restart_a_failed_detail_s_retries(qapp):
    """Merge-gate (soak): on a hung hub a curve's detail read comes back with its span
    failed (I-14), and a gesture made while it was on its way was sent at once — one
    read worker per hub curve for the RPC deadline, all the time — and a gesture
    mid-chain re-armed it (the count back to 0), so a user who kept panning never saw
    "failed to load". Mid-chain the gesture's view is left to the retry (one retry
    read in flight per feed), its count kept; once the chain ran out, the view that
    waited gets one more attempt, and a later gesture re-arms the chain."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)

    def hub_fails():                                    # the display read's answer
        s, q0, q1, mp, deliver = reads.pending[-1]
        deliver((np.array([]), np.array([]), [(q0, q1)]))
    cf.on_chart_zoom(panel, BASE + 90, BASE + 100)
    hub_fails()                                         # retry due
    for i in range(3):
        n = len(reads.pending)
        cf.on_chart_zoom(panel, BASE + 91 + i, BASE + 101 + i)   # while it is due:
        assert len(reads.pending) == n                  #   nothing sent
        later.fire()                                    # the retry reads the view
        assert len(reads.pending) == n + 1
        assert reads.pending[-1][1:3] == (BASE + 81 + i, BASE + 111 + i)
        cf.on_chart_zoom(panel, BASE + 92 + i, BASE + 102 + i)   # while it is read:
        assert len(reads.pending) == n + 1              #   waits as the slot's next
        hub_fails()                                     # it fails: that view is left
        assert len(reads.pending) == n + 1 + (i == 2)   #   to the next retry, or, the
    assert reads.pending[-1][1:3] == (BASE + 84, BASE + 114)     # chain run out, sent
    hub_fails()                                         #   once, its count kept
    assert panel.load_state("dev/a") == "failed" and later.due == []
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + 95, BASE + 105)      # retries ran out: a gesture
    assert len(reads.pending) == n + 1                  #   re-arms it
    _deliver_all(reads, resolver, since=n)
    assert panel.load_state("dev/a") is None


@pytest.mark.ui
def test_a_throttle_tick_gives_a_failed_base_no_extra_attempt(qapp):
    """Review of the fix: a "failed to load" base got one more attempt on every 150 ms
    throttle tick of a drag (each, on a hung hub, holding a read worker for the RPC
    deadline). It gets it on a gesture's first step only (ChartPanel.zoom_trailing)."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    for _ in range(4):
        _fail_all(reads, since=len(reads.errors) - 1)
        later.fire()
    assert panel.load_state("dev/a") == "failed"
    panel.on_zoom = lambda a, b: cf.on_chart_zoom(panel, a, b)
    vb = panel._pi.vb
    vb.setXRange(BASE + 70, BASE + 80, padding=0)
    n = len(reads.keys)
    panel._zoom_gesture()                               # the gesture's first step
    assert sorted(k[0] for k in reads.keys[n:]) == ["chart-win", "chart-zoom"]
    _fail_all(reads, since=n)                           # the hub is still down
    vb.setXRange(BASE + 100, BASE + 110, padding=0)
    panel._zoom_more = True
    n = len(reads.keys)
    panel._zoom_tick()                                  # a throttle tick of the drag
    panel._zoom_timer.stop()
    assert reads.keys[n:] == []                         # no extra base read (the
    later.fire()                                        #   detail's retry is due: it
    assert [k[0] for k in reads.keys[n:]] == ["chart-zoom"]   # reads the tick's view)
    assert reads.pending[-1][1:3] == (BASE + 90, BASE + 120)


@pytest.mark.ui
def test_a_failed_curve_stays_failed_without_blinking_while_fills_land(qapp):
    """Review nit (phase A): a fill re-tries a failed curve ONCE, its count kept — a
    success clears the label; a failure leaves it "failed", with no new retry chain
    (re-arming the chain made the label blink failed → none → loading → failed)."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _flicker_rig(later=later)
    tc.park_window(BASE + 60, BASE + 160)
    panel.clear_history()
    cf.reconcile(force=True)
    for _ in range(4):
        _fail_all(reads, since=len(reads.errors) - 1)
        later.fire()
    seen = []
    panel_set = panel.set_load_state

    def spy(key, state):
        seen.append(state)
        panel_set(key, state)
    panel.set_load_state = spy
    for _ in range(3):                                         # fills, the hub still down
        n = len(reads.errors)
        cf.refresh()
        assert len(reads.errors) == n + 1                      # one attempt per fill
        cf.refresh()
        assert len(reads.errors) == n + 1                      # not while in flight
        _fail_all(reads, since=n)
        assert later.due == []                                 # no new retry chain
    assert set(seen) == {"failed"}                             # never cleared, no blink
    n = len(reads.pending)
    cf.refresh()                                               # the hub is back
    _deliver_all(reads, resolver, since=n)
    assert panel.load_state("dev/a") is None and _in(panel, "dev/a", 60, 160) > 0


@pytest.mark.ui
def test_a_prefetch_fill_refreshes_and_never_navigates(qapp):
    """The app glue: a fill (MainWindow._flush_prefetch_redraw) asks ChartFeed.refresh()
    — never reconcile(force=True), which is navigation (§22 I-13) — with where the
    fills brought data (PlaybackPrefetcher.take_filled), drained on every flush."""
    from ferrodac.ui import app as app_mod
    calls = []
    feed = types.SimpleNamespace(refresh=lambda filled=None: calls.append(("refresh",
                                                                           filled)),
                                 reconcile=lambda force=False: calls.append(("rec", force)))
    tc = types.SimpleNamespace(playing=False)
    app = types.SimpleNamespace(chart_feed=feed, time_context=tc,
                                _prefetch_redraw_pending=True)
    app_mod.MainWindow._flush_prefetch_redraw(app)       # no prefetcher: not known
    assert calls == [("refresh", None)] and app._prefetch_redraw_pending is False
    fills = [{"dev/a": [(1.0, 2.0)]}, {}]
    app._prefetcher = types.SimpleNamespace(take_filled=lambda: fills.pop(0))
    app_mod.MainWindow._flush_prefetch_redraw(app)
    assert calls[-1] == ("refresh", {"dev/a": [(1.0, 2.0)]})
    tc.playing = True
    app_mod.MainWindow._flush_prefetch_redraw(app)
    assert len(calls) == 2 and fills == []               # playing: advance() draws
    drained = []                                         # and a fill while playing is
    app._prefetcher = types.SimpleNamespace(take_filled=lambda: drained.append(1))
    app.reads, app._timeline_win = None, None            # dropped at once (the pause
    app_mod.MainWindow._on_prefetch_filled(app)          # redraws the window)
    assert drained == [1] and len(calls) == 2


# -- §22 I-13/I-15 phase B: the view in the spec, the left edge (2026-12-15) ----------
# The repros: test_chart_hub_flicker.py (the load edge, the end-to-end scenario) and
# test_chart_window_edges.py (bracketing, the parked window edge to edge).

def _parked_rig(later=None, view_spec=True):
    """A REAL ChartPanel over a 300 s / 100 Hz store (y = 1), parked on [50, 150]
    (now = 300) — the window draw NOT delivered yet."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    t = BASE + np.arange(30_000) * 0.01
    st.add_source("dev/a", name="dev/a")
    st.append("dev/a", t, np.ones_like(t), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    panel = ChartPanel()
    panel.resize(900, 300)
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    reads = _FakeReads()
    resolver = Resolver([st])
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay(), later=later, view_spec=view_spec)
    tc.park_window(BASE + 50, BASE + 150)
    panel.clear_history()
    cf.reconcile(force=True)
    return st, tc, panel, reads, resolver, cf


def _view_of(panel):
    (a, b), _ = panel._pi.vb.viewRange()
    return a, b


@pytest.mark.ui
def test_a_parked_navigation_frames_the_window_and_draws_past_its_edges(qapp):
    """I-15: a navigation frames the chart on EXACTLY the window (no padding) and the
    base reaches one window width past both edges (never past now) at 3x the pixel
    budget, so the window keeps its density, the line runs to the plot's edges and a
    drag past them shows data at once. The playback prefetcher's full-resolution
    backfill gets the window and a quarter of it each side, not the base's margins."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    assert _view_of(panel) == pytest.approx((BASE + 50, BASE + 150), abs=1e-6)
    (s, q0, q1, mp, deliver), = reads.pending
    mp1 = max(400, int(panel.plot.width()) * 2)
    assert (q0, q1, mp) == (BASE - 50, BASE + 250, 3 * mp1)
    assert cf.prefetch_spans == ((BASE + 25, BASE + 175),)
    assert cf.prefetch_keys == frozenset({"dev/a"})       # the curves drawn over them
    deliver(resolver.query_display(s, q0, q1, mp, bracket=True))
    assert _in(panel, "dev/a", 0, 49) > 0 and _in(panel, "dev/a", 151, 250) > 0
    assert _view_of(panel) == pytest.approx((BASE + 50, BASE + 150), abs=1e-6)


@pytest.mark.ui
def test_a_gesture_reads_its_view_with_margins_and_grows_the_base_near_its_edge(qapp):
    """I-13: a settled gesture's DETAIL covers the view and one view width each side
    (never past now) at the view's pixel density; when the view comes within half a
    view width of the span the base was asked for, the base is asked again over the
    new spec — spliced, so what was drawn outside it stays (I-12)."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    _deliver_all(reads, resolver)
    n = len(reads.pending)
    mp1 = max(400, int(panel.plot.width()) * 2)
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)      # deep inside: no new base
    assert [k[0] for k in reads.keys[n:]] == ["chart-zoom"]
    assert reads.pending[-1][1:4] == (BASE + 90, BASE + 120, 3 * mp1)
    _deliver_all(reads, resolver, since=n)
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + 200, BASE + 240)      # within w/2 of the base's end
    assert sorted(k[0] for k in reads.keys[n:]) == ["chart-win", "chart-zoom"]
    spans = {k[0]: p[1:3] for k, p in zip(reads.keys[n:], reads.pending[n:], strict=True)}
    assert spans["chart-zoom"] == (BASE + 160, BASE + 280)
    assert spans["chart-win"] == (BASE + 50, BASE + 280)
    # the prefetcher backfills the window and the view, not the hull of both (the
    # stretch between them, at full resolution, the user does not look at)
    assert cf.prefetch_spans == ((BASE + 50, BASE + 150), (BASE + 190, BASE + 250))
    _deliver_all(reads, resolver, since=n)
    assert _in(panel, "dev/a", 0, 49) > 0                # outside the new span: kept
    assert _in(panel, "dev/a", 251, 280) > 0


@pytest.mark.ui
def test_one_detail_read_in_flight_per_curve_the_newest_view_waits(qapp):
    """I-13 (1), review of the fix: a detail request made while one is in flight does
    not cancel it (on a hub slower than the zoom throttle none would ever land); it
    waits as the slot's next, a newer one replacing it, and is sent when the read in
    flight lands — which is drawn, spliced over its own span. A navigation drops
    the waiting one with the one in flight."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    _deliver_all(reads, resolver)
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)
    cf.on_chart_zoom(panel, BASE + 60, BASE + 70)        # in flight: waits
    cf.on_chart_zoom(panel, BASE + 70, BASE + 80)        # replaces the waiting one
    assert [p[1:3] for p in reads.pending[n:]] == [(BASE + 90, BASE + 120)]
    assert cf.draws_pending() == 1
    _deliver_all(reads, resolver, since=n)               # lands: drawn, the next sent
    assert _in(panel, "dev/a", 99, 111) > 500            # 100 Hz detail
    assert [p[1:3] for p in reads.pending[n + 1:]] == [(BASE + 60, BASE + 90)]
    _deliver_all(reads, resolver, since=n + 1)
    assert cf.draws_pending() == 0 and len(reads.pending) == n + 2
    cf.on_chart_zoom(panel, BASE + 100, BASE + 102)
    cf.on_chart_zoom(panel, BASE + 104, BASE + 106)      # waits...
    tc.park_window(BASE + 40, BASE + 140)
    panel.clear_history()
    cf.reconcile(force=True)                             # ...and a navigation drops it
    m = len(reads.pending)
    reads.pending[n + 2][4](resolver.query_display(*reads.pending[n + 2][:4]))
    assert len(reads.pending) == m                       # nothing sent after it


@pytest.mark.ui
def test_a_gesture_inside_the_last_detail_asks_nothing(qapp):
    """Review of the fix: the 150 ms zoom throttle re-asked the detail on every tick of
    a drag though the view was still inside the last detail's span (the view and one
    view width each side) — 5 of every 8 fires, 32 hub Queries per second of drag for
    4 curves. A gesture now asks again only when the view leaves that span's inner
    half-view margin, its width changes by more than 25 % (a wheel notch), or a
    detail read of the chart failed."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    _deliver_all(reads, resolver)
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)      # detail [90, 120]
    n = len(reads.pending)
    _deliver_all(reads, resolver, since=n - 1)
    for lo in (102, 104, 96):                             # inside, 5 s to spare
        cf.on_chart_zoom(panel, BASE + lo, BASE + lo + 10)
    assert len(reads.pending) == n
    assert cf._view[id(panel)] == (BASE + 96, BASE + 106)    # the wanted view follows
    cf.on_chart_zoom(panel, BASE + 106, BASE + 116)      # under 5 s to spare: asks
    assert reads.pending[-1][1:3] == (BASE + 96, BASE + 126)
    _deliver_all(reads, resolver, since=n)
    n = len(reads.pending)
    cf.on_chart_zoom(panel, BASE + 107, BASE + 114)      # 30 % narrower: asks
    assert len(reads.pending) == n + 1
    reads.errors[-1](RuntimeError("hub timeout"))         # that read failed:
    cf.on_chart_zoom(panel, BASE + 107.5, BASE + 114.5)  # the next gesture asks again
    assert len(reads.pending) == n + 2


@pytest.mark.ui
def test_a_coarser_detail_never_overwrites_a_finer_one(qapp):
    """I-12 for details: after a zoom-out, the wider view is read coarser than the
    zoomed-in one was; it fills around the finer detail and keeps it. A finer detail
    (zooming in again) overwrites it."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    _deliver_all(reads, resolver)
    cf.on_chart_zoom(panel, BASE + 95, BASE + 100)       # fine: 100 Hz raw
    _deliver_all(reads, resolver, since=len(reads.pending) - 1)
    fine = _in(panel, "dev/a", 95, 100)
    assert fine == 501
    cf.on_chart_zoom(panel, BASE + 60, BASE + 140)       # zoom out: a coarser read
    _deliver_all(reads, resolver, since=len(reads.pending) - 1)
    assert _in(panel, "dev/a", 95, 100) == fine          # the finer detail stays
    assert 0 < _in(panel, "dev/a", 60, 90) < 30 * 100    # around it: the coarser one
    x = np.asarray(panel._buf["dev/a"].x)
    assert np.all(np.diff(x) >= 0)                       # (envelope pairs share an x)


@pytest.mark.ui
def test_the_plot_export_draws_exactly_the_window(qapp):
    """view_spec=False (the recording plot export): no framing, no margins, no
    bracketing, no loading band (a scene item: it would land in the exported image)
    — its copies are framed by zoom_time and draw exactly the window, as they always
    did."""
    st, tc, panel, reads, resolver, cf = _parked_rig(view_spec=False)
    mp1 = max(400, int(panel.plot.width()) * 2)
    (s, q0, q1, mp, deliver), = reads.pending
    assert (q0, q1, mp) == (BASE + 50, BASE + 150, mp1)
    assert panel._pi.vb.autoRangeEnabled()[0]            # not framed: X autoranges
    assert panel.pending_band() == []                    # nothing drawn, yet no band
    deliver(resolver.query_display(s, q0, q1, mp))
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)
    assert reads.pending[-1][1:4] == (BASE + 100, BASE + 110, mp1)
    assert cf.prefetch_spans == ((BASE + 50, BASE + 150),)


def test_an_owned_bracketed_read_keeps_its_one_sample_past_the_window():
    """I-15: the defensive clip to the request's t1 keeps the ONE sample (envelope
    bucket) a bracketed read added past it; an un-owned read (under a live tail)
    still stops at t1."""
    from ferrodac.ui.chartfeed import _clip
    x = np.array([9.0, 10.0, 12.0, 12.0, 15.0, np.nan, 18.0])
    y = np.arange(7.0)
    cx, _ = _clip((x, y), 11.0, bracket=True)
    assert list(cx[np.isfinite(cx)]) == [9.0, 10.0, 12.0, 12.0]
    cx, _ = _clip((x, y), 11.0)
    assert list(cx[np.isfinite(cx)]) == [9.0, 10.0]


@pytest.mark.ui
def test_the_loading_band_covers_what_a_read_in_flight_has_not_drawn(qapp):
    """I-14: while a read is in flight, the span it asks for that the curve has nothing
    drawn in carries a hatched "loading" band behind the curves; a detail refining a
    drawn span shows none; a landed read takes its band away."""
    st, tc, panel, reads, resolver, cf = _parked_rig()
    assert panel.pending_band() == [(BASE - 50, BASE + 250, "loading")]
    _deliver_all(reads, resolver)
    assert panel.pending_band() == []
    cf.on_chart_zoom(panel, BASE + 100, BASE + 110)      # refines a drawn span
    assert panel.pending_band() == []
    _deliver_all(reads, resolver, since=len(reads.pending) - 1)
    tc.park_window(BASE + 150, BASE + 250)
    panel.clear_history()
    cf.reconcile(force=True)                             # a new window: nothing drawn
    assert panel.pending_band() == [(BASE + 50, BASE + 300, "loading")]


@pytest.mark.ui
def test_a_failed_span_is_banded_then_failed_and_never_bridged(qapp):
    """I-14: a span a read failed to serve, with nothing drawn there, is banded
    "loading" while its retries run and "failed" once they ran out, and the line
    breaks there instead of drawing a straight segment across it."""
    later = _Later()
    st, tc, panel, reads, resolver, cf = _parked_rig(later=later)
    s, q0, q1, mp, deliver = reads.pending[-1]
    x, y, _ = resolver.query_display(s, q0, q1, mp, bracket=True)
    hole = (np.asarray(x) > BASE + 100) & (np.asarray(x) < BASE + 120)
    deliver((np.asarray(x)[~hole], np.asarray(y)[~hole], [(BASE + 100, BASE + 120)]))
    assert panel.pending_band() == [(BASE + 100, BASE + 120, "loading")]
    cx, cy = panel._curves["dev/a"].getData()
    inside = (np.asarray(cx) > BASE + 100) & (np.asarray(cx) < BASE + 120)
    assert np.isnan(np.asarray(cy)[inside]).any()        # broken, not bridged
    for _ in range(3):                                   # the retries fail as well
        later.fire()
        s, q0, q1, mp, deliver = reads.pending[-1]
        deliver((np.array([]), np.array([]), [(q0, q1)]))
    assert panel.load_state("dev/a") == "failed"
    assert panel.pending_band() == [(BASE + 100, BASE + 120, "failed")]


def _segments_over(panel, key, lo, hi):
    """Painted line segments (both ends finite: connect="finite") overlapping [lo, hi]."""
    x, y = panel._curves[key].getData()
    x = np.asarray(x if x is not None else [], dtype="f8")
    y = np.asarray(y if y is not None else [], dtype="f8")
    if x.size < 2:
        return 0
    ok = np.isfinite(x[:-1]) & np.isfinite(x[1:]) & np.isfinite(y[:-1]) & np.isfinite(y[1:])
    return int((ok & (x[:-1] <= hi) & (x[1:] >= lo)).sum())


@pytest.mark.ui
def test_a_read_in_flight_never_breaks_a_drawn_line(qapp):
    """I-12 "never less" (review of phase B): zoomed between two drawn samples of a
    sparse source (one per minute, a 10 s view), the detail on its way holds no
    buffered sample — it must NOT break the line drawn across the view: the segment
    joining the two samples stays painted until the result is spliced in. Only a
    span a read FAILED to serve breaks the line (the next test's twin). It used to
    vanish while the read was in flight: the user's "whole line vanishes"."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    t = BASE + np.arange(0.0, 3000.0, 60.0)
    st.add_source("dev/a", name="dev/a")
    st.append("dev/a", t, 1.0 + 0.1 * np.sin(t / 300.0), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 3000)
    panel = ChartPanel()
    panel.resize(900, 300)
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    reads, resolver = _FakeReads(), Resolver([st])
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    tc.park_window(BASE + 600, BASE + 1800)
    panel.clear_history()
    cf.reconcile(force=True)
    _deliver_all(reads, resolver)
    lo, hi = BASE + 1215, BASE + 1225                    # between the samples at 1200, 1260
    assert _segments_over(panel, "dev/a", lo, hi) == 1
    panel.plot.getViewBox().setXRange(lo, hi, padding=0)
    cf.on_chart_zoom(panel, lo, hi)                      # the detail is in flight
    assert _segments_over(panel, "dev/a", lo, hi) == 1   # still drawn across the view
    assert panel.pending_band() == []                    # inside the drawn extent: no band
    _deliver_all(reads, resolver, since=len(reads.pending) - 1)
    assert _segments_over(panel, "dev/a", lo, hi) == 1


@pytest.mark.ui
def test_an_in_flight_span_is_banded_only_beyond_the_drawn_extent_within_coverage(qapp):
    """ChartPanel.set_pending(inflight=): an in-flight span never breaks the line; it
    is banded "loading" only beyond the curve's drawn extent (inside it the line is
    drawn across), and there only where the curve's coverage says data exists — no
    hatching past a recording's end while a drag reads past it. Unknown coverage:
    the whole part beyond the extent (the read may still find data there)."""
    from ferrodac.ui.panels import ChartPanel
    panel = ChartPanel()
    panel.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
    panel.apply_config({"logy": False})
    x = BASE + np.arange(100.0, 201.0)
    panel.set_query_owned({"dev/a"})
    panel.set_window_curve("dev/a", x, np.ones_like(x))
    panel.set_pending("dev/a", inflight=[(BASE + 50, BASE + 300)])
    assert panel.pending_band() == [(BASE + 50, BASE + 100, "loading"),
                                    (BASE + 200, BASE + 300, "loading")]
    cx, cy = panel._curves["dev/a"].getData()
    assert np.isfinite(np.asarray(cy)).all()             # never a break
    panel.set_pending("dev/a", inflight=[(BASE + 120, BASE + 180)])
    assert panel.pending_band() == []                    # all inside the drawn extent
    panel.set_gap_provider(lambda key: [(BASE + 80, BASE + 250)])
    panel.set_pending("dev/a", inflight=[(BASE + 50, BASE + 300)])
    assert panel.pending_band() == [(BASE + 80, BASE + 100, "loading"),
                                    (BASE + 200, BASE + 250, "loading")]
    panel.set_pending("dev/a", loading=[(BASE + 120, BASE + 180)],
                      inflight=[(BASE + 120, BASE + 180)])
    assert panel.pending_band() == []                    # drawn in: neither bands it
    panel.set_pending("dev/a")
    assert panel.pending_band() == []


@pytest.mark.ui
def test_the_export_preview_never_shows_the_loading_band(qapp, monkeypatch):
    """The band is display-only: the ⚙ ▸ Export… dialog's preview renders the live
    chart through ImageExporter (a scene render), so it hides the band for the
    render and shows it again after."""
    from pyqtgraph.exporters import ImageExporter

    from ferrodac.ui.workspace import Dashboard
    st, tc, panel, reads, resolver, cf = _parked_rig()
    assert panel.pending_band()                          # the base is still loading
    seen = []
    real = ImageExporter.export

    def export(self, *a, **kw):
        seen.append([it.isVisible() for it in panel._pending_items])
        return real(self, *a, **kw)
    monkeypatch.setattr(ImageExporter, "export", export)
    pix = Dashboard._render_panel_preview(types.SimpleNamespace(), panel,
                                          {"width": 400, "height": 200})
    assert pix is not None and seen == [[False]]
    assert all(it.isVisible() for it in panel._pending_items)   # shown again


# -- review of phase B: the view on pause, play and 'A' (2026-12-15) -------------------

def _view_rig(n_panels=1):
    """REAL ChartPanels over a 30 000 s / 1 Hz store, now = 30 000, LIVE with a
    3600 s window and the reset draw delivered; hand-fired reads."""
    from ferrodac.ui.panels import ChartPanel
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    t = BASE + np.arange(30_000.0)
    st.add_source("dev/a", name="dev/a")
    st.append("dev/a", t, 1.0 + 0.1 * np.sin(t / 300.0), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=3600.0, now_fn=lambda: BASE + 30_000)
    panels = []
    for _ in range(n_panels):
        p = ChartPanel()
        p.resize(900, 300)
        p.add_source("dev/a", types.SimpleNamespace(unit="", name="a", label="a"))
        p.apply_config({"logy": False})
        panels.append(p)
    reads, resolver = _FakeReads(), Resolver([st])
    cf = ChartFeed(panels=lambda: list(panels), resolver=lambda: resolver,
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    for p in panels:
        p.clear_history()
    cf.reconcile(force=True)                             # LIVE reset: the window's history
    _deliver_all(reads, resolver)
    for p in panels:
        p._pi.vb.updateAutoRange()
    return st, tc, panels, reads, resolver, cf


def _navigate(tc, panels, cf, reads, resolver, a, b):
    tc.park_window(a, b)
    for p in panels:
        p.clear_history()
    cf.reconcile(force=True)
    _deliver_all(reads, resolver, since=0)


@pytest.mark.ui
def test_a_pause_holds_the_view_and_draws_past_its_left_edge(qapp):
    """Review of phase B: pausing LIVE (no navigation) parks the chart without a
    frame. Its X stayed on the autorange inherited from LIVE and the base read
    exactly the window, so the line started ~4% into the plot although the store
    holds data from long before. A pause now HOLDS X where it is (no jump) and makes
    that the chart's view: the base reads past its edges and the line reaches them."""
    st, tc, (panel,), reads, resolver, cf = _view_rig()
    (v0, v1), _ = panel._pi.vb.viewRange()
    assert panel._pi.vb.autoRangeEnabled()[0]           # LIVE: X autoranges
    n = len(reads.pending)
    tc.pause()
    cf.reconcile()                                       # LIVE → PARKED, no navigation
    (h0, h1), _ = panel._pi.vb.viewRange()
    assert (h0, h1) == pytest.approx((v0, v1), abs=1e-6)        # held: no jump
    assert not panel._pi.vb.autoRangeEnabled()[0]
    (s, q0, q1, mp, deliver), = reads.pending[n:]
    assert q0 < v0 - 0.5 * (v1 - v0)                     # the base reads past the view
    deliver(resolver.query_display(s, q0, q1, mp, bracket=True))
    x = np.asarray(panel._buf["dev/a"].x)
    assert x[0] < v0                                     # the line reaches the left edge
    assert panel._pi.vb.viewRange()[0] == pytest.approx([v0, v1], abs=1e-6)


@pytest.mark.ui
def test_play_after_a_navigation_follows_the_playhead_again(qapp):
    """Phase B frames a navigation exactly (X autorange off); before it, X kept
    autoranging after a Timeline load, so Play followed the playhead. Entering
    PLAYING puts a held X the user left alone back on autorange — also after a
    pause (play, pause, play) and after 'A' — while a view the user zoomed stays."""
    st, tc, (panel,), reads, resolver, cf = _view_rig()
    vb = panel._pi.vb
    _navigate(tc, [panel], cf, reads, resolver, BASE + 10_000, BASE + 13_600)
    assert not vb.autoRangeEnabled()[0]                  # framed exactly
    tc.play()
    cf.reconcile()
    assert tc.mode is Mode.PLAYING and vb.autoRangeEnabled()[0]
    vb.updateAutoRange()
    tc.pause()
    cf.reconcile()                                       # held where play left it
    assert not vb.autoRangeEnabled()[0]
    tc.play()
    cf.reconcile()
    assert vb.autoRangeEnabled()[0]                      # …and released on play
    _navigate(tc, [panel], cf, reads, resolver, BASE + 10_000, BASE + 13_600)
    vb.setXRange(BASE + 11_000, BASE + 11_500, padding=0)   # the user zooms
    tc.play()
    cf.reconcile()
    assert not vb.autoRangeEnabled()[0]                  # the user's view stays
    assert vb.viewRange()[0] == pytest.approx([BASE + 11_000, BASE + 11_500], abs=1e-6)


@pytest.mark.ui
def test_the_auto_button_on_a_parked_chart_frames_the_window(qapp):
    """Review of phase B: 'A' on a parked chart ran the plain autorange, which fits
    the whole buffer — the base's margins past the window and whatever a pan drew —
    with padding: about 3x the window, the line starting mid-plot again. PARKED, 'A'
    frames the window exactly (Y keeps autoranging) and that becomes the chart's
    view; a linked sibling's set_x_autorange does the same. LIVE: plain autorange."""
    st, tc, panels, reads, resolver, cf = _view_rig(n_panels=2)
    a, b = panels
    _navigate(tc, panels, cf, reads, resolver, BASE + 10_000, BASE + 13_600)
    for p in panels:
        p.plot.getViewBox().setXRange(BASE + 11_000, BASE + 11_200, padding=0)
    cf.on_chart_zoom(a, BASE + 11_000, BASE + 11_200)
    _deliver_all(reads, resolver, since=0)
    a._pi.autoBtn.clicked.emit(None)                     # the user clicks 'A' on chart A
    b.set_x_autorange()                                  # the X-link: a linked sibling
    for p in panels:
        vb = p._pi.vb
        assert vb.viewRange()[0] == pytest.approx([BASE + 10_000, BASE + 13_600], abs=1e-6)
        assert not vb.autoRangeEnabled()[0] and vb.autoRangeEnabled()[1]
        x = np.asarray(p._buf["dev/a"].x)
        assert x[0] < BASE + 10_000 and x[-1] > BASE + 13_600   # drawn edge to edge
    assert cf._view[id(a)] == (BASE + 10_000, BASE + 13_600)
    tc.follow_now()
    for p in panels:
        p.clear_history()
    cf.reconcile(force=True)
    a.plot.getViewBox().setXRange(BASE + 29_000, BASE + 29_500, padding=0)
    a._pi.autoBtn.clicked.emit(None)                     # LIVE: the plain autorange
    assert a._pi.vb.autoRangeEnabled()[0]


# -- §22 phase C: the sliding window's trim through the owner (C1) ---------------------

@pytest.mark.ui
def test_the_live_trim_keeps_the_history_of_a_held_view(qapp):
    """Phase C (C1): the live and play ticks trim through ChartFeed.trim_live, the
    curve buffers' one writer (I-6). A chart following on autorange trims at the
    window start as before; a chart whose X the user holds keeps one view width left
    of its view (min(t0, view left - view width)) and drops what lies before that;
    a panel that is not a chart (a waterfall's scans) trims at the window start. The
    old Dashboard.trim_live cut every chart at the window start on every 500 ms
    tick, so a LIVE zoom into the past popped out on each tick (I-12)."""
    st, tc, (panel,), reads, resolver, cf = _view_rig()
    trims = []
    other = types.SimpleNamespace(trim_to=trims.append)  # a waterfall-like panel
    cf._panels = lambda: [panel, other]
    t0 = BASE + 27_000.0
    assert panel._pi.vb.autoRangeEnabled()[0]            # following: X autoranges
    cf.trim_live(t0)
    assert np.asarray(panel._buf["dev/a"].x)[0] >= t0    # slid as before
    assert trims == [t0]
    vb = panel._pi.vb
    for lo, hi in ((BASE + 10_000, BASE + 11_000), (BASE + 20_000, BASE + 21_000)):
        vb.setXRange(lo, hi, padding=0)                  # the user pans into the past
        n0 = len(reads.pending)
        cf.on_chart_zoom(panel, lo, hi)
        _deliver_all(reads, resolver, since=n0)
    assert _in(panel, "dev/a", 10_000, 11_000) > 100     # both stretches drawn
    assert panel.held_x_range() == (BASE + 20_000, BASE + 21_000)
    cf.trim_live(t0 + 100)
    assert _in(panel, "dev/a", 20_000, 21_000) > 100     # the held view keeps its data
    x = np.asarray(panel._buf["dev/a"].x)
    assert x[0] >= BASE + 19_000                         # ...one view width left of it
    assert _in(panel, "dev/a", 10_000, 11_000) == 0
    assert trims == [t0, t0 + 100]                       # the waterfall at t0 still
    panel._pi.autoBtn.clicked.emit(None)                 # 'A': X follows again (LIVE)
    assert panel.held_x_range() is None
    cf.trim_live(t0 + 200)
    assert np.asarray(panel._buf["dev/a"].x)[0] >= t0 + 200


# -- §22 phase C: a gesture re-queries only the charts it moved (C2) -------------------

@pytest.mark.parametrize("live", [False, True])
def test_a_zoom_re_queries_only_the_charts_it_moved(live):
    """Phase C (C2): a settled pan/zoom re-queries the chart the user moved and, with
    View ▸ Link time axes on (Dashboard._chart_zoomed passes `linked`), the siblings
    the X-link moved with it. Unlinked, a sibling is not re-queried: re-querying every
    chart wrote one chart's range into the others' wanted view (I-13) and spent N
    reads per gesture through the two read workers. LIVE and PARKED alike."""
    from ferrodac.ui.workspace import Dashboard
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source("dev/a", name="a")
    t = BASE + np.arange(3000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e0")
    st.finalize_rollups("dev/a")
    tc = TimeContext(width=100.0, now_fn=lambda: BASE + 300)
    a, b = _FakePanel(), _FakePanel()
    reads = _FakeReads()
    cf = ChartFeed(panels=lambda: [a, b], resolver=lambda: Resolver([st]),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=lambda: _FakeReplay())
    if not live:
        tc.park(BASE + 150)
        cf.reconcile(force=True)
    view_b = cf._view.get(id(b))
    for linked, moved, lo in ((False, [a], 100), (True, [a, b], 120)):
        for _s, q0, q1, mp, deliver in reads.pending:   # the last gesture's reads land
            deliver(Resolver([st]).query("dev/a", q0, q1, mp))
        reads.pending.clear()
        dash = types.SimpleNamespace(on_chart_zoom=cf.on_chart_zoom, x_link_enabled=linked)
        Dashboard._chart_zoomed(dash, a, BASE + lo, BASE + lo + 10)
        assert len(reads.pending) == len(moved)          # one stored curve per chart
        assert cf._view[id(a)] == (BASE + lo, BASE + lo + 10)
        if not linked:
            assert cf._view.get(id(b)) == view_b         # the unmoved chart's spec
    assert cf._view[id(b)] == (BASE + 120, BASE + 130)
