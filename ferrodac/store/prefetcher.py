"""PlaybackPrefetcher — pull hub history into the local PrefetchCache ahead of the
head, so replay never blocks the GUI and never silently skips hub data (DESIGN
§12.1). The worked-out model:

  * A worker thread, woken by TimeContext notifications + a 0.25 s heartbeat,
    fetches in TWO priorities: PHASE 1 fills the RUNWAY ahead of the head
    ([head, head+lookahead]) for every played source — this is the gate, so it
    runs first and unbudgeted (whether parked or playing, so play starts at once);
    PHASE 2 backfills the visible window BEHIND the head for the display, chunked
    NEAREST-HEAD-FIRST and bounded to a per-pass budget so the pass returns and the
    next one re-targets a moved head; then what the parked charts show beyond it
    (their base spans: the window and the view with margins, `spans_fn`, DESIGN §22
    I-15), so a pan past the window edge is served locally. Phase 2 reads only the
    sources routed somewhere (`display_sources_fn`) — past the window only the
    curves those charts draw (`span_sources_fn`) — keeps what the charts show
    PROTECTED from eviction and stops before the cache is full, so a window bigger
    than the cache settles instead of thrashing. Both fetch only the hub-covered-
    but-not-yet-local sub-ranges (`subtract(intersect(hub_cov, target), local_cov)`).
  * It publishes a WATERMARK = the nearest still-unfilled hub gap after the head
    (min over the played sources). `tick_play` gates on it: the head HOLDS at the
    watermark ("buffering…") rather than silently slowing — replay speed stays
    honest (a physicist calibrates rate intuition against it). Because the runway
    ahead is prefetched (phase 1), the watermark leads the head and play advances.
  * On fill it asks for a redraw (debounced), so the synchronous local display
    re-reads and completes as ranges land.
  * Supersession is by TimeContext.nav (bumps only on navigation, NOT on play/
    pause), so continuous play keeps filling while a scrub drops the old target.

Off-thread work may BLOCK on the hub freely (that is fine — waiting, not
freezing). Qt-free: `deliver` marshals the redraw to the consumer's thread.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from collections.abc import Callable, Iterable

import numpy as np

from ..core.errors import report
from ..core.periodic import PeriodicWorker
from .intervals import intersect as _intersect
from .intervals import merge as _merge
from .intervals import subtract as _subtract

log = logging.getLogger("ferrodac.prefetch")


class PlaybackPrefetcher:
    def __init__(self, *, resolver, hub, cache, tc, sources_fn, store=None,
                 deliver=None, on_filled=None, now_fn=_time.time,
                 buffer_realtime_s: float = 3.0, chunk_s: float = 60.0,
                 per_pass: int = 32, spans_fn: Callable[[], Iterable] | None = None,
                 display_sources_fn: Callable[[], Iterable] | None = None,
                 span_sources_fn: Callable[[], Iterable] | None = None):
        self.resolver = resolver          # local coverage (local_only) + tier host
        self.hub = hub                    # HubReadTier: coverage + read_raw[_trace]
        self.cache = cache                # PrefetchCache to fill
        self.tc = tc                      # TimeContext (window/head/playing/nav)
        self.sources_fn = sources_fn      # () -> [source keys] on screen / replayed
        # () -> [(a, b)]: what the parked charts show (ChartFeed.prefetch_spans),
        # () -> [keys] the phase-2 backfill reads (Dashboard.routed_source_keys) and
        # () -> [keys] the charts draw over those spans (ChartFeed.prefetch_keys);
        # None = the window only / every source / every phase-2 source
        self.spans_fn = spans_fn
        self.display_sources_fn = display_sources_fn
        self.span_sources_fn = span_sources_fn
        self.store = store                # local ZarrStore (Phase 3 pin), optional
        self._deliver = deliver or (lambda fn: fn())
        self._on_filled = on_filled or (lambda: None)
        # source -> [(first, last)]: the sample extents of the chunks fetched WITH data
        # since the last take_filled() (the GUI thread drains it: a fill is a chart
        # redraw only where it brought data a curve does not draw)
        self._filled: dict = {}
        self._filled_lock = threading.Lock()
        self._now = now_fn
        self._buffer_rt = float(buffer_realtime_s)   # seconds of realtime runway ahead
        self._chunk = float(chunk_s)      # fetch granularity: big enough that a wide
        #                                   backfill isn't thousands of tiny RPCs, small
        #                                   enough that the runway lands in one/few reads
        self._per_pass = int(per_pass)    # phase-2 backfill chunk budget per pass
        self._watermark: "float | None" = None
        self._wm_nav = -1                 # the tc.nav the watermark was computed for
        self._pin_seq = 0                 # with the wall-clock ms: a unique epoch per pin
        self._pin_lock = threading.Lock()  # serialize pins (no two writers → no dup/tear)
        self.pin_skipped: list = []       # the last pin's sources left out: the hub had
        #                                   not named their dtype (read by the app's
        #                                   pin result, on the GUI thread, after it)
        # the §21.4 shared loop skeleton: re-target on wake() (TimeContext
        # notifications), else a 0.25 s heartbeat; run_immediately stays False —
        # the first pass follows the first heartbeat/notify, as before.
        self._worker = PeriodicWorker(self._pass, 0.25, "fd-prefetch")
        self._unsub = None

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> bool:
        if self._worker.running or self.hub is None:
            return False
        self._unsub = self.tc.subscribe(self.wake)
        return self._worker.start()

    def stop(self) -> None:
        self._worker.stop(timeout=2.0)
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self._watermark = None

    def wake(self) -> None:
        self._worker.wake()

    def take_filled(self) -> dict:
        """{source: [(first, last), ...]}: the sample extents of the scalar chunks
        fetched WITH data since the last call, then forgotten (the GUI thread:
        MainWindow._flush_prefetch_redraw hands them to ChartFeed.refresh, which
        redraws a drawn curve only where a fill brought data it does not show —
        DESIGN §22 I-13)."""
        with self._filled_lock:
            out, self._filled = self._filled, {}
        return out

    def buffered_until(self) -> "float | None":
        """The gate reads this on the GUI thread — a plain field read, never blocks.
        If a navigation happened since the watermark was computed (a scrub) OR no
        pass has run yet, the old value is meaningless — return the CURRENT head so
        the gate HOLDS there (never free-runs into unbuffered hub data, §12.1)
        until the next pass recomputes a fresh watermark for this nav."""
        if self._wm_nav != self.tc.nav:
            return self.tc.head
        return self._watermark

    # -- worker --------------------------------------------------------------
    def _pass(self) -> None:
        nav = self.tc.nav                     # supersession token (navigation only)
        head = self.tc.head
        w0, w1 = self.tc.window
        self.cache.set_focus(head)
        now = self._now()
        lookahead = max(self._chunk, self.tc.speed * self._buffer_rt)
        lo = min(w0, head)
        front = min(head + lookahead, now)    # end of the play runway ahead of head
        sources = list(self.sources_fn() or [])
        if not sources or max(w1, front) <= lo:
            self._watermark = None            # nothing to prefetch → no gating
            self._wm_nav = nav
            return
        hub_covs = {}
        filled = False
        # PHASE 1 — the GATE: fill the runway AHEAD of the head [head, front] for
        # EVERY source. The watermark is the min over sources of the nearest unfilled
        # hub gap after the head, so play advances only once ALL played sources have
        # their runway cached — hence this runs FIRST and unbudgeted (it is small:
        # ~one chunk/source), or a single source's long history would starve the gate.
        # Filled even when PARKED, so hitting Play advances immediately.
        for src in sources:
            if self.tc.nav != nav:            # navigated → target stale; leave _wm_nav
                return                        # behind so the gate keeps holding
            hub_covs[src] = self._hub_cov(src)
            filled |= self._fill(src, hub_covs[src], head, [(head, front)], nav, None)
        if self.tc.nav != nav:
            return
        # Publish the watermark AS SOON AS the runway is cached — the gate opens now,
        # BEFORE the (slower) history backfill, so play starts within one chunk rather
        # than after a whole pass. The forward watermark depends only on coverage AHEAD
        # of the head, so phase 2 (all behind the head) never changes it.
        marks = [self._source_watermark(head, hub_covs.get(src, []),
                                        self.resolver.coverage(src, local_only=True))
                 for src in sources]
        marks = [m for m in marks if m is not None]   # non-hub sources don't gate
        self._watermark = min(marks) if marks else None
        self._wm_nav = nav                    # watermark is fresh for this position
        if filled:
            self._deliver(self._on_filled)    # runway landed → redraw near the head
        # PHASE 2 — the DISPLAY: backfill the visible window BEHIND the head, nearest-
        # head first, then what the parked charts show beyond it (§22 I-15), within a
        # bounded budget so the pass returns promptly and the NEXT pass re-targets a
        # moved head (during play the runway must track it). Only the sources routed
        # somewhere; what the charts show is protected from eviction, and the backfill
        # stops before the cache is full (it never evicts by itself: no thrash).
        window = [(lo, head)]
        extra = _subtract(self._spec_spans(now), window)
        self.cache.set_protect(window + extra + [(head, front)])
        if self.cache.full():
            self.cache.evict_unprotected()       # e.g. a window no chart shows any more
        shown = self._shown_sources(sources)
        charted = self._charted_sources(shown) if extra else []
        budget = [self._per_pass]
        back = False
        for target, srcs in ((window, shown), (extra, charted)):
            for src in (srcs if target else ()):
                if self.tc.nav != nav or budget[0] <= 0 or self.cache.full():
                    break
                cov = hub_covs.get(src)
                if cov is None:
                    cov = hub_covs[src] = self._hub_cov(src)
                back |= self._fill(src, cov, head, target, nav, budget)
        if back:
            self._deliver(self._on_filled)    # debounced: one redraw per backfill pass
            if budget[0] <= 0:                # backfill hit the budget → more to do:
                self._worker.wake()           # continue now, don't wait the heartbeat

    def _shown_sources(self, sources) -> list:
        """The sources phase 2 backfills: display_sources_fn's, or every source
        without one (or when it fails)."""
        if self.display_sources_fn is None:
            return sources
        try:
            return list(self.display_sources_fn() or [])
        except Exception:  # noqa: BLE001  # silent-ok: falls back to every source
            log.debug("prefetch: display sources unavailable", exc_info=True)
            return sources

    def _charted_sources(self, shown) -> list:
        """The sources the charts' spans are backfilled for: those of `shown` the
        parked charts draw (span_sources_fn), every one of them without it. A trace
        on a waterfall or a value on a gauge reads the window only, never the chart
        margins; if the call fails, no margin is backfilled (the chart reads them)."""
        if self.span_sources_fn is None:
            return shown
        try:
            keys = set(self.span_sources_fn() or ())
        except Exception:  # noqa: BLE001  # silent-ok: the window only, the chart reads
            log.debug("prefetch: chart sources unavailable", exc_info=True)
            return []
        return [s for s in shown if s in keys]

    def _spec_spans(self, now) -> list:
        """The parked charts' base spans (spans_fn), never past now; [] without one."""
        if self.spans_fn is None:
            return []
        try:
            spans: list = list(self.spans_fn() or [])
        except Exception:  # noqa: BLE001  # silent-ok: the window only, the chart reads
            return []
        return [(float(a), min(float(b), now)) for a, b in spans if min(b, now) > a]

    def _hub_cov(self, src) -> list:
        try:
            return list(self.hub.coverage(src))       # fresh (worker) — TTL-cached
        except Exception:                             # noqa: BLE001 — hub down → nothing to pull
            return []

    def _fill(self, src, hub_cov, head, target, nav, budget) -> bool:
        """Fetch the hub-covered-but-not-local chunks of `target` into the cache,
        NEAREST-HEAD first. `budget` (a 1-element list) caps the chunk count and is
        decremented; None fills all of `target`. Returns whether anything was fetched.

        A source the hub has not named yet (its catalog did not answer: dtype_pending)
        is LEFT for a later pass: read on a guessed "scalar", a spectrum's ReadRaw
        answers nothing and the cache would mark the span filled with no scans, which
        then wins over the hub for good (the waterfall stayed empty there)."""
        dtype = self._dtype(src)
        if dtype is None:
            return False                              # not fetched, nothing marked
        local_cov = self.resolver.coverage(src, local_only=True)
        need = _subtract(_intersect(hub_cov, target), local_cov)
        did = False
        for a, b in self._chunks_near(need, head):
            if self.tc.nav != nav or (budget is not None and budget[0] <= 0):
                break
            if budget is not None and self.cache.full():
                break                                 # the backfill stops before the cap
            did = self._fetch_chunk(src, dtype, a, b) or did
            if budget is not None:
                budget[0] -= 1
        return did

    def _chunks_near(self, need, head) -> list:
        """Split `need` into ≤ chunk_s pieces ordered by distance from the head —
        AHEAD of the head first (the gate runway), then BEHIND (history), each
        nearest-first — so both the gate and the near-head display fill before far data."""
        chunks = []
        for a, b in need:
            c = a
            while c < b:
                d = min(c + self._chunk, b)
                chunks.append((c, d))
                c = d

        def _key(ab):
            a, b = ab
            if a >= head:                     # ahead of head → gate runway, nearest first
                return (0, a - head)
            if b <= head:                     # behind head → visible history, nearest first
                return (1, head - b)
            return (0, 0.0)                   # straddles the head
        chunks.sort(key=_key)
        return chunks

    def _source_watermark(self, head, hub_cov, local_cov):
        """How far play may advance for THIS source before it would outrun buffered
        hub data: the nearest point after `head` the HUB covers but the LOCAL tiers
        (incl. the cache) do not — an unfilled hub gap. Nothing ahead → free (now).

        A source with NO hub coverage returns None — it does NOT gate the hub buffer.
        The gate exists to hold play until HUB history is cached; a derived (processor
        output), local-only, offline, or image source has nothing on the hub to wait
        for, so letting it gate pins play at the head forever (the 'always buffering,
        never advancing' bug — dashboard.source_keys feeds ALL sources here, most not
        hub-backed). A transient coverage RPC failure is not conflated with this:
        `_fetch_coverage_blocking` returns the LAST-KNOWN intervals on failure, so a
        genuinely-hub-backed source keeps gating on its cached (non-empty) coverage."""
        if not hub_cov:
            return None                       # not hub-backed → does not gate the buffer
        unfilled = [iv for iv in _subtract(hub_cov, local_cov) if iv[1] > head]
        if unfilled:
            return max(head, min(a for a, _b in unfilled))
        return self._now()                    # confirmed nothing to fetch ahead → free

    def _fetch_chunk(self, src, dtype, a, b) -> bool:
        """Fetch [a,b] from the hub into the cache. Uses the STRICT hub read that
        RAISES on an RPC failure, so we distinguish two empties that must be handled
        oppositely (§12.1): a genuine no-data range (empty result, no error) is
        MARKED covered so play advances across it with a NaN break — not marking it
        would freeze playback forever at any real sub-30 s recording gap; a transient
        FAILURE raises → NOT marked → retried, so it can't mask real hub data.
        Returns whether the range is now cached (advance) vs must be retried."""
        try:
            if dtype == "trace":
                self.cache.add_trace(src, self._hub_read_trace(src, a, b), a, b)
            else:
                t, v = self._hub_read(src, a, b)
                self.cache.add_scalar(src, t, v, a, b)
                if len(t):
                    ext = (float(np.min(t)), float(np.max(t)))
                    with self._filled_lock:
                        self._filled[src] = _merge(self._filled.get(src, []) + [ext])
            return True                               # success (incl. genuine empty)
        except Exception:                             # noqa: BLE001 — RPC failure → retry
            log.debug("prefetch %s[%.1f,%.1f] failed", src, a, b, exc_info=True)
            return False

    def _hub_read(self, src, a, b):
        return (getattr(self.hub, "read_raw_strict", None) or self.hub.read_raw)(src, a, b)

    def _hub_read_trace(self, src, a, b):
        return (getattr(self.hub, "read_raw_trace_strict", None)
                or self.hub.read_raw_trace)(src, a, b)

    def _hub_bulk_read(self, src, a, b):
        """The pin's read: the hub's paged bulk read (long per-page timeout) when
        it has one, else the strict read. Raises on a failure."""
        f = getattr(self.hub, "read_raw_bulk", None)
        return f(src, a, b) if f is not None else self._hub_read(src, a, b)

    def _hub_bulk_read_trace(self, src, a, b):
        f = getattr(self.hub, "read_raw_trace_bulk", None)
        return f(src, a, b) if f is not None else self._hub_read_trace(src, a, b)

    def _dtype(self, src) -> "str | None":
        """The hub's dtype for ``src`` (picks the trace or the scalar read), or None
        while it is a placeholder: the hub has not named the source yet
        (HubReadTier.dtype_pending — its catalog did not answer). A worker waits for
        the hub's FIRST catalog in source_dtype, never for a retry in its backoff."""
        f = getattr(self.hub, "source_dtype", None)
        try:
            dt = f(src) if f is not None else "scalar"
        except Exception:                             # noqa: BLE001
            return "scalar"
        pending = getattr(self.hub, "dtype_pending", None)
        try:
            if pending is not None and pending(src):
                return None
        except Exception:                             # noqa: BLE001 — a bug: use the dtype
            report(log, "prefetch dtype_pending", key=str(src))
        return dt

    # -- Phase 3: pin a window into the DURABLE store ------------------------
    def pin_sync(self, t0, t1, sources=None, epoch=None, progress=None,
                 should_stop=None) -> int:
        """Promote the hub's data over [t0,t1] into the local Zarr store so it
        survives a restart (the cache is RAM-only). The pinned epochs are stamped
        origin="hub", so the store-and-forward sync never uploads them back to
        the hub (they stay local, readable like any other). SYNCHRONOUS on the
        caller's thread — the app runs it as a TaskRunner task (§21.4: a finite,
        user-triggered durable job gets progress/cancel/exit-gating; the old
        fire-and-forget fd-pin daemon thread was killed MID-ZARR-WRITE at exit).
        Returns the number of sources that gained data. ``progress(frac, detail)``
        and ``should_stop()`` are optional cooperative hooks; a stop between
        sources keeps every completed source durable. A source that fails (a hub
        read error) is logged as a warning and skipped; the others still pin."""
        if self.store is None or self.hub is None:
            return 0
        srcs = list(sources or self.sources_fn() or [])
        self.pin_skipped = []
        # the pin writes each source's dtype into the durable store ONCE and for good:
        # if the hub has not named one yet, ask its catalog now (one blocking call on
        # this task's thread, past a failure's backoff); what it still does not name
        # is left out (_pin_source), never written as a guessed "scalar"
        pending = getattr(self.hub, "dtype_pending", None)
        settle = getattr(self.hub, "settle_catalog", None)
        if pending is not None and settle is not None:
            try:
                if any(pending(s) for s in srcs):
                    settle()
            except Exception:  # noqa: BLE001  # silent-ok: they stay pending; the pin leaves them out and says so
                log.debug("pin: the hub catalog could not be settled", exc_info=True)
        self._pin_seq += 1
        # UNIQUE per pin: appends within one epoch stay monotonic, and a re-pin never
        # tail-appends into an older epoch's array (§7.4). The wall-clock ms keeps it
        # unique across prefetchers too (one per hub connect, each counting from 1).
        ep = epoch or f"pin-{int(t0)}-{int(_time.time() * 1000)}-{self._pin_seq}"
        with self._pin_lock:                        # serialize: one durable writer
            n = 0
            for i, src in enumerate(srcs):
                if should_stop is not None and should_stop():
                    break                           # completed sources stay durable
                if progress is not None:
                    progress(i / max(1, len(srcs)), src)
                try:
                    n += 1 if self._pin_source(src, float(t0), float(t1), ep) else 0
                except Exception as exc:            # noqa: BLE001 — reported, skipped
                    log.warning("pin %s [%.3f, %.3f] failed: %s", src, float(t0),
                                float(t1), exc, exc_info=True)
        return n

    def _pin_source(self, src, t0, t1, epoch) -> bool:
        store, dtype = self.store, self._dtype(src)
        if store is None:
            return False
        # only pin what the DURABLE store LACKS — idempotent (a re-pin finds it
        # already durable and fetches nothing) and never duplicates an overlapping
        # local epoch (ZarrStore.read_raw concatenates epochs with no dedup).
        try:
            have = store.coverage(src)
        except Exception:                             # noqa: BLE001 — can't dedup safely →
            return False                              # ABORT rather than re-append blindly
        need = _subtract([(float(t0), float(t1))], have)
        if not need:
            return False
        if dtype is None:
            # the hub has not named the source: add_source would set a GUESSED dtype
            # once and for good (a spectrum kept as values: no waterfall offline, its
            # port a plain value). A source the store already holds keeps its own.
            if have:
                dtype = store.source_dtype(src)
            else:
                log.warning("pin %s skipped: the hub has not listed it yet", src)
                self.pin_skipped.append(src)
                return False

        def _fresh(t):                                # samples NOT already in the store —
            keep = np.ones(len(t), dtype=bool)        # a gap endpoint IS a real sample the
            for lo, hi in have:                       # hub re-reads, so filter it out
                keep &= ~((t >= lo) & (t <= hi))
            return keep

        wrote = False
        if dtype == "trace":
            store.add_source(src, dtype="trace")
            # each hub block is one config-epoch (its own swept axis); write each under
            # an epoch keyed by that axis, so append_traces never drops a differing-bin
            # block or binds one axis's scans to another's (§7.4). gen/last_x run ACROSS
            # all need-ranges — a per-range reset would collide two axes on the same key.
            # A block's fresh scans land in ONE append_traces write, not one per scan.
            gen, last_x = 0, None
            for a, b in need:
                for (bt, by, bx) in self._hub_bulk_read_trace(src, a, b):
                    bt = np.asarray(bt, dtype="f8")
                    bx = np.asarray(bx, dtype="f8")
                    if last_x is None or last_x.shape != bx.shape \
                            or not np.allclose(last_x, bx, rtol=1e-4, atol=1e-6):
                        gen += 1
                        last_x = bx
                    ep = f"{epoch}__t{gen}"
                    keep = _fresh(bt)
                    if keep.any():
                        store.append_traces(src, bt[keep], bx,
                                            np.asarray(by, dtype="f8")[keep], epoch=ep,
                                            origin="hub")
                        wrote = True
            return wrote
        store.add_source(src)
        for a, b in need:
            t, v = self._hub_bulk_read(src, a, b)
            if len(t):
                m = _fresh(np.asarray(t, dtype="f8"))
                if m.any():
                    store.append(src, np.asarray(t)[m], np.asarray(v)[m], epoch=epoch,
                                 origin="hub")
                    wrote = True
        return wrote
