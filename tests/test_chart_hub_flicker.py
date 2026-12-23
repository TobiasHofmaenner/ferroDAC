"""Chart flicker after a Timeline load from the hub: frame-by-frame reproductions
(v1.4.0 field report, 2026-12-15).

The report: after loading a past window from the hub through the Timeline and then
dragging / zooming a dashboard chart, curves "pop in and out of existence", and a
shown data chunk does not reach the left edge of the plot, so the data seems to
start there although the hub holds earlier data.

Companions: tests/test_chart_flicker_writepaths.py (each write path, reads
delivered by hand) and tests/test_chart_window_edges.py. This file replays whole user sessions on a simulated 60 Hz frame clock and
drives the REAL pieces end to end:

- a real ``ChartPanel`` (pyqtgraph, clipToView + peak autoDownsample, log Y),
  shown offscreen at a dashboard-tile size,
- the real ``ChartFeed`` (the single curve-buffer writer, DESIGN §22),
- the real ``Resolver`` over an empty local store + RAM ring, the real
  ``PrefetchCache``, and the real ``HubReadTier`` (only its gRPC stub is faked,
  backed by a real ``ZarrStore`` holding the hub's complete copy — the hub's Query
  servicer is ``store.query``, server/hub/service.py),
- the real ``PlaybackPrefetcher`` (its passes stepped on a worker thread),
- the real app glue ``MainWindow._replay_reset`` / ``_on_prefetch_filled`` /
  ``_flush_prefetch_redraw`` / ``_chart_coverage``, bound to a stand-in ``self``.

Simulated time: ReadService results land a fixed number of frames after submit
(computed at submit, on a worker thread, as the pool does — HubReadTier.coverage
blocks for a fresh answer only off the main thread), with ReadService's key
supersession; Qt single-shot timers (the 150 ms zoom debounce, the 150 ms
prefetch-redraw coalesce) fire after the equivalent number of frames; gestures are
the exact ViewBox calls a wheel notch (scaleBy about the cursor, X only — ``wheel_xy``
drives the chart view box's real wheelEvent, which zooms time only since the
chart-wheel change; pyqtgraph's zooms X and Y), a drag (``drag`` drives the view
box's real mouseDragEvent: translateBy) and a rubber band (setRange) make, each
followed by ``sigRangeChangedManually``. After every frame the harness records, per curve,
what pyqtgraph PAINTS (``PlotDataItem.getData()``: after the log map, clipToView
and peak downsampling): points in view, the drawn x extent, the fraction of the
view width the drawn polyline spans, and the curve buffer's extent.

Each test asserts what the user expects; a broken precondition raises
``_Unexpected`` instead, which is a real failure. The ones still failing are
``xfail(strict=True, raises=AssertionError)`` with the mechanism as their reason
(the left edge: DESIGN §22 phase B); the R_* reasons of the fixed ones are kept as
the record of what each one caught. Set FLICKER_LOG=<dir> to dump the per-frame
logs.
"""

from __future__ import annotations

import heapq
import math
import os
import tempfile
import threading
import types

import numpy as np
import pytest

pytest.importorskip("grpc")

BASE = 1_700_000_000.0              # absolute epoch seconds (charts use a DateAxis)
HOUR = 3600.0
HUB_T0, HUB_T1 = BASE, BASE + 12 * HOUR      # the hub's complete copy: 12 h @ 1 Hz
NOW = BASE + 13 * HOUR
W0, W1 = BASE + 2 * HOUR, BASE + 10 * HOUR   # the window the Timeline loads (8 h)
KEYS = ("lab/p1", "lab/p2")
FRAME_MS = 1000.0 / 60.0
HUB_LATENCY = 12                    # frames a hub-touching window query takes (~200 ms)
LOCAL_LATENCY = 3                   # frames a local-only one takes (~50 ms)
PASS_EVERY = 15                     # prefetcher heartbeat: 0.25 s


def _signal(key, t):
    """Pressure-like, strictly positive (log axis), with structure at several scales."""
    ph = 0.0 if key.endswith("1") else 1.3
    return 1e-6 * (3.0 + np.sin(2 * np.pi * (t - BASE) / 1800.0 + ph)
                   + 0.4 * np.sin(2 * np.pi * (t - BASE) / 47.0 + ph))


def _pumpdown(key, t):
    """A pump-down, the trend a vacuum chart shows (``_Rig(signal=)``): the chamber
    (p1) falls about five decades over the 12 h, the foreline (p2) settles one to
    two decades above it; a 2 % ripple. Unlike ``_signal`` (which fills its Y range
    in any stretch), a zoom into a short stretch of it holds a narrow Y band."""
    s = t - BASE
    if key.endswith("1"):
        p = 1e-7 + 1e-2 * np.exp(-s / (1.5 * HOUR))
    else:
        p = 5e-3 + 0.5 * np.exp(-s / HOUR)
    return p * (1.0 + 0.02 * np.sin(2 * np.pi * s / 47.0))


# -- simulated time ---------------------------------------------------------------

class _Frames:
    """A frame clock: callbacks scheduled N frames ahead, run in order at their frame."""

    def __init__(self):
        self.n = 0
        self._q: list = []
        self._seq = 0

    def after(self, frames, fn) -> None:
        self._seq += 1
        heapq.heappush(self._q, (self.n + max(0, int(frames)), self._seq, fn))

    def ms(self, ms) -> int:
        return max(1, math.ceil(ms / FRAME_MS))

    def run_due(self) -> None:
        while self._q and self._q[0][0] <= self.n:
            _, _, fn = heapq.heappop(self._q)
            fn()


class _FrameTimer:
    """Single-shot QTimer stand-in on the frame clock (restart semantics kept)."""

    def __init__(self, frames, interval_ms, fn):
        self._frames, self._n, self._fn = frames, frames.ms(interval_ms), fn
        self._gen = 0
        self._active = False

    def start(self, *_a) -> None:
        self._gen += 1
        self._active = True
        g = self._gen
        self._frames.after(self._n, lambda: self._fire(g))

    def _fire(self, g) -> None:
        if g == self._gen and self._active:
            self._active = False
            self._fn()

    def stop(self) -> None:
        self._gen += 1
        self._active = False

    def isActive(self) -> bool:                       # noqa: N802 — QTimer API
        return self._active


def _qtimer_shim(frames):
    """`QTimer` as app.py uses it on the frame clock: QTimer.singleShot(ms, fn), or
    singleShot(ms, context, fn), which Qt drops once the context object is gone
    (the window's deferred calls, 2026-12-22)."""
    import shiboken6

    class _QTimer:
        @staticmethod
        def singleShot(ms, *args):                    # noqa: N802 — QTimer API
            if len(args) == 1:
                frames.after(frames.ms(ms), args[0])
                return
            context, fn = args

            def fire():
                if shiboken6.isValid(context):
                    fn()
            frames.after(frames.ms(ms), fire)
    return _QTimer


def _on_worker(fn):
    """Run fn on a worker thread and wait: HubReadTier.coverage blocks for a fresh
    answer only OFF the main thread — exactly as on the ReadService / prefetch pools."""
    box: dict = {}

    def run():
        try:
            box["res"] = fn()
        except Exception as exc:                      # noqa: BLE001 — handed back
            box["exc"] = exc
    th = threading.Thread(target=run)
    th.start()
    th.join()
    return box


# -- the hub -----------------------------------------------------------------------

class _HubTimeout(Exception):
    """What a grpc DEADLINE_EXCEEDED looks like to HubReadTier (it catches anything)."""


class _HubStub:
    """The hub's Store service over a real ZarrStore (the hub's Query servicer is
    ``store.query`` — server/hub/service.py). ``fail_next(n)`` makes the next n
    Query RPCs time out (a 4 s deadline under load); ``fail_coverage`` = n makes
    the next n GetCoverage RPCs time out; ``down`` = True makes every RPC time out
    (a hub gone, until it is set False)."""

    def __init__(self, store, keys):
        self.store, self.keys = store, keys
        self.queries = 0
        self.raw_reads = 0
        self.coverage_calls = 0
        self.fail_queries: set = set()
        self.failed = 0
        self.fail_coverage = 0
        self.coverage_failed = 0
        self.down = False

    def _gone(self, what):
        if self.down:
            raise _HubTimeout(f"DEADLINE_EXCEEDED ({what}: the hub is down)")

    def fail_next(self, n) -> None:
        self.fail_queries |= set(range(self.queries + 1, self.queries + 1 + n))

    def GetCoverage(self, req, timeout=None):        # noqa: N802 — gRPC stub API
        self.coverage_calls += 1
        self._gone("GetCoverage")
        if self.fail_coverage > 0:
            self.fail_coverage -= 1
            self.coverage_failed += 1
            raise _HubTimeout(f"DEADLINE_EXCEEDED (GetCoverage {req.source})")
        ivs = self.store.coverage(req.source) if req.source in self.keys else []
        return types.SimpleNamespace(
            intervals=[types.SimpleNamespace(t0=a, t1=b) for a, b in ivs])

    def Query(self, req, timeout=None):              # noqa: N802
        self.queries += 1
        self._gone("Query")
        if self.queries in self.fail_queries:
            self.failed += 1
            raise _HubTimeout(f"DEADLINE_EXCEEDED (query #{self.queries})")
        x, y = self.store.query(req.source, req.t0, req.t1, req.max_points or 2000)
        return types.SimpleNamespace(x=x, y=y)

    def ReadRaw(self, req, timeout=None):            # noqa: N802
        self.raw_reads += 1
        self._gone("ReadRaw")
        t, v = self.store.read_raw(req.source, req.t0, req.t1)
        return types.SimpleNamespace(t=t, v=v, total_values=len(t))

    def ListSources(self, req, timeout=None):        # noqa: N802
        return types.SimpleNamespace(sources=[
            types.SimpleNamespace(key=k, name=k, unit="mbar", dtype="scalar")
            for k in self.keys])


def _hub_tier(stub):
    from ferrodac.net.readtier import HubReadTier
    t = HubReadTier.__new__(HubReadTier)              # no channel: the stub is faked
    t.stub = stub
    t.token = ""
    t.timeout = 4.0
    t.bulk_timeout = 30.0
    t.page_values = 500_000
    t._dtypes = None
    t._cov_ttl = 3.0
    t._cov_cache = {}
    t._cov_inflight = set()
    t._cov_lock = threading.Lock()
    t._reads = None
    return t


# -- ReadService on the frame clock -------------------------------------------------

class _FrameReads:
    """ReadService's contract (asyncread.py): supersession by key (a newer same-key
    request cancels the older ticket, whose result is then never delivered), work
    run on a worker, the result marshalled to the GUI thread later. Here 'later' is
    a number of frames: HUB_LATENCY per hub round trip the work made (a Query or a
    ReadRaw, or a GetCoverage: the completeness check's map job asks one per curve,
    one after another), LOCAL_LATENCY if it reached no hub RPC."""

    def __init__(self, resolver, frames, stub):
        from ferrodac.store.asyncread import Ticket
        self._Ticket = Ticket
        self.resolver, self.frames, self.stub = resolver, frames, stub
        self._pending: dict = {}
        self.log: list = []                # (frame, request, key, latency)
        self.superseded: list = []         # (frame, key, request) cancelled before delivery
        #                                    (the frame is the superseding submit's)
        self.delivered: list = []          # (frame, key, request)

    def _submit(self, fn, key, on_result, on_error, what):
        ticket = self._Ticket()
        old = self._pending.get(key)
        if old is not None and not old[0].cancelled:
            old[0].cancel()
            self.superseded.append((self.frames.n, key, old[1]))
        self._pending[key] = (ticket, what)
        st = self.stub
        q0, r0, c0 = st.queries, st.raw_reads, st.coverage_calls
        box = _on_worker(fn)
        rpcs = max(st.queries - q0 + st.raw_reads - r0, st.coverage_calls - c0)
        lat = HUB_LATENCY * rpcs if rpcs else LOCAL_LATENCY
        self.log.append((self.frames.n, what, key, lat))

        def deliver():
            if self._pending.get(key, (None,))[0] is ticket:
                del self._pending[key]
            if ticket.cancelled:
                return
            self.delivered.append((self.frames.n, key, what))
            if "exc" in box:
                if on_error is not None:
                    on_error(box["exc"])
            elif on_result is not None:
                on_result(box["res"])
        self.frames.after(lat, deliver)
        return ticket

    def query(self, series, t0, t1, max_points=2000, *, key=None,
              on_result=None, on_error=None):
        return self._submit(lambda: self.resolver.query(series, t0, t1, max_points),
                            key or ("query", series), on_result, on_error,
                            ("query", series, t0, t1, max_points))

    def query_display(self, series, t0, t1, max_points=2000, *, key=None,
                      on_result=None, on_error=None, bracket=False):
        """The chart display read (ReadService.query_display → Resolver.query_display,
        DESIGN §22 I-14/I-15): logged as a "query" like the plain read."""
        return self._submit(
            lambda: self.resolver.query_display(series, t0, t1, max_points,
                                                bracket=bracket),
            key or ("query_display", series), on_result, on_error,
            ("query", series, t0, t1, max_points))

    def call(self, fn, *, key, on_result=None, on_error=None):
        return self._submit(fn, key, on_result, on_error, ("call",))

    def coverage_many(self, series_list, *, ttl=2.0, key="coverage-many",
                      on_result=None):
        series_list = list(series_list)
        return self._submit(lambda: {s: self.resolver.coverage(s) for s in series_list},
                            key, on_result, None, ("coverage", tuple(series_list)))

    def invalidate(self, series=None) -> None:
        pass


# -- the rig ----------------------------------------------------------------------

class _Rig:
    """The viewer app's chart data plane, wired as app.py wires it."""

    def __init__(self, monkeypatch, *, pass_every=PASS_EVERY, signal=None, hole=None):
        from ferrodac.core.history import HistoryBuffer
        from ferrodac.store import (PlaybackPrefetcher, PrefetchCache, RamTier,
                                    Resolver, TimeContext, ZarrStore)
        from ferrodac.ui import app as app_mod
        from ferrodac.ui.chartfeed import ChartFeed
        from ferrodac.ui.panels import ChartPanel
        from qtpy.QtWidgets import QApplication

        self.qapp = QApplication.instance()
        self.frames = _Frames()
        monkeypatch.setattr(app_mod, "QTimer", _qtimer_shim(self.frames))
        # the chart retries run on the frame clock, HubReadTier's re-ask floor for a
        # failed coverage on the wall clock (a whole rig run takes well under a second
        # of it): no floor here, it is pinned in test_display_read.py
        from ferrodac.net import readtier
        monkeypatch.setattr(readtier, "_FAILED_RECHECK", 0.0)
        mw = app_mod.MainWindow

        # the hub's complete copy (1 Hz, 12 h, two sources)
        hub_store = ZarrStore(os.path.join(tempfile.mkdtemp(), "hub"))
        t = HUB_T0 + np.arange(int(HUB_T1 - HUB_T0) + 1, dtype="f8")
        if hole is not None:                           # the hub has not received it yet
            t = t[(t < hole[0]) | (t > hole[1])]
        for k in KEYS:
            hub_store.add_source(k, name=k, unit="mbar")
            hub_store.append(k, t, (signal or _signal)(k, t), epoch="e0")
            hub_store.finalize_rollups(k)
        self.stub = _HubStub(hub_store, KEYS)
        self.hub = _hub_tier(self.stub)

        # the viewer: an empty local store + RAM ring, the prefetch cache, the hub
        local = ZarrStore(os.path.join(tempfile.mkdtemp(), "local"))
        self.resolver = Resolver([RamTier(HistoryBuffer()), local])
        self.cache = PrefetchCache()
        self.resolver.set_prefetch(self.cache)
        self.resolver.set_remote(self.hub)
        self.reads = _FrameReads(self.resolver, self.frames, self.stub)

        self.tc = TimeContext(width=600.0, now_fn=lambda: NOW)
        self.tc.grow = True                            # app.py: GROW anchored at launch
        self.tc.anchor = self.tc.head

        # the chart: a real ChartPanel, sized like a dashboard tile
        p = ChartPanel()
        for k in KEYS:
            p.add_source(k, types.SimpleNamespace(unit="mbar", name=k, label=k))
        p.resize(800, 400)
        p.show()
        # the 150 ms zoom throttle on the frame clock (the signal's lambda looks the
        # attribute up at emit time, so the swap is honoured)
        p._zoom_timer = _FrameTimer(self.frames, 150, p._zoom_tick)
        p._marker_win_timer = _FrameTimer(self.frames, 150, p._sync_markers)
        self.panel = p
        self.panels = [p]
        self.qapp.processEvents()

        replay = types.SimpleNamespace(
            playback=types.SimpleNamespace(_is_trace=lambda k: False))
        # as app.py builds it, the retry single-shot (QTimer.singleShot) on the frame clock
        self.feed = ChartFeed(panels=lambda: list(self.panels),
                              resolver=lambda: self.resolver,
                              reads=lambda: self.reads, time_context=lambda: self.tc,
                              replay=lambda: replay,
                              later=lambda ms, fn: self.frames.after(self.frames.ms(ms), fn))
        self.feed._is_derived = lambda k: False       # what attach() wires in the app

        # the app glue, REAL MainWindow methods bound to a stand-in self
        app = types.SimpleNamespace()
        app.dashboard = types.SimpleNamespace(panels=lambda: list(self.panels),
                                              set_time_window=lambda a, b: None)
        app._coverage_cache, app._coverage_stale = {}, {}
        app.time_context, app.chart_feed = self.tc, self.feed
        app.resolver, app.reads = self.resolver, self.reads
        app._timeline_win = None
        app._prefetch_redraw_pending = False
        app._flush_prefetch_redraw = lambda: mw._flush_prefetch_redraw(app)
        app._on_prefetch_filled = lambda: mw._on_prefetch_filled(app)
        app._replay_reset = lambda: mw._replay_reset(app)
        app._chart_coverage = lambda key: mw._chart_coverage(app, key)
        self.app = app
        p.set_gap_provider(app._chart_coverage)       # dashboard.set_gap_provider
        # Dashboard wiring (workspace.py:612-613): a settled manual gesture →
        # ChartFeed.on_chart_zoom (app.py:339)
        p.on_zoom = lambda a, b, p=p: self.feed.on_chart_zoom(p, a, b)

        # as app.py wires it: the backfill follows the charts' base spans and reads
        # the routed sources (both keys are on the chart)
        self.prefetcher = PlaybackPrefetcher(
            resolver=self.resolver, hub=self.hub, cache=self.cache, tc=self.tc,
            sources_fn=lambda: list(KEYS), deliver=lambda fn: self.frames.after(1, fn),
            on_filled=app._on_prefetch_filled, now_fn=lambda: NOW,
            spans_fn=lambda: self.feed.prefetch_spans,
            span_sources_fn=lambda: self.feed.prefetch_keys,
            display_sources_fn=lambda: list(KEYS))
        app._prefetcher = self.prefetcher             # _flush_prefetch_redraw drains its fills
        self.prefetch_on = False
        self.prefetch_passes = 0
        self.pass_every = pass_every
        self.log: list = []
        self.events: list = []
        # per curve: has its line been drawn in the view since the last navigation?
        # (the loading band stands in for a line only before that: _shown)
        self._drawn_since_nav: dict = {}

    # -- driving ------------------------------------------------------------------
    def timeline_load(self, a=W0, b=W1, prefetch="auto"):
        """Timeline: drag the ribbon window onto [a, b] and release (TimelineWindow.
        _on_window 'move' → tc.park_window) → ReplayController.on_reset →
        MainWindow._replay_reset. With prefetch="auto" the prefetcher (started on hub
        connect) runs a pass every `pass_every` frames; "manual" leaves the passes to
        the test (prefetch_pass_now); None never runs one."""
        self.tc.park_window(a, b)
        self.app._replay_reset()
        self._drawn_since_nav.clear()                 # a navigation: a new display
        self.event("timeline load [%s, %s]" % (_hm(a), _hm(b)))
        if prefetch == "auto" and not self.prefetch_on:
            self.prefetch_on = True
            self.frames.after(2, self._prefetch_pass)

    def _prefetch_pass(self):
        if not self.prefetch_on:
            return
        self.prefetch_passes += 1
        r0 = self.stub.raw_reads
        box = _on_worker(self.prefetcher._pass)
        _require("exc" not in box, f"prefetch pass raised {box.get('exc')!r}")
        if self.stub.raw_reads != r0:
            self.event(f"prefetch pass {self.prefetch_passes}: "
                       f"{self.stub.raw_reads - r0} hub chunk reads")
        self.frames.after(self.pass_every, self._prefetch_pass)

    def prefetch_pass_now(self):
        """One PlaybackPrefetcher pass right now (on a worker): its fills post
        MainWindow._on_prefetch_filled to the GUI thread (next frame), which
        coalesces a ChartFeed.reconcile(force=True) 150 ms later."""
        r0 = self.stub.raw_reads
        box = _on_worker(self.prefetcher._pass)
        _require("exc" not in box, f"prefetch pass raised {box.get('exc')!r}")
        self.event(f"prefetch pass (manual): {self.stub.raw_reads - r0} hub chunk reads")
        return self.stub.raw_reads - r0

    def event(self, text):
        self.events.append((self.frames.n, text))

    def frame(self, k=1):
        for _ in range(k):
            self.frames.n += 1
            self.frames.run_due()
            self.qapp.processEvents()
            self.snapshot()

    def settle(self, frames=40):
        self.frame(frames)

    def wheel(self, notches, center=None):
        """One mouse-wheel notch per frame (ViewBox.wheelEvent: scaleBy about the
        cursor, then sigRangeChangedManually). notches > 0 zooms in."""
        vb = self.panel._pi.vb
        for _ in range(abs(notches)):
            (x0, x1), _ = vb.viewRange()
            c = center if center is not None else 0.5 * (x0 + x1)
            s = 1.02 ** (-120 / 8) if notches > 0 else 1.02 ** (120 / 8)
            vb._resetTarget()
            vb.scaleBy(x=s, center=(c, 0.0))          # X only: the wheel over the plot
            vb.sigRangeChangedManually.emit([True, False])
            self.event(f"wheel {'in' if notches > 0 else 'out'} → {_view_txt(vb)}")
            self.frame()

    def drag(self, frac_per_frame, frames):
        """A left-button drag over the plot, one horizontal mouse move per frame,
        through the chart view box's REAL mouseDragEvent (translateBy, then
        sigRangeChangedManually): the chart's pans time only (panels._TimeViewBox);
        pyqtgraph's pans X and Y and turns Y autorange off. frac < 0 moves the view
        toward the PAST (the data slides right)."""
        import pyqtgraph as pg
        from qtpy.QtCore import QPointF, Qt
        vb = self.panel._pi.vb
        self.event(f"drag start ({frames} frames, {frac_per_frame:+.3f} view/frame)")
        for _ in range(frames):
            (x0, x1), (y0, _y1) = vb.viewRange()
            px = vb.mapFromView(QPointF(x1, y0)).x() - vb.mapFromView(QPointF(x0, y0)).x()
            last = pg.Point(vb.boundingRect().center())   # MouseDragEvent.pos(): a Point
            pos = last + pg.Point(-frac_per_frame * px, 0.0)  # the mouse moves right
            ev = types.SimpleNamespace(
                button=lambda: Qt.MouseButton.LeftButton,
                pos=lambda pos=pos: pos, lastPos=lambda last=last: last,
                isStart=lambda: False, isFinish=lambda: False,
                accept=lambda: None, ignore=lambda: None)
            vb.mouseDragEvent(ev)
            self.frame()
        self.event(f"drag release → {_view_txt(vb)}")

    def wheel_xy(self, notches, at=None):
        """The REAL wheel over the plot (the chart view box's wheelEvent, one notch
        per frame) about the cursor: pyqtgraph's zooms X AND Y and turns Y autorange
        off at the first notch; the chart's zooms time only (panels.
        _TimeViewBox). ``at`` = the cursor in data coordinates (x, y as
        painted: log10 on a log axis); default the view's centre in X and the first
        curve's painted y there — the user puts the cursor on the feature they zoom
        into."""
        from qtpy.QtCore import QPointF
        vb = self.panel._pi.vb
        for _ in range(abs(notches)):
            if at is None:
                (x0, x1), (y0, y1) = vb.viewRange()
                cx = 0.5 * (x0 + x1)
                px, py = self.panel._curves[KEYS[0]].getData()
                px = np.asarray(px if px is not None else [], dtype="f8")
                py = np.asarray(py if py is not None else [], dtype="f8")
                ok = np.isfinite(px) & np.isfinite(py)
                cy = (float(np.interp(cx, px[ok], py[ok])) if ok.sum() > 1
                      else 0.5 * (y0 + y1))
            else:
                cx, cy = at
            pos = vb.mapFromView(QPointF(cx, cy))
            ev = types.SimpleNamespace(delta=lambda n=notches: 120 if n > 0 else -120,
                                       pos=lambda pos=pos: pos,
                                       accept=lambda: None, ignore=lambda: None)
            vb.wheelEvent(ev)
            self.event(f"wheel(xy) {'in' if notches > 0 else 'out'} → {_view_txt(vb)}")
            self.frame()

    def rubber_band(self, a, b):
        """A rubber-band zoom (ViewBox.showAxRect: setRange, then
        sigRangeChangedManually) onto [a, b]."""
        vb = self.panel._pi.vb
        vb.setXRange(a, b, padding=0)
        vb.sigRangeChangedManually.emit(vb.state["mouseEnabled"])
        self.event(f"rubber-band zoom → {_view_txt(vb)}")
        self.frame()

    def close(self):
        self.prefetch_on = False
        for p in self.panels:
            p.close()
            p.deleteLater()
        self.qapp.processEvents()

    # -- instrumentation ----------------------------------------------------------
    def snapshot(self):
        p = self.panel
        vb = p._pi.vb
        (vx0, vx1), (vy0, vy1) = vb.viewRange()
        for k in KEYS:
            x, y = p._curves[k].getData()             # what pyqtgraph paints
            x = np.asarray(x if x is not None else [], dtype="f8")
            y = np.asarray(y if y is not None else [], dtype="f8")
            fin = np.isfinite(x) & np.isfinite(y)
            inv = fin & (x >= vx0) & (x <= vx1)
            xin = x[fin]
            # the share of the view the drawn polyline spans (consecutive finite points
            # are joined, connect="finite"), clipped to the view
            span = 0.0
            if x.size > 1:
                seg = fin[:-1] & fin[1:]
                a = np.clip(x[:-1][seg], vx0, vx1)
                b = np.clip(x[1:][seg], vx0, vx1)
                span = float(np.sum(np.maximum(0.0, b - a)))
            w = max(1e-9, vx1 - vx0)
            buf = p._buf[k]
            # the loading band (DESIGN §22 I-14, ChartPanel.pending_band): the share of
            # the view it covers, and how far right of the view's left edge it reaches
            # without a break
            band = sorted((a, b) for a, b, _st in p.pending_band())
            cover = sum(max(0.0, min(b, vx1) - max(a, vx0)) for a, b in band) / w
            lead = vx0
            for a, b in band:
                if a <= lead and b > lead:
                    lead = b
            drawn_before = self._drawn_since_nav.get(k, False)
            self._drawn_since_nav[k] = drawn_before or span > 0.0
            self.log.append(dict(
                f=self.frames.n, key=k, vx0=vx0, vx1=vx1,
                n_view=int(inv.sum()), frac=span / w,
                truth=max(0.0, min(vx1, HUB_T1) - max(vx0, HUB_T0)) / w,
                x_first=float(xin.min()) if xin.size else math.nan,
                x_last=float(xin.max()) if xin.size else math.nan,
                buf_n=len(buf),
                buf_x0=float(buf.x[0]) if len(buf) else math.nan,
                buf_x1=float(buf.x[-1]) if len(buf) else math.nan,
                y_in=int((inv & (y >= vy0) & (y <= vy1)).sum()),
                band=cover, band_lead=lead, band_ok=not drawn_before))

    def rows(self, key=KEYS[0]):
        return [r for r in self.log if r["key"] == key]

    def dump(self, name):
        out = os.environ.get("FLICKER_LOG")
        if not out:
            return
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, name + ".log"), "w") as fh:
            fh.write(_render(self))


def _hm(t):
    """Hours since BASE ('--' for NaN)."""
    return f"+{(t - BASE) / HOUR:05.2f}h" if t == t else "   --  "


def _view_txt(vb):
    (a, b), _ = vb.viewRange()
    return f"view [{_hm(a)}, {_hm(b)}]"


def _render(rig) -> str:
    ev: dict = {}
    for f, text in rig.events:
        ev.setdefault(f, []).append(text)
    lines = ["frame | key       | view               | n_view  frac truth |"
             " drawn x            | buffer n [x0, x1]          | y_in"]
    for r in rig.log:
        if r["key"] == KEYS[0]:
            for text in ev.pop(r["f"], []):
                lines.append(f"{r['f']:5d} | >>> {text}")
        lines.append(
            f"{r['f']:5d} | {r['key']:9s} | [{_hm(r['vx0'])},{_hm(r['vx1'])}] |"
            f" {r['n_view']:6d} {r['frac']:5.2f} {r['truth']:5.2f} |"
            f" [{_hm(r['x_first'])},{_hm(r['x_last'])}] |"
            f" {r['buf_n']:5d} [{_hm(r['buf_x0'])},{_hm(r['buf_x1'])}] |"
            f" {r['y_in']:5d}")
    return "\n".join(lines) + "\n"


def _shown(r):
    """The share of the view the chart SHOWS: the drawn polyline, plus what its
    loading band covers — there the chart says the data is coming (DESIGN §22 I-14),
    it does not claim there is none. The band counts ONLY until the line was first
    drawn in the view after the navigation (``band_ok``): from then on a band must
    never stand in for a line that was drawn and went missing (I-12, "never less")."""
    band = r.get("band", 0.0) if r.get("band_ok", True) else 0.0
    return min(1.0, r["frac"] + band)


def _pops(rows, drop=0.5, recover=0.9):
    """POP-OUT events: frames where the shown share of the view (_shown) falls below
    `drop` × the share the tiers hold, coming from a frame at ≥ `recover` ×, and a
    LATER frame is back at ≥ `recover` ×. [(frame_lost, frame_back, frac_before,
    frac_min)]."""
    out = []
    i = 1
    while i < len(rows):
        prev, cur = rows[i - 1], rows[i]
        if (cur["truth"] > 0 and _shown(prev) >= recover * prev["truth"]
                and _shown(cur) < drop * cur["truth"]):
            j, low = i, _shown(cur)
            while j < len(rows) and _shown(rows[j]) < recover * rows[j]["truth"]:
                low = min(low, _shown(rows[j]))
                j += 1
            if j < len(rows):
                out.append((cur["f"], rows[j]["f"], round(_shown(prev), 3), round(low, 3)))
            i = j
        i += 1
    return out


def _left_gaps(rows, tol=0.01):
    """LEFT-EDGE gaps: frames where a tier holds data before the view's left edge
    yet the drawn curve starts more than `tol` of the view width after it, and the
    chart's loading band does not cover that stretch either (there the chart says
    "loading", it does not look as if the data started later — the report).
    [(frame, gap as a share of the view width)]."""
    out = []
    for r in rows:
        w = r["vx1"] - r["vx0"]
        if HUB_T0 < r["vx0"] < HUB_T1 and not (r["x_first"] <= r["vx0"] + tol * w):
            first = r["x_first"] if r["x_first"] == r["x_first"] else r["vx1"]
            if r.get("band_lead", r["vx0"]) >= min(first, r["vx1"]) - tol * w:
                continue                         # the gap is marked "loading"
            out.append((r["f"], (r["x_first"] - r["vx0"]) / w
                        if r["x_first"] == r["x_first"] else 1.0))
    return out


def _unprompted_drops(rows, ratio=4.0, frac_drop=0.2):
    """Frames where the VIEW DID NOT MOVE since the previous frame (no gesture) and
    yet the painted curve lost ≥ `ratio`× of its in-view points, or ≥ `frac_drop` of
    the view width it spanned, or vanished. [(frame, n_before, n_after, frac_before,
    frac_after)]."""
    out = []
    for prev, cur in zip(rows, rows[1:], strict=False):
        w = max(1e-9, cur["vx1"] - cur["vx0"])
        still = (abs(cur["vx0"] - prev["vx0"]) < 1e-6 * w
                 and abs(cur["vx1"] - prev["vx1"]) < 1e-6 * w)
        if not still or prev["n_view"] == 0:
            continue
        if (cur["n_view"] * ratio <= prev["n_view"]
                or cur["frac"] <= prev["frac"] - frac_drop
                or (cur["n_view"] == 0 and cur["truth"] > 0)):
            out.append((cur["f"], prev["n_view"], cur["n_view"],
                        round(prev["frac"], 3), round(cur["frac"], 3)))
    return out


class _Unexpected(RuntimeError):
    """A precondition of a reproduction did not hold — a real failure, never the
    expected one (every xfail below is raises=AssertionError)."""


def _require(cond, msg):
    if not cond:
        raise _Unexpected(msg)


def _excerpt(rig, f0, f1, key=KEYS[0]) -> str:
    """The rendered frame log between frames f0..f1 (for assertion messages)."""
    keep = [ln for ln in _render(rig).splitlines()[1:]
            if f0 <= int(ln.split("|")[0]) <= f1 and (">>>" in ln or key in ln)]
    return "\n".join(keep)


def _view_still(rows):
    return all(abs(r["vx0"] - rows[0]["vx0"]) < 1e-6 and abs(r["vx1"] - rows[0]["vx1"]) < 1e-6
               for r in rows)


@pytest.fixture
def rig(qapp, monkeypatch):
    made = []

    def make(**kw):
        r = _Rig(monkeypatch, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


# -- the reproductions --------------------------------------------------------------

R_LOAD_EDGE = (
    "LEFT-EDGE gap right after a Timeline load: ChartFeed._draw_windows "
    "(chartfeed.py:485-511) queries exactly tc.window=[W0,W1] and _clip cuts at t1, "
    "then ChartPanel.clear_history (panels.py:1705) re-enables pyqtgraph autorange, "
    "which pads the view ~3.5% (ViewBox.suggestPadding) beyond the data. The view's "
    "left edge is ~W0-0.28h, the curve starts at W0, though the hub holds the "
    "data before W0: nothing ever queries [view left, W0].")


@pytest.mark.ui
# Was a strict xfail (R_LOAD_EDGE); fixed: a navigation frames the chart on exactly
# the window and its base reaches past both edges (§22 I-15).
def test_timeline_load_draws_the_curve_to_the_left_edge(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch=None)
    r.settle(40)
    r.dump("load_left_edge")
    last = r.rows()[-1]
    _require(last["n_view"] > 1000, "the loaded window was not drawn")
    _require(last["vx0"] > HUB_T0, "the view does not start inside the hub's data")
    gap = (last["x_first"] - last["vx0"]) / (last["vx1"] - last["vx0"])
    assert gap <= 0.01, (
        f"curve starts {gap:.1%} of the view after its left edge "
        f"(view {_hm(last['vx0'])}, first drawn x {_hm(last['x_first'])}, hub data from "
        f"{_hm(HUB_T0)})\n" + _excerpt(r, 15, 20))


R_DETAIL_POP = (
    "DETAIL POP with no user gesture: a prefetch fill (PlaybackPrefetcher phase-2 "
    "backfill) → MainWindow._on_prefetch_filled → _flush_prefetch_redraw "
    "(app.py:1182-1207) → ChartFeed.reconcile(force=True) → _draw_windows re-queries "
    "every owned curve over the WHOLE parked window and set_window_curve replaces the "
    "zoom re-query's detail with it (chartfeed.py:466-511, 542-553): the settled "
    "zoomed view drops from ~2900 to ~180 painted points.")


@pytest.mark.ui
# Was a strict xfail (R_DETAIL_POP); fixed:
# a fill is not navigation: ChartFeed.refresh() leaves a drawn curve alone (§22 I-13).
def test_prefetch_fill_does_not_coarsen_a_settled_zoom(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch="manual")
    r.settle(40)
    r.wheel(+8)                                  # zoom 10x into the middle
    r.settle(40)                                 # debounce + zoom re-query landed
    zoomed = r.rows()[-1]
    _require(zoomed["n_view"] > 1000, f"zoom re-query did not land: {zoomed}")
    f_fill = r.frames.n
    _require(r.prefetch_pass_now() > 0, "the prefetcher had nothing to fill")
    r.settle(40)
    r.dump("prefetch_detail_pop")
    after = [x for x in r.rows() if x["f"] > f_fill]
    _require(_view_still(after), "the view moved")
    worst = min(after, key=lambda x: x["n_view"])
    assert worst["n_view"] >= 0.5 * zoomed["n_view"], (
        f"view unchanged, painted points {zoomed['n_view']} → {worst['n_view']} at frame "
        f"{worst['f']} after a prefetch fill (drops: {_unprompted_drops(r.rows())})\n"
        + _excerpt(r, f_fill - 1, worst["f"] + 1))


R_VANISH = (
    "POP-OUT with no user gesture: the user pans/zooms to a stretch BEFORE the loaded "
    "window, the zoom re-query (chartfeed.py:563-631) draws the hub's data there; the "
    "next prefetch fill's reconcile(force=True) (app.py:1182-1207) redraws the owned "
    "curve over tc.window=[W0,W1] only and REPLACES it, so the curve vanishes "
    "although the hub holds the data — it comes back only on the next gesture.")


@pytest.mark.ui
# Was a strict xfail (R_VANISH); fixed:
# a fill is not navigation: ChartFeed.refresh() leaves a drawn curve alone (§22 I-13).
def test_prefetch_fill_keeps_data_outside_the_loaded_window(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch="manual")
    r.settle(40)
    r.rubber_band(W0 - 1.5 * HOUR, W0 - 0.5 * HOUR)    # an hour before the loaded window
    r.settle(40)
    shown = r.rows()[-1]
    _require(shown["n_view"] > 1000 and shown["frac"] > 0.95,
             f"zoom re-query did not draw the pre-window data: {shown}")
    f_fill = r.frames.n
    _require(r.prefetch_pass_now() > 0, "the prefetcher had nothing to fill")
    r.settle(40)
    r.dump("prefetch_vanish")
    after = [x for x in r.rows() if x["f"] > f_fill]
    _require(_view_still(after), "the view moved")
    worst = min(after, key=lambda x: x["n_view"])
    assert worst["n_view"] > 0 and worst["frac"] > 0.9, (
        f"view unchanged, curve went from {shown['n_view']} painted points "
        f"(frac {shown['frac']:.2f}) to {worst['n_view']} (frac {worst['frac']:.2f}) at "
        f"frame {worst['f']}; the hub covers the whole view\n"
        + _excerpt(r, f_fill - 1, worst["f"] + 1))


R_SUPERSEDED = (
    "ZOOM STARVATION: the prefetch-fill reconcile(force=True) issues its full-window "
    "draw under the SAME (panel, key) request slot (ChartFeed._stamp, "
    "chartfeed.py:515-528) and ReadService key ('chart-win', id(panel), key) as the "
    "zoom re-query, so a zoom still in flight is superseded and dropped (I-11 (1)); "
    "ChartPanel._fire_zoom already stamped _last_zoom_x (panels.py:1024-1033) and "
    "nothing re-requests it — the zoomed view is left at the full-window resolution "
    "after the last fill.")


@pytest.mark.ui
# Was a strict xfail (R_SUPERSEDED); fixed: a curve's base and detail have separate
# request slots and a fill no longer redraws a drawn curve (§22 I-13). REWRITTEN for
# the fix: the repro required the zoom re-query to have been superseded (the old
# mechanism) and raised _Unexpected otherwise; it now asserts only what the user
# sees — after the last fill, the zoomed view paints at its re-query's density.
def test_zoom_requery_is_not_lost_to_a_prefetch_redraw(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch="manual")
    r.settle(40)
    r.wheel(+8)                                  # the debounce fires 9 frames later
    r.frame(1)
    _require(r.prefetch_pass_now() > 0, "the prefetcher had nothing to fill")
    r.settle(80)                                 # the last fill: nothing comes after
    r.dump("zoom_superseded")
    last = r.rows()[-1]
    mp = max(400, int(r.panel.plot.width()) * 2)
    ref = _on_worker(lambda: r.resolver.query(KEYS[0], last["vx0"], last["vx1"], mp))
    want = int(np.isfinite(ref["res"][0]).sum())
    lost = [(f, k[2]) for f, k, q in r.reads.superseded if q[0] == "query"
            and abs(q[2] - last["vx0"]) < 1.0 and abs(q[3] - last["vx1"]) < 1.0]
    _require(want > 1000, f"the zoomed view's re-query holds only {want} points")
    assert last["n_view"] >= 0.5 * want, (
        f"settled zoomed view [{_hm(last['vx0'])}, {_hm(last['vx1'])}] paints "
        f"{last['n_view']} points; its re-query would give {want}. Zoom re-queries "
        f"superseded (frame, key): {lost}\n"
        + _excerpt(r, r.frames.n - 75, r.frames.n - 50))


R_ZOOM_OUT = (
    "CHUNK GAPS on zoom-out: the zoom re-query REPLACES the whole owned curve with the "
    "visible sub-window only (ChartFeed._query_zoom_curve → set_window_curve, "
    "chartfeed.py:612-617; panels.py:1651-1688 clears the buffer). Zooming back out "
    "shows only that chunk — the rest of the view, drawn a moment before by the "
    "full-window envelope, is blank until the 150 ms debounce (panels.py:957-961) + "
    "the next re-query land.")


@pytest.mark.ui
# Was a strict xfail (R_ZOOM_OUT); fixed:
# the zoom re-query is spliced over its own span (§22 I-12).
def test_zoom_out_after_a_zoom_requery_keeps_the_curve_drawn(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch=None)
    r.settle(40)
    _require(r.rows()[-1]["frac"] > 0.9, "the loaded window was not drawn")
    r.wheel(+8)
    r.settle(40)
    _require(r.rows()[-1]["n_view"] > 1000, "zoom re-query did not land")
    f0 = r.frames.n
    r.wheel(-6)
    r.settle(40)
    r.dump("zoom_out_chunk")
    after = [x for x in r.rows() if x["f"] > f0]
    worst = min(after, key=lambda x: x["frac"] / max(1e-9, x["truth"]))
    assert worst["frac"] >= 0.9 * worst["truth"], (
        f"zooming out, the curve spans only {worst['frac']:.0%} of the view at frame "
        f"{worst['f']} (the hub covers {worst['truth']:.0%}; drawn "
        f"[{_hm(worst['x_first'])}, {_hm(worst['x_last'])}] in view "
        f"[{_hm(worst['vx0'])}, {_hm(worst['vx1'])}])\n" + _excerpt(r, f0, worst["f"] + 2))


R_DRAG = (
    "POP-OUT while dragging a zoomed chart: the curve holds only the last zoom "
    "re-query's [lo, hi] (set_window_curve replaces the whole curve, "
    "chartfeed.py:612-617) and the re-query is debounced 150 ms after the LAST "
    "move (panels.py:957-961: every sigRangeChangedManually restarts the timer), so "
    "during a drag toward the past the revealed side is blank (left-edge gap) and, "
    "past one view width, the whole curve vanishes until the drag stops + the query "
    "lands.")


@pytest.mark.ui
# Was a strict xfail (R_DRAG); fixed:
# the zoom re-query is spliced over its own span (§22 I-12).
def test_dragging_a_zoomed_chart_keeps_the_curve_drawn(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch=None)
    r.settle(40)
    r.wheel(+8)
    r.settle(40)
    _require(r.rows()[-1]["n_view"] > 1000, "zoom re-query did not land")
    f0 = r.frames.n
    r.drag(-0.04, 40)                            # 1.6 view widths toward the past
    r.settle(40)
    r.dump("drag_zoomed")
    rows = [x for x in r.rows() if x["f"] > f0]
    gaps = _left_gaps(rows)
    gone = [x["f"] for x in rows if x["n_view"] == 0 and x["truth"] > 0]
    assert not gaps and not gone, (
        f"{len(gaps)} frames with a left-edge gap (worst {max(g for _, g in gaps):.0%} "
        f"of the view), {len(gone)} frames with the curve gone entirely "
        f"(frames {gone[:1]}..{gone[-1:]}); the hub covers every frame's view\n"
        + _excerpt(r, f0, f0 + 45))


R_STALE_VIEW = (
    "POP-OUT from a re-query for a view the user already left: the drag pauses > 150 ms "
    "(the debounce fires and re-queries THAT view), then the user drags back; the "
    "stale result lands after the view came to rest and replaces the curve (ChartFeed "
    "applies the newest request per (panel, key) — I-11 (1), chartfeed.py:601-618 — "
    "with no check that it matches the current view), blanking ~30% of a view that "
    "was fully drawn the frame before, until the next debounced re-query lands.")


@pytest.mark.ui
# Was a strict xfail (R_STALE_VIEW); fixed:
# the zoom re-query is spliced over its own span (§22 I-12).
def test_a_stale_requery_does_not_blank_a_resting_view(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch=None)
    r.settle(40)
    r.wheel(+8)
    r.settle(40)
    _require(r.rows()[-1]["n_view"] > 1000, "zoom re-query did not land")
    f0 = r.frames.n
    r.drag(-0.03, 10)                           # drag toward the past...
    r.frame(9)                                  # ...pause 150 ms: re-query THIS view
    r.drag(+0.03, 10)                           # ...drag back and let go: the stale
    #                                             result lands 2 frames after release
    r.settle(40)
    r.dump("stale_requery")
    rows = [x for x in r.rows() if x["f"] > f0]
    drops = _unprompted_drops(rows, frac_drop=0.1)
    assert not drops, (
        f"view at rest, the painted curve lost part of the view: (frame, n before, n "
        f"after, frac before, frac after) {drops}\n"
        + _excerpt(r, f0 + 28, f0 + 34))


R_HUB_FAIL = (
    "POP-OUT on a failed hub read: HubReadTier.query swallows a failed/timed-out RPC "
    "and returns EMPTY arrays (readtier.py:193-202), Resolver.query serves the empty "
    "result as 'no data' (resolver.py:147-165), and ChartFeed's owned draw applies it "
    "unconditionally (chartfeed.py:612-617, panels.py:1651-1688): the curve drawn a "
    "frame earlier is erased although the hub holds the data.")


@pytest.mark.ui
# Was a strict xfail (R_HUB_FAIL); fixed:
# the display read keeps a failed hub span drawn, then retries (§22 I-14).
def test_failed_hub_read_keeps_the_previous_drawing(rig):
    r = rig()
    r.frame(5)
    r.timeline_load(prefetch=None)
    r.settle(40)
    _require(r.rows()[-1]["n_view"] > 1000, "the loaded window was not drawn")
    r.stub.fail_next(len(KEYS))                  # the zoom re-query's hub RPCs time out
    f0 = r.frames.n
    r.wheel(+4)
    r.settle(40)
    r.dump("hub_read_failed")
    _require(r.stub.failed == len(KEYS), f"{r.stub.failed} RPCs failed")
    after = [x for x in r.rows() if x["f"] > f0]
    worst = min(after, key=lambda x: x["n_view"])
    assert worst["n_view"] > 0, (
        f"curve erased at frame {worst['f']} after a hub Query timeout "
        f"(painted {after[0]['n_view']} → {worst['n_view']}; the hub covers the view)\n"
        + _excerpt(r, f0, worst["f"] + 1))


R_COVERAGE_FAIL = (
    "'NO DATA' from a failed hub COVERAGE read: the HubReadTier is built per hub "
    "connect (ui/hubclient.py:281), so its coverage cache starts cold. A GetCoverage "
    "that fails on a read worker with no earlier answer is cached as [] for the 3 s "
    "TTL (readtier.py:128-140, 'serve the last known' = nothing). Resolver._partition "
    "then finds no tier for the window (resolver.py:283-312), query() returns empty "
    "without raising, and the owned window draw paints the curve empty "
    "(chartfeed.py:542-553). Nothing retries it: the chart shows 'no data' although the "
    "hub holds the window. A raising hub Query alone does not cover this leg: the "
    "failure is on coverage, before any Query is sent.")


@pytest.mark.ui
# Was a strict xfail (R_COVERAGE_FAIL); fixed:
# an unknown hub coverage is a failed span, not 'no data', and the draw is retried (§22 I-14).
def test_failed_hub_coverage_read_is_not_drawn_as_no_data(rig):
    r = rig()
    r.frame(5)
    r.stub.fail_coverage = len(KEYS)             # the first contact per source times out
    r.timeline_load(prefetch=None)
    r.settle(40)
    r.dump("hub_coverage_failed")
    _require(r.stub.coverage_failed == len(KEYS),
             f"{r.stub.coverage_failed} GetCoverage RPCs failed")
    last = r.rows()[-1]                          # the buffer, not the view: with nothing
    #                                              drawn the view never left its default
    drawn = (last["buf_n"] > 1000 and last["buf_x0"] <= W0 + 60
             and last["buf_x1"] >= W1 - 60)
    assert drawn, (
        f"after a GetCoverage timeout the loaded window's curve holds {last['buf_n']} "
        f"points at rest (frame {last['f']}); the hub holds all of [W0, W1] and answers "
        f"Query, yet {r.stub.queries} Query RPCs were sent: the failed coverage read "
        f"was taken as 'no data here'")


R_SCENARIO = (
    "The field report end to end: Timeline load of an 8 h hub window, the prefetcher "
    "backfilling it (a fill every 1 s → reconcile(force=True)), then wheel zooms and "
    "drags. Painted curves lose detail / vanish in frames where the view did not move "
    "(prefetch redraws over the zoom), regions outside the last chunk go blank during "
    "gestures, and the left edge stays empty while the hub holds the data.")


@pytest.mark.ui
# Was a strict xfail (R_SCENARIO); fixed by §22 I-12..I-15: a fill is not navigation,
# results are spliced, a navigation frames the window and the base and detail reach
# past the view. The metric counts what the chart SHOWS: a stretch under its
# "loading" band (I-14: right after the load, before the first read lands) is not a
# gap or a pop — the chart says the data is coming, it does not claim there is none.
def test_timeline_load_then_drag_and_zoom_never_pops(rig):
    r = rig(pass_every=60)                       # one prefetch pass per second
    r.frame(5)
    r.timeline_load(prefetch="auto")
    r.settle(40)
    r.wheel(+8)
    r.settle(60)
    r.drag(-0.03, 30)
    r.settle(60)
    r.wheel(-6)
    r.settle(60)
    r.drag(-0.02, 30)                            # across W0 into the earlier hub data
    r.settle(200)
    r.dump("scenario")
    report = []
    for k in KEYS:
        rows = r.rows(k)
        report.append(dict(key=k, unprompted=_unprompted_drops(rows),
                           pops=_pops(rows), left=len(_left_gaps(rows)),
                           frames=len(rows)))
    bad = [x for x in report if x["unprompted"] or x["pops"] or x["left"]]
    assert not bad, "\n".join(
        f"{x['key']}: {len(x['unprompted'])} unprompted drops {x['unprompted'][:4]}, "
        f"{len(x['pops'])} pop-outs {x['pops'][:4]}, left-edge gap in {x['left']} of "
        f"{x['frames']} frames" for x in report)


@pytest.mark.ui
def test_drag_strokes_on_a_slow_hub_land_their_details(rig, monkeypatch):
    """Review of the fix (I-13 (1)): within a request slot the newest read cancelled
    the one in flight, and the 150 ms zoom throttle re-asks every tick of a drag, so on
    a hub slower than the throttle no detail issued during a drag ever landed — a new
    stroke even cancelled the previous stroke's last read, which the old debounce let
    land. A 400 ms hub, a 1 h window zoomed to ~6 min, 24 strokes of one plot width
    each re-grabbed after 0.25 s, past the base span: the line in view was under half
    drawn for 45 frames per curve, 144 of 174 detail reads cancelled. One detail read
    per curve is in flight now; a newer view waits for it and is sent when it lands."""
    monkeypatch.setitem(globals(), "HUB_LATENCY", 24)
    r = rig()
    r.frame(5)
    r.timeline_load(a=BASE + 7 * HOUR, b=BASE + 8 * HOUR, prefetch="auto")
    r.settle(92)
    r.wheel(+8)
    r.settle(92)
    _require(r.rows()[-1]["frac"] > 0.9, "the zoomed view was not drawn")
    f0 = r.frames.n
    for _ in range(24):
        r.drag(-0.05, 20)
        r.frame(15)
    f1 = r.frames.n
    r.settle(92)
    r.dump("slow_hub_strokes")
    _require(r.rows()[-1]["vx1"] < BASE + 6 * HOUR, "the strokes did not leave the base")
    sent = [d for d in r.reads.log if d[2][0] == "chart-zoom" and f0 < d[0] <= f1]
    landed = [d for d in r.reads.delivered if d[1][0] == "chart-zoom" and f0 < d[0] <= f1]
    cancelled = [d for d in r.reads.superseded
                 if d[1][0] == "chart-zoom" and f0 < d[0] <= f1]
    assert sent and not cancelled and len(landed) >= len(sent) - len(KEYS), (
        f"{len(cancelled)} of {len(sent)} detail reads issued during the drags were "
        f"cancelled, {len(landed)} landed during them")
    for k in KEYS:
        rows = [x for x in r.rows(k) if f0 < x["f"] <= f1 + 48]
        blank = [x["f"] for x in rows if x["frac"] < 0.5 and x["truth"] > 0]
        assert len(blank) <= 10, (
            f"{k}: the line in view under half drawn in {len(blank)} of {len(rows)} "
            f"frames of the drags (first {blank[:4]})")


@pytest.mark.ui
@pytest.mark.parametrize("prefetch", [None, "auto"])
def test_a_fast_wheel_spin_never_loses_the_drawn_line(rig, prefetch):
    """I-12 under a read in flight (review of phase B): a fast 30-notch wheel spin
    after a hub load, faster than the hub answers (200 ms latency > the 150 ms
    throttle), so the intermediate details are superseded and the view ends up
    narrower than the base's point spacing. The line drawn across the view must
    stay drawn while the last detail is on its way: an in-flight span is banded,
    never a line break (only a span a read FAILED to serve breaks the line). It
    used to vanish for 12 frames under the band, then come back."""
    r = rig(pass_every=60)
    r.frame(5)
    r.timeline_load(prefetch=prefetch)
    r.settle(40)
    _require(r.rows()[-1]["frac"] > 0.9, "the loaded window was not drawn")
    r.wheel(+30)
    r.settle(60)
    r.dump(f"fast_wheel_{prefetch}")
    for k in KEYS:
        rows = r.rows(k)
        last = rows[-1]
        _require(last["vx1"] - last["vx0"] < 10.0, "the spin did not zoom in deep")
        pops = _pops(rows)
        assert not pops, (
            f"{k}: the drawn line left the view while a detail was in flight "
            f"(frame lost, frame back, before, low): {pops[:4]}\n"
            + _excerpt(r, pops[0][0] - 2, pops[0][1] + 1, k))


@pytest.mark.ui
def test_the_real_wheel_zooms_time_and_never_loses_the_drawn_line(rig):
    """The scenario with the REAL wheel (ViewBox.wheelEvent through the chart's view
    box). Over the plot it zooms time only and Y keeps autoranging (it used to zoom
    X AND Y about the cursor and turn Y autorange off at the first notch, so a curve
    far from the cursor left the Y view: test_a_wheel_zoom_keeps_every_curve_in_the_
    y_view). The line in view never pops, the X view never shows a left-edge gap,
    and the curve under the cursor stays inside the Y view once the zoom re-query
    refined it."""
    r = rig(pass_every=60)
    r.frame(5)
    r.timeline_load(prefetch="auto")
    r.settle(40)
    r.wheel_xy(+8)
    r.settle(60)
    assert r.panel._pi.vb.autoRangeEnabled()[1], "the wheel turned Y autorange off"
    under = r.rows(KEYS[0])[-1]
    r.drag(-0.03, 30)
    r.settle(60)
    r.wheel_xy(-6)
    r.settle(60)
    r.drag(-0.02, 30)                            # across W0 into the earlier hub data
    r.settle(120)
    r.dump("scenario_real_wheel")
    report = []
    for k in KEYS:
        rows = r.rows(k)
        report.append(dict(key=k, unprompted=_unprompted_drops(rows),
                           pops=_pops(rows), left=len(_left_gaps(rows)),
                           frames=len(rows)))
    bad = [x for x in report if x["unprompted"] or x["pops"] or x["left"]]
    assert not bad, "\n".join(
        f"{x['key']}: {len(x['unprompted'])} unprompted drops {x['unprompted'][:4]}, "
        f"{len(x['pops'])} pop-outs {x['pops'][:4]}, left-edge gap in {x['left']} of "
        f"{x['frames']} frames" for x in report)
    assert under["y_in"] > 0, (
        f"after the wheel zoom the curve under the cursor has no point inside the Y "
        f"view ({under['n_view']} points in the X view)")


R_WHEEL_Y = (
    "LINE OUT OF THE Y VIEW on the REAL wheel: over the plot, ViewBox.wheelEvent zooms "
    "X AND Y about the cursor (ChartPanel leaves mouseEnabled at [True, True], and "
    "pyqtgraph's plot-area wheel mask is mouseEnabled) and turns Y autorange off at "
    "the first notch. On a trending signal (a pump-down on a log axis) a curve not "
    "under the cursor leaves the Y view within a few notches, and with the cursor "
    "between two curves both do. The zoom re-queries land, the X view holds each "
    "curve's data, yet the frozen Y range shows none of it: the whole line is gone "
    "(the field report: 'the whole line vanishes, not just dims') and nothing brings "
    "it back short of 'A' or a Y-axis gesture.")


@pytest.mark.ui
# Was a strict xfail (R_WHEEL_Y); fixed: the wheel over a chart's plot zooms time
# only and Y keeps autoranging (panels._TimeViewBox, DESIGN §22.3).
@pytest.mark.parametrize("cursor", ["on_p1", "between"])
def test_a_wheel_zoom_keeps_every_curve_in_the_y_view(rig, cursor):
    """The user wheels into a pump-down after a hub load, the cursor on the chamber
    curve or between the two curves. After every notch, and once the zoom
    re-queries landed, each curve with data in the X view must have data inside
    the Y view."""
    r = rig(pass_every=60, signal=_pumpdown)
    r.frame(5)
    r.timeline_load(prefetch="auto")
    r.settle(40)
    _require(all(r.rows(k)[-1]["y_in"] > 1000 for k in KEYS),
             "the load did not show both curves")
    vb = r.panel._pi.vb
    f0 = r.frames.n
    for _ in range(8):                           # 8 notches: ~10x into the middle
        if cursor == "between":
            (x0, x1), (y0, y1) = vb.viewRange()
            r.wheel_xy(+1, at=(0.5 * (x0 + x1), 0.5 * (y0 + y1)))
        else:
            r.wheel_xy(+1)
    r.settle(60)                                 # the zoom re-queries landed
    r.dump(f"wheel_y_{cursor}")
    bad = []
    for k in KEYS:
        rows = [x for x in r.rows(k) if x["f"] > f0]
        _require(rows[-1]["n_view"] > 1000, f"{k}: the zoom re-query did not land")
        gone = [x["f"] for x in rows if x["n_view"] > 0 and x["y_in"] == 0]
        if gone:
            bad.append(f"{k}: outside the Y view in {len(gone)} frames "
                       f"({gone[0]}..{gone[-1]}), {rows[-1]['n_view']} points in the X "
                       f"view at rest, Y autorange {vb.autoRangeEnabled()[1]}")
    assert not bad, "\n".join(bad)


R_DRAG_Y = (
    "LINE OUT OF THE Y VIEW on a DRAG: a left-drag over the plot (ViewBox."
    "mouseDragEvent, PanMode, axis=None) pans X AND Y — translateBy(x, y) sets both "
    "ranges, which turns Y autorange off and freezes Y at the tight fit the time-only "
    "wheel just produced (clipToView fits Y to the curves in the zoomed X view). "
    "Dragged into the past along a pump-down the curves climb out of the frozen Y "
    "range: the whole line is gone with its data in the X view, until 'A' (the field "
    "report: 'dragging and zooming')."
)


@pytest.mark.ui
# Was a strict xfail (R_DRAG_Y); fixed: a left/middle drag over a chart's plot pans
# time only and Y keeps autoranging (panels._TimeViewBox, DESIGN §22.3).
def test_a_drag_keeps_every_curve_in_the_y_view(rig):
    """After a hub load the user wheels into a pump-down (4 notches) and drags the
    chart 1.8 view widths into the past, through the chart view box's REAL
    mouseDragEvent. In every frame of the drag, and once the re-queries landed, each
    curve with data in the X view must have data inside the Y view."""
    r = rig(pass_every=60, signal=_pumpdown)
    r.frame(5)
    r.timeline_load(prefetch="auto")
    r.settle(40)
    _require(all(r.rows(k)[-1]["y_in"] > 1000 for k in KEYS),
             "the load did not show both curves")
    r.wheel_xy(+4)
    r.settle(60)
    vb = r.panel._pi.vb
    _require(vb.autoRangeEnabled()[1], "the wheel turned Y autorange off")
    f0 = r.frames.n
    r.drag(-0.06, 30)                            # 1.8 view widths toward the past
    r.settle(60)                                 # the drag's re-queries landed
    r.dump("drag_y")
    bad = []
    for k in KEYS:
        rows = [x for x in r.rows(k) if x["f"] > f0]
        _require(rows[-1]["n_view"] > 1000, f"{k}: the drag's re-query did not land")
        gone = [x["f"] for x in rows if x["n_view"] > 0 and x["y_in"] == 0]
        if gone:
            bad.append(f"{k}: outside the Y view in {len(gone)} of {len(rows)} frames "
                       f"({gone[0]}..{gone[-1]}), {rows[-1]['n_view']} points in the X "
                       f"view at rest, Y autorange {vb.autoRangeEnabled()[1]}")
    assert not bad, "\n".join(bad)


# -- completeness (DESIGN §22 I-16) -------------------------------------------------

def _frame_clock(r):
    """The rig's frame clock in seconds (60 frames a second): the clock ChartFeed
    stamps a settled read by and ChartCompleteness times its re-asks, backoff and
    lost jobs by (ChartFeed.clock) — the module's timers run on simulated time."""
    return r.frames.n * FRAME_MS / 1000.0


def _completeness(r, every=30):
    """The app's ChartCompleteness over the rig's feed (app.py builds it so), its
    periodic check() on the frame clock every `every` frames (the app's 500 ms live
    tick), and the feed's clock the frame clock. After every frame the rig records
    where a chart said Complete while it was not (`r.false_complete`), judged
    INDEPENDENTLY of the module: a read of the chart in flight in the rig's read
    pool, a retry due or a failed read (the feed's own word), or a stretch of the
    view where the hub holds samples the chart does not draw, or a drawn extreme no
    hub sample near it has (`_complete_problems`, from the hub's raw samples)."""
    from ferrodac.ui.chartcomplete import COMPLETE, ChartCompleteness
    r.feed.clock = lambda: _frame_clock(r)
    cc = ChartCompleteness(r.feed, resolver=lambda: r.resolver, reads=lambda: r.reads,
                           time_context=lambda: r.tc, panels=lambda: list(r.panels))

    def tick():
        cc.check()
        r.frames.after(every, tick)
    r.frames.after(every, tick)
    r.false_complete = []
    snap = r.snapshot

    def snapshot():
        snap()
        for p in r.panels:
            chk = cc.state(p)
            if chk is None or chk.state != COMPLETE:
                continue
            for k in r.feed.checked_keys(p):         # PARKED: the owned curves
                bad = []
                if any(isinstance(key, tuple) and key[0] in ("chart-win", "chart-zoom")
                       and key[1:] == (id(p), k) for key in r.reads._pending):
                    bad.append("a read in flight")
                rs = r.feed.read_state(p, k)
                if rs["due"]:
                    bad.append("a retry due")
                if rs["failed"] or rs["retrying"]:
                    bad.append("a failed read")
                bad += _complete_problems(r, p, k)
                if bad:
                    r.false_complete.append((r.frames.n, k, bad))
    r.snapshot = snapshot
    return cc


def _hub_raw(r, key):
    """The hub's raw samples of `key` (t, v) and range-min/max tables over v, read
    once per test (a test that changes the hub's data clears r._hub_raw)."""
    cache = r.__dict__.setdefault("_hub_raw", {})
    if key not in cache:
        t, v = r.stub.store.read_raw(key, HUB_T0 - HOUR, HUB_T1 + HOUR)
        t, v = np.asarray(t, dtype="f8"), np.asarray(v, dtype="f8")
        mins, maxs, k = [v], [v], 1
        while 2 * k <= v.size:                   # a sparse table: range min/max
            mins.append(np.minimum(mins[-1][:-k], mins[-1][k:]))
            maxs.append(np.maximum(maxs[-1][:-k], maxs[-1][k:]))
            k *= 2
        cache[key] = (t, v, mins, maxs)
    return cache[key]


def _range_minmax(tables, lo, hi):
    """min and max of v[lo:hi] per pair (lo < hi), from _hub_raw's tables."""
    mins, maxs = tables
    n = hi - lo
    lev = np.floor(np.log2(np.maximum(n, 1))).astype(int)
    out_min = np.empty(lo.size)
    out_max = np.empty(lo.size)
    for L in np.unique(lev):
        sel = lev == L
        w = 1 << int(L)
        out_min[sel] = np.minimum(mins[L][lo[sel]], mins[L][hi[sel] - w])
        out_max[sel] = np.maximum(maxs[L][lo[sel]], maxs[L][hi[sel] - w])
    return out_min, out_max


def _complete_problems(r, panel, key) -> list:
    """Is what the chart draws of `key` in its view the hub's data? Independent of
    ui/chartcomplete.py (its hole rule, its read bookkeeping): from the hub's raw
    samples and the curve buffer only. A stretch is UNDRAWN where a step between
    two drawn points (or between the view's covered edge and the first / last drawn
    point) holds hub samples and is wider than 60 s and 4x both neighbouring steps
    (a decimation bucket is never that); a drawn value is INVENTED where it lies
    outside the range of the hub's samples within 2.5 drawn steps of it plus a
    second (a bucket's value at a density seam comes from a bucket next to it)."""
    lo, hi = panel.x_view()
    a, b = max(lo, HUB_T0), min(hi, HUB_T1, r.feed.asked_until(panel))
    if not b > a:
        return []
    t, v, mins, maxs = _hub_raw(r, key)
    i0, i1 = np.searchsorted(t, a), np.searchsorted(t, b, side="right")
    if i1 <= i0:
        return []
    th = t[i0:i1]
    buf = panel._buf[key]
    x, y = np.asarray(buf.x, dtype="f8"), np.asarray(buf.y, dtype="f8")
    ok = np.isfinite(x) & np.isfinite(y)
    x, y = x[ok], y[ok]
    if x.size == 0:
        return [f"{key}: nothing drawn in a view the hub holds data in"]
    ux, inv = np.unique(x, return_inverse=True)
    umin = np.full(ux.size, np.inf)
    umax = np.full(ux.size, -np.inf)
    np.minimum.at(umin, inv, y)
    np.maximum.at(umax, inv, y)
    out = []
    # undrawn: the step round each hub sample (the view's edges count as points
    # only where the hub holds no sample beyond them)
    pts = np.concatenate(([th[0]], ux, [th[-1]]))
    pts = np.sort(pts)
    steps = np.diff(pts)
    j = np.clip(np.searchsorted(pts, th, side="right") - 1, 0, steps.size - 1)
    # the last hub sample checked belongs to the step that ENDS at it, not to the
    # one from it to the next drawn point past the checked stretch: a LIVE detail
    # reads exactly the view (nothing past its right edge) and the hub's data may
    # end before the live tail — that next point is the tail, an hour on
    j[th == th[-1]] = max(0, min(steps.size - 1,
                                 int(np.searchsorted(pts, th[-1], side="left")) - 1))
    st = steps[j]
    nb = np.maximum(steps[np.clip(j - 1, 0, steps.size - 1)],
                    steps[np.clip(j + 1, 0, steps.size - 1)])
    wide = (st > 60.0) & (st > 4.0 * nb)
    if wide.any():
        k = int(np.flatnonzero(wide)[0])
        out.append(f"{key}: hub samples undrawn in [{_hm(pts[j[k]])}, "
                   f"{_hm(pts[j[k] + 1])}] ({int(wide.sum())} samples)")
    # invented: each drawn point in the view against the hub's samples near it
    jj = np.flatnonzero((ux >= a) & (ux <= b))
    if jj.size:
        dl = np.diff(ux, prepend=ux[0])[jj]
        dr = np.diff(ux, append=ux[-1])[jj]
        d = 2.5 * np.maximum(dl, dr) + 1.0
        lo_i = np.searchsorted(t, ux[jj] - d)
        hi_i = np.searchsorted(t, ux[jj] + d, side="right")
        has = hi_i > lo_i
        if not has.all():
            k = int(jj[np.flatnonzero(~has)[0]])
            out.append(f"{key}: a drawn point at {_hm(ux[k])} with no hub sample near")
        jj, lo_i, hi_i = jj[has], lo_i[has], hi_i[has]
        if jj.size:
            wmin, wmax = _range_minmax((mins, maxs), lo_i, hi_i)
            bad = (umin[jj] < wmin * (1 - 1e-9)) | (umax[jj] > wmax * (1 + 1e-9))
            if bad.any():
                k = int(jj[np.flatnonzero(bad)[0]])
                out.append(f"{key}: drawn [{umin[k]:.6g}, {umax[k]:.6g}] at "
                           f"{_hm(ux[k])} is outside the hub's samples near it")
    return out


def _second_chart(r, keys=(KEYS[1],)):
    """A second chart on the rig's dashboard (here only p2), wired as the first."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    for k in keys:
        p.add_source(k, types.SimpleNamespace(unit="mbar", name=k, label=k))
    p.resize(640, 300)
    p.show()
    p._zoom_timer = _FrameTimer(r.frames, 150, p._zoom_tick)
    p._marker_win_timer = _FrameTimer(r.frames, 150, p._sync_markers)
    p.set_gap_provider(r.app._chart_coverage)
    p.on_zoom = lambda a, b, p=p: r.feed.on_chart_zoom(p, a, b, linked=False)
    # the rig has no X link (Dashboard): a gesture moves only its own chart
    r.panel.on_zoom = lambda a, b, p=r.panel: r.feed.on_chart_zoom(p, a, b, linked=False)
    r.panels.append(p)
    r.qapp.processEvents()
    return p


def _until(r, cond, frames):
    """Step the frame clock until cond() holds (at most `frames` frames)."""
    for _ in range(frames):
        if cond():
            return True
        r.frame()
    return cond()


def _drawn_vs_hub(r, panel, key, view_only=False) -> list:
    """What the chart draws of `key` in its view, against the hub's full-resolution
    data read through the same envelope: every drawn value is a hub sample's value
    from its own bucket (no invented point), every hub sample lies inside the drawn
    min/max envelope of the buckets round it (no lost peak or stretch: within the
    pixel-budget decimation), and the drawing reaches both edges of the view the hub
    covers. `view_only`: hub samples outside the view are not compared (a LIVE
    detail reads exactly the view, no margin past its edges: the line past them
    runs to whatever is drawn there, the live tail). Returns the problems found ([] =
    the drawing IS the hub's data)."""
    lo, hi = panel.x_view()
    a, b = max(lo, HUB_T0), min(hi, HUB_T1, r.feed.asked_until(panel))
    if not b > a:
        return []
    buf = panel._buf[key]
    x, y = np.asarray(buf.x, dtype="f8"), np.asarray(buf.y, dtype="f8")
    t, v = r.stub.store.read_raw(key, a - HOUR, b + HOUR)
    t, v = np.asarray(t, dtype="f8"), np.asarray(v, dtype="f8")
    ux, inv = np.unique(x, return_inverse=True)       # an envelope repeats each time
    umin = np.full(ux.size, np.inf)
    umax = np.full(ux.size, -np.inf)
    np.minimum.at(umin, inv, y)
    np.maximum.at(umax, inv, y)
    out = []
    j0, j1 = np.searchsorted(ux, a), np.searchsorted(ux, b, side="right")
    if j1 - j0 < 2:
        return [f"{key}: {j1 - j0} drawn points in the view"]
    # the line reaches both edges: the drawn sample nearest inside each edge is within
    # a step of it (the local step: a view may hold pieces of two densities)
    d_lo = float(ux[min(j0 + 1, ux.size - 1)] - ux[j0])
    d_hi = float(ux[j1 - 1] - ux[max(j1 - 2, 0)])
    if ux[j0] > a + 1.5 * d_lo + 1.0 or ux[j1 - 1] < b - 1.5 * d_hi - 1.0:
        out.append(f"{key}: drawn [{_hm(ux[j0])}, {_hm(ux[j1 - 1])}] does not reach "
                   f"the view the hub covers [{_hm(a)}, {_hm(b)}]")
    # every drawn value is the value of a hub sample of its bucket (within two bucket
    # times each side: a store bucket's time is its members' mean, and one that
    # straddles an epoch's gap sits between its members)
    for j in range(max(2, j0), min(ux.size - 2, j1)):
        m = (t >= ux[j - 2]) & (t <= ux[j + 2])
        if not m.any():
            out.append(f"{key}: a drawn point at {_hm(ux[j])} with no hub sample near")
            break
        vals = v[m]
        for val in (umin[j], umax[j]):
            if not np.isclose(vals, val, rtol=1e-9, atol=0.0).any():
                out.append(f"{key}: drawn value {val:.6g} at {_hm(ux[j])} is no hub "
                           "sample of its bucket")
                break
        if len(out) > 3:
            break
    # every hub sample in the view lies inside the envelope of the buckets round it
    inside = (t >= ux[max(0, j0 - 1)]) & (t <= ux[min(ux.size - 1, j1)])
    if view_only:
        inside &= (t >= a) & (t <= b)
    ts, vs = t[inside], v[inside]
    i = np.clip(np.searchsorted(ux, ts), 1, ux.size - 1)
    lo_env = np.minimum.reduce([umin[np.clip(i + d, 0, ux.size - 1)] for d in (-2, -1, 0, 1)])
    hi_env = np.maximum.reduce([umax[np.clip(i + d, 0, ux.size - 1)] for d in (-2, -1, 0, 1)])
    bad = (vs < lo_env * (1 - 1e-9)) | (vs > hi_env * (1 + 1e-9))
    if bad.any():
        k = int(np.flatnonzero(bad)[0])
        out.append(f"{key}: {int(bad.sum())} of {bad.size} hub samples lie outside the "
                   f"drawn envelope (first at {_hm(ts[k])}: {vs[k]:.6g} not in "
                   f"[{lo_env[k]:.6g}, {hi_env[k]:.6g}])")
    return out


@pytest.mark.ui
@pytest.mark.parametrize("latency", [12, 60], ids=["hub-200ms", "hub-1s"])
def test_every_chart_converges_to_complete_with_the_hub_s_data(rig, monkeypatch,
                                                                 latency):
    """The user's ask (2026-12-15): a chart must say when all its data is in, and in
    the end it must actually hold it. A Timeline load of an 8 h hub window with the
    prefetcher filling, then wheel zooms and drags (across the window edge) on a hub
    answering in 200 ms and in 1 s: every chart reaches Complete, the status-bar
    summary says so, and what each chart draws in its view IS the hub's data (checked
    against a full-resolution read through the same envelope). It never said Complete
    while a read was in flight, due or failed, or a stretch of its view that the hub
    holds was undrawn."""
    from ferrodac.ui.chartcomplete import COMPLETE
    monkeypatch.setitem(globals(), "HUB_LATENCY", latency)
    r = rig(pass_every=60)
    second = _second_chart(r)
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch="auto")
    r.frame(1)
    _require(cc.state(r.panel) is not None
             and cc.state(r.panel).state != COMPLETE,
             f"right after the load the chart says {cc.state(r.panel)}")
    assert _until(r, lambda: all(cc.state(p) and cc.state(p).state == COMPLETE
                                 for p in r.panels), 20 * latency + 200), (
        f"after the load: {[cc.state(p) for p in r.panels]}")
    r.wheel(+8)
    r.settle(4 * latency)
    r.drag(-0.03, 30)
    r.settle(4 * latency)
    r.wheel(-6)
    r.settle(4 * latency)
    r.drag(-0.02, 30)                            # across W0 into the earlier hub data
    vb2 = second._pi.vb                          # the second chart: its own zoom
    vb2.setXRange(W0 + HOUR, W0 + 2 * HOUR, padding=0)
    vb2.sigRangeChangedManually.emit(vb2.state["mouseEnabled"])
    ok = _until(r, lambda: all(cc.state(p) and cc.state(p).state == COMPLETE
                               for p in r.panels), 30 * latency + 400)
    r.dump(f"complete_{latency}")
    assert ok, f"the charts never reached Complete: {[cc.state(p) for p in r.panels]}"
    assert cc.summary() == (COMPLETE, 100, 0, 0)
    assert r.panel.completeness_text() == "✓ Complete"
    problems = [x for p in r.panels for k in r.feed.owned_keys(p)
                for x in _drawn_vs_hub(r, p, k)]
    assert not problems, "\n".join(problems)
    assert not r.false_complete, (
        f"Complete claimed in {len(r.false_complete)} frames while not complete: "
        f"{r.false_complete[:4]}")
    r.settle(120)                                # and it stays complete
    assert all(cc.state(p).state == COMPLETE for p in r.panels)


@pytest.mark.ui
@pytest.mark.parametrize("down_at", ["load", "zoom"])
def test_a_failing_hub_ends_incomplete_and_a_retry_click_completes_it(rig, down_at):
    """The hub stops answering (at the Timeline load, or before a zoom): once the
    chart's retries ran out (I-14) it says "Incomplete — retry", and so does the
    status bar — never Complete, never Loading forever. The hub comes back: a click on
    the badge reads the missing data again and the chart ends Complete, drawing the
    hub's data."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    r = rig()
    cc = _completeness(r)
    r.frame(5)
    if down_at == "load":
        r.stub.down = True
        r.timeline_load(prefetch=None)
    else:
        r.timeline_load(prefetch=None)
        assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400)
        r.stub.down = True
        r.wheel(+8)
    # the retries: 0.25 s + 1 s + 4 s plus the reads, then the check's tick
    assert _until(r, lambda: cc.state(r.panel).state == INCOMPLETE, 600), (
        f"with the hub down the chart says {cc.state(r.panel)}")
    r.settle(60)
    assert cc.state(r.panel).state == INCOMPLETE         # it stays incomplete
    assert r.panel.completeness_text() == "⚠ Incomplete — retry"
    assert cc.summary()[0] == INCOMPLETE and cc.summary()[2] == 1
    assert "did not answer" in r.panel._done_btn.toolTip()
    r.stub.down = False
    r.settle(60)                                 # nothing reads by itself...
    assert cc.state(r.panel).state == INCOMPLETE
    r.panel._done_btn.click()                    # ...the user clicks the badge
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400), (
        f"after the hub came back and a retry click: {cc.state(r.panel)}")
    r.dump(f"incomplete_retry_{down_at}")
    assert cc.summary() == (COMPLETE, 100, 0, 0)
    problems = [x for k in KEYS for x in _drawn_vs_hub(r, r.panel, k)]
    assert not problems, "\n".join(problems)
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_data_the_hub_receives_later_is_found_and_drawn(rig, monkeypatch):
    """Complete is a comparison with the coverage map, not a read count: a chart that
    was complete while the hub held only the first 3 h of its window (an acquisition
    PC still uploading: the rest is no data yet, not "missing") goes back to Loading
    once the hub's coverage holds the rest, reads it, and is Complete again with the
    data drawn."""
    from ferrodac.ui import chartcomplete
    from ferrodac.ui.chartcomplete import COMPLETE
    hole = (W0 + 3 * HOUR + 0.5, HUB_T1)
    monkeypatch.setattr(chartcomplete, "_RECHECK_S", 0.0)   # ask the map every check
    r = rig(hole=hole)
    r.hub._cov_ttl = 0.0                         # the hub tier asks the hub every time
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400), \
        cc.state(r.panel)                        # the gap the hub has is no "missing"
    for k in KEYS:
        _require(len(r.panel.drawn_x(k, *hole)) == 0, "the hole was drawn")
    t = np.arange(W0 + 3 * HOUR + 1.0, HUB_T1 + 1.0)
    for k in KEYS:                               # the rest of the upload lands
        r.stub.store.append(k, t, _signal(k, t), epoch="e0")
        r.stub.store.finalize_rollups(k)
    r.__dict__.pop("_hub_raw", None)             # the detector reads the hub anew
    f_upload = r.frames.n
    assert _until(r, lambda: cc.state(r.panel).state != COMPLETE, 120), (
        "the chart stayed Complete after the hub received data in its view")
    f_seen = r.frames.n                          # it cannot know before it asks the map
    assert f_seen - f_upload <= 40               # (here every check: 30 frames)
    r.false_complete = [x for x in r.false_complete
                        if not f_upload < x[0] <= f_seen]
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 600), cc.state(r.panel)
    r.dump("late_data")
    for k in KEYS:
        assert len(r.panel.drawn_x(k, hole[0], W1)) > 100, \
            f"{k}: the late data was not drawn"
    problems = [x for k in KEYS for x in _drawn_vs_hub(r, r.panel, k)]
    assert not problems, "\n".join(problems)
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_live_shows_no_completeness(rig):
    """LIVE (and playing) there is nothing to load: no badge, no status summary."""
    from ferrodac.ui.chartcomplete import COMPLETE
    r = rig()
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400)
    assert r.panel.completeness() == ("complete", 100) and cc.summary()[0] == COMPLETE
    r.tc.follow_now()
    r.app._replay_reset()
    r.settle(40)
    assert cc.state(r.panel) is None and cc.summary() is None
    assert r.panel.completeness() is None and r.panel.completeness_text() == ""


def _irregular_hub(r, bursts):
    """Replace the rig's hub copy with an irregular source: one sample every 5 s
    (the store splits its coverage only at 40 s steps), and at each of `bursts` four
    minutes at 1 Hz with a 36 s pause inside — a real pause the coverage map does not
    split (35 s < 40 s), which the drawing shows as a hole (> 8 x 1 s)."""
    from ferrodac.store import ZarrStore
    slow = HUB_T0 + np.arange(0, HUB_T1 - HUB_T0, 5.0)
    for b in bursts:
        slow = slow[(slow < b) | (slow > b + 240)]
    parts = [slow]
    for b in bursts:
        burst = b + np.arange(0, 240.0)
        parts.append(burst[(burst < b + 100) | (burst > b + 136)])
    t = np.unique(np.concatenate(parts))
    hub = ZarrStore(os.path.join(tempfile.mkdtemp(), "hub-irregular"))
    for k in KEYS:
        hub.add_source(k, name=k, unit="mbar")
        hub.append(k, t, _signal(k, t), epoch="e0")
        hub.finalize_rollups(k)
    r.stub.store = hub
    r.__dict__.pop("_hub_raw", None)


@pytest.mark.ui
def test_real_pauses_met_one_by_one_are_each_read_once_and_accepted(rig):
    """A source whose real pauses the coverage map does not split (an irregular
    cadence): each pause, met by a zoom, is read once more and then accepted as a
    gap. The re-read budget used to count per curve and navigation, so the third
    pause met after one Timeline load went straight to "Incomplete — retry" with
    nothing missing (the hub holds nothing there): a false alarm a retry "fixed"."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    bursts = [W0 + h * HOUR for h in (1, 3, 5, 7)]
    r = rig()
    _irregular_hub(r, bursts)
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 600), cc.state(r.panel)
    seen = []
    for b in bursts:
        r.rubber_band(b - 300, b + 540)
        f0 = r.frames.n
        assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 900), (
            f"zoomed onto the pause at {_hm(b)}: {cc.state(r.panel)}")
        r.settle(120)                            # and it stays so
        seen += [(f0, cc.state(r.panel).state)]
        assert cc.state(r.panel).state == COMPLETE
    assert INCOMPLETE not in {s for _, s in seen}
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_a_backlog_arriving_in_steps_reads_each_step_and_never_says_incomplete(
        rig, monkeypatch):
    """After a hub outage a bench uploads its backlog into the chart's view in steps.
    Each step grows the hub's coverage: the chart goes back to Loading, reads it and
    is Complete again. The re-read budget used to run out at the third step: the
    chart said "Incomplete — retry" (the hub answered every read) and drew nothing
    more until a click."""
    from ferrodac.ui import chartcomplete
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE, LOADING
    hole = (W0 + 3 * HOUR + 0.5, HUB_T1)
    monkeypatch.setattr(chartcomplete, "_RECHECK_S", 0.0)   # ask the map every check
    r = rig(hole=hole)
    r.hub._cov_ttl = 0.0
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400)
    start = W0 + 3 * HOUR + 1.0
    states = []
    for step in range(5):
        t = np.arange(start, start + 900.0)          # 15 min of backlog per step
        start += 900.0
        for k in KEYS:
            r.stub.store.append(k, t, _signal(k, t), epoch="e0")
            r.stub.store.finalize_rollups(k)
        r.__dict__.pop("_hub_raw", None)
        f_up = r.frames.n
        seen: list = []

        def back(seen=seen):
            seen.append(cc.state(r.panel).state)
            return LOADING in seen and seen[-1] == COMPLETE
        assert _until(r, back, 600), f"step {step}: {sorted(set(seen))}, {seen[-1]}"
        states.append(seen)
        # Complete right after the upload is honest until the map is asked again
        # (here every check, 30 frames): it cannot know before
        r.false_complete = [x for x in r.false_complete if not f_up < x[0] <= f_up + 40]
        drawn = r.panel.drawn_x(KEYS[0], W0 + 3 * HOUR, start - 1.0)
        assert drawn.size and drawn[-1] > start - 120.0, f"step {step} not drawn"
    assert all(INCOMPLETE not in s for s in states), [sorted(set(s)) for s in states]
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_the_status_bar_retry_reads_every_incomplete_chart_again(rig, qapp):
    """Two charts incomplete with the hub down: the status bar says "2 charts
    incomplete — click to retry"; the hub returns and ONE click there (not on each
    badge) reads both again and the summary ends "All chart curves loaded"."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    from ferrodac.ui.chartstatus import ChartDataStatus
    r = rig()
    second = _second_chart(r)
    cc = _completeness(r)
    bar = ChartDataStatus()
    cc.on_summary = bar.set_summary
    bar.on_retry = cc.retry                          # as app.py wires it
    r.frame(5)
    r.stub.down = True
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: all(cc.state(p).state == INCOMPLETE for p in r.panels), 900)
    assert cc.summary()[0] == INCOMPLETE and cc.summary()[2] == 2
    assert bar.text() == "⚠ 2 charts incomplete — click to retry"
    r.stub.down = False
    r.settle(60)
    assert all(cc.state(p).state == INCOMPLETE for p in r.panels)
    bar.click()
    assert _until(r, lambda: all(cc.state(p).state == COMPLETE for p in r.panels), 600), (
        [cc.state(p) for p in r.panels])
    assert bar.text() == "✓ All chart curves loaded" and second.completeness_text() == \
        "✓ Complete"
    assert not r.false_complete, r.false_complete[:4]


def _go_live(r, clock):
    """The rig LIVE, as the app goes live (TimeContext.follow_now →
    MainWindow._replay_reset): a 10 min sliding window ending at the clock
    `clock[0]`, which the test moves (the hub holds data until an hour before)."""
    r.tc.grow = False
    r.tc.width = 600.0
    r.tc._now = lambda: clock[0]
    r.tc.follow_now()
    r.app._replay_reset()
    r.event("go live")


def _live_tail(r, clock, frames, each=None):
    """LIVE for `frames` frames: the clock moves with the frames, the tail appends
    one sample of each curve a frame (the engine's feed reaches the panel), and the
    app's 500 ms live tick moves the head and trims (MainWindow._tc_live_tick:
    TimeContext.tick_live, ChartFeed.trim_live). `each()` runs after every frame."""
    from ferrodac.core.reading import Reading
    for i in range(frames):
        clock[0] += FRAME_MS / 1000.0
        t = clock[0]
        r.panel.feed([Reading(*k.split("/"), t, float(_signal(k, np.float64(t))))
                      for k in KEYS])
        if i % 30 == 0:
            r.tc.tick_live()
            r.feed.trim_live(r.tc.window[0])
        r.frame()
        if each is not None:
            each()


@pytest.mark.ui
def test_a_live_chart_zoomed_out_into_the_hub_s_history_says_loading_then_complete(
        rig, monkeypatch):
    """The user's report (1.4.3, 2026-12-17): LIVE, a chart zoomed out (its X held)
    re-queries the hub's history for its view and draws it under the live tail
    (I-13 (2)), but said nothing — no "Loading NN %", no "✓ Complete" — because the
    check ran only PARKED. Now the held chart is checked as a parked one: Loading,
    then Complete with the hub's data drawn (never Complete while it was not:
    `_complete_problems` at every frame); the tail keeps appending, the hub
    receiving data past the gesture (its map asked at every check) is new data —
    it stays Complete; 'A' puts X back on autorange: no badge, the strip given back,
    no status-bar summary."""
    from ferrodac.ui import chartcomplete
    from ferrodac.ui.chartcomplete import COMPLETE, LOADING
    monkeypatch.setattr(chartcomplete, "_RECHECK_S", 0.0)   # ask the map every check
    r = rig()
    r.hub._cov_ttl = 0.0
    cc = _completeness(r)
    clock = [NOW]
    r.frame(5)
    _go_live(r, clock)
    _live_tail(r, clock, 60)
    vb = r.panel._pi.vb
    h_live = vb.sceneBoundingRect().height()
    assert cc.state(r.panel) is None and cc.summary() is None   # following
    r.rubber_band(NOW - 4 * HOUR, NOW + 0.1 * HOUR)  # zoomed out across the edge
    assert r.panel.held_x_range() is not None
    seen: list = []

    def note():
        chk = cc.state(r.panel)
        seen.append(None if chk is None else chk.state)
    _live_tail(r, clock, 1, note)
    assert _until(r, lambda: (note() or True) and seen[-1] == COMPLETE, 600), seen[-1:]
    assert LOADING in seen and None not in seen[1:], sorted(set(map(str, seen)))
    assert r.panel.completeness_text() == "✓ Complete"
    assert cc.summary() == (COMPLETE, 100, 0, 0)
    assert r.panel._query_owned == set()             # drawn under the tail
    until = r.feed.asked_until(r.panel)
    assert NOW <= until <= clock[0]                  # the live edge at the gesture
    problems = [x for k in KEYS for x in _drawn_vs_hub(r, r.panel, k)]
    assert not problems, "\n".join(problems)
    # the hub receives late data inside the view, before the gesture's edge (a
    # bench catching up): Loading, read through the LIVE detail, Complete again
    t = np.arange(HUB_T1 + 1.0, until)
    for k in KEYS:
        r.stub.store.append(k, t, _signal(k, t), epoch="e0")
        r.stub.store.finalize_rollups(k)
    r.__dict__.pop("_hub_raw", None)
    f_up = r.frames.n
    seen.clear()
    assert _until(r, lambda: (note() or True) and LOADING in seen
                  and seen[-1] == COMPLETE, 600), sorted(set(map(str, seen)))
    r.false_complete = [x for x in r.false_complete if not f_up < x[0] <= f_up + 40]
    assert len(r.panel.drawn_x(KEYS[0], HUB_T1 + 60.0, until - 60.0)) > 50
    assert r.panel._query_owned == set() and r.tc.following
    # the tail moves on and the hub receives what it appends after the gesture: new
    # data, never missing — it stays Complete at every frame
    t = np.arange(until + 1.0, clock[0] + 30.0)
    for k in KEYS:
        r.stub.store.append(k, t, _signal(k, t), epoch="e0")
        r.stub.store.finalize_rollups(k)
    r.__dict__.pop("_hub_raw", None)
    states: list = []
    _live_tail(r, clock, 600, lambda: states.append(cc.state(r.panel).state))
    assert set(states) == {COMPLETE}, sorted(set(states))
    assert r.feed.asked_until(r.panel) == until
    assert r.panel.held_x_range() is not None        # the view stays where it is
    assert len(r.panel.drawn_x(KEYS[0], NOW - 4 * HOUR, HUB_T1)) > 400
    r.dump("live_zoom_complete")
    assert not r.false_complete, r.false_complete[:4]
    # 'A': X follows the live edge again — no badge, the strip given back
    r.panel._pi.autoBtn.clicked.emit(None)
    _live_tail(r, clock, 3)
    assert r.panel.held_x_range() is None
    assert cc.state(r.panel) is None and r.panel.completeness() is None
    assert cc.summary() is None
    assert vb.sceneBoundingRect().height() == h_live
    _live_tail(r, clock, 60)                         # and it stays so on the ticks
    assert cc.state(r.panel) is None and r.panel.completeness() is None


@pytest.mark.ui
def test_a_live_zoom_the_hub_fails_ends_incomplete_and_the_click_reads_it_live(rig):
    """LIVE, a chart zoomed into the hub's history while the hub does not answer:
    once its retries ran out (I-14) it says "⚠ Incomplete — retry", as does the
    summary — not Loading forever, not Complete. The hub comes back: nothing reads
    by itself; the click reads the view again through the LIVE reads (the detail,
    un-owned under the tail, the view clipped to the live edge — never the parked
    window) and the chart ends Complete, drawing the hub's data."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    r = rig()
    cc = _completeness(r)
    clock = [NOW]
    r.frame(5)
    _go_live(r, clock)
    _live_tail(r, clock, 30)
    r.stub.down = True
    lo, hi = W0, W0 + 2 * HOUR                       # the past only: X held
    r.rubber_band(lo, hi)
    assert _until(r, lambda: cc.state(r.panel) is not None
                  and cc.state(r.panel).state == INCOMPLETE, 600), cc.state(r.panel)
    _live_tail(r, clock, 60)
    assert cc.state(r.panel).state == INCOMPLETE     # it stays incomplete
    assert r.panel.completeness_text() == "⚠ Incomplete — retry"
    assert cc.summary()[0] == INCOMPLETE and cc.summary()[2] == 1
    assert "did not answer" in r.panel._done_btn.toolTip()
    r.stub.down = False
    _live_tail(r, clock, 60)                         # nothing reads by itself...
    assert cc.state(r.panel).state == INCOMPLETE
    n0 = len(r.reads.log)
    r.panel._done_btn.click()                        # ...the user clicks the badge
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400), (
        f"after the hub came back and a retry click: {cc.state(r.panel)}")
    reads = [(what, key) for _f, what, key, _lat in r.reads.log[n0:]
             if what[0] == "query"]
    assert reads, "the click read nothing"
    for what, key in reads:                          # the LIVE detail: the view
        assert key[0] == "chart-zoom", key           #   itself (no parked margins)
        assert what[2:4] == (lo, hi), what
    assert r.panel._query_owned == set()             # un-owned, under the tail
    assert r.tc.following
    r.dump("live_zoom_incomplete_retry")
    assert cc.summary() == (COMPLETE, 100, 0, 0)
    problems = [x for k in KEYS for x in _drawn_vs_hub(r, r.panel, k, view_only=True)]
    assert not problems, "\n".join(problems)
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_a_held_live_chart_asks_the_store_nothing_per_check_and_keeps_its_badge(
        rig, monkeypatch):
    """Review of the live-zoom badge (2026-12-17): a held LIVE chart's check ran the
    stored-curve rule on every check — every 500 ms tick, every read state change,
    every frame of a drag — and for a hub-only curve that rule asks the store under
    its lock on the GUI thread (Resolver.knows → ZarrStore.has): 4 a second at
    rest, ~200 in a 1 s drag, against the gesture's own dozen; and a hub disconnect
    dropped those curves from the check: the badge and the summary vanished and the
    strip was given back, the plot jumping. Now the gesture names them: at rest
    nothing is looked up, a drag looks up only what its re-queries do, and the hub
    going away leaves the badge and the plot where they are."""
    import threading
    from ferrodac.ui.chartcomplete import COMPLETE
    r = rig()
    cc = _completeness(r)
    clock = [NOW]
    r.frame(5)
    _go_live(r, clock)
    _live_tail(r, clock, 30)
    r.rubber_band(NOW - 4 * HOUR, NOW + 0.1 * HOUR)
    assert _until(r, lambda: cc.state(r.panel) is not None
                  and cc.state(r.panel).state == COMPLETE, 600), cc.state(r.panel)
    looked, zooms = [], []
    knows = r.resolver.knows

    def counting_knows(k, local_only=False):
        if threading.current_thread() is threading.main_thread():
            looked.append(k)
        return knows(k, local_only)
    monkeypatch.setattr(r.resolver, "knows", counting_knows)
    zoom = r.feed.on_chart_zoom
    monkeypatch.setattr(r.feed, "on_chart_zoom",
                        lambda *a, **k: (zooms.append(a), zoom(*a, **k))[1])
    _live_tail(r, clock, 120)                        # four checks, the tail appending
    assert cc.state(r.panel).state == COMPLETE
    assert looked == [], f"{len(looked)} store lookups at rest"
    r.drag(-0.01, 60)                                # a 1 s drag into the past
    r.settle(20)
    assert zooms, "the drag re-queried nothing"
    assert len(looked) <= len(zooms) * len(KEYS), (len(looked), len(zooms))
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 600), \
        cc.state(r.panel)
    vb = r.panel._pi.vb
    height = vb.sceneBoundingRect().height()
    r.resolver.clear_remote()                        # the hub is disconnected
    _live_tail(r, clock, 90)
    assert cc.state(r.panel) is not None and r.panel.completeness() is not None
    assert r.feed.checked_keys(r.panel) == list(KEYS)
    assert cc.summary() is not None
    assert vb.sceneBoundingRect().height() == height     # the plot does not jump


@pytest.mark.ui
def test_pausing_a_live_chart_held_before_the_window_keeps_its_history(rig):
    """Review of the live-zoom badge (2026-12-17), pre-existing: LIVE, a chart zoomed
    into hours before the 10 min window loads its history under the tail and says
    "✓ Complete". The pause parked it with no view (ChartPanel.hold_view gave None:
    the view does not overlap the window), so its base read only the window and
    replaced the whole curve: the history on screen went blank and the check said
    "⚠ Incomplete" — and the retry could not help (no view: it read the window
    again). Now the view the user set is the parked chart's view wherever it is:
    the base reads the view and the window, the history stays drawn at every
    frame, and the chart is Complete again with the hub's data."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    r = rig()
    cc = _completeness(r)
    clock = [NOW]
    r.frame(5)
    _go_live(r, clock)
    _live_tail(r, clock, 30)
    lo, hi = W0, W0 + 2 * HOUR                       # hours before the window
    r.rubber_band(lo, hi)
    assert _until(r, lambda: cc.state(r.panel) is not None
                  and cc.state(r.panel).state == COMPLETE, 600), cc.state(r.panel)
    assert r.tc.window[0] > hi                       # the view is outside the window
    n_live = len(r.panel.drawn_x(KEYS[0], lo, hi))
    assert n_live > 400
    r.tc.pause()                                     # LIVE → PARKED, no navigation
    r.feed.reconcile()                               # (the app's 50 ms play tick)
    assert r.tc.mode is Mode.PARKED
    states, drawn = [], []

    def note():
        chk = cc.state(r.panel)
        states.append(None if chk is None else chk.state)
        drawn.append(min(len(r.panel.drawn_x(k, lo, hi)) for k in KEYS))
    assert _until(r, lambda: (note() or True) and states[-1] == COMPLETE
                  and len(states) > 60, 600), sorted(set(map(str, states)))
    assert INCOMPLETE not in states, sorted(set(map(str, states)))
    assert min(drawn) > 200, min(drawn)              # never blank, not one frame
    assert r.panel.held_x_range() == pytest.approx((lo, hi))     # no jump
    assert r.feed.wanted_view(r.panel) == pytest.approx((lo, hi))  # its view
    problems = [x for k in KEYS for x in _drawn_vs_hub(r, r.panel, k)]
    assert not problems, "\n".join(problems)
    assert not r.false_complete, r.false_complete[:4]


@pytest.mark.ui
def test_play_and_pause_keep_the_badge_strip_frame_by_frame(rig):
    """Review of the live-zoom badge (2026-12-17), pre-existing: Play's reconcile (the
    app's 50 ms play tick) tells every chart its read state changed, within a frame;
    the check hid the badge there with a plain hide, which gave the strip back —
    the plot grew ~19 px at Play and shrank at the pause (the 500 ms tick's hide
    that keeps the strip came too late). Now every hide while playing keeps it: the
    plot's height holds through Play and Pause, at every frame, and the badge is
    back at the pause."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import COMPLETE
    r = rig()
    cc = _completeness(r)
    r.frame(5)
    r.timeline_load(prefetch=None)
    assert _until(r, lambda: cc.state(r.panel).state == COMPLETE, 400)
    vb = r.panel._pi.vb
    parked = vb.sceneBoundingRect().height()
    heights, badges = [], []
    r.tc.play()
    for _ in range(45):
        r.feed.reconcile()                           # the play tick, every frame
        r.frame()
        heights.append(vb.sceneBoundingRect().height())
        badges.append(r.panel.completeness())
    assert r.tc.mode is Mode.PLAYING
    assert badges[-1] is None and cc.summary() is None   # no badge while playing
    r.tc.pause()
    for _ in range(45):
        r.feed.reconcile()
        r.frame()
        heights.append(vb.sceneBoundingRect().height())
    assert r.tc.mode is Mode.PARKED
    assert r.panel.completeness() is not None        # the badge is back
    assert set(heights) == {parked}, sorted(set(heights))
