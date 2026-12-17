"""ChartFeed — the single owner of chart curve-buffer writes (DESIGN §22, I-6).

Steps 1+2 of the §22.2 migration: the three query-draw paths (parked window
draw, zoom re-query, route backfill) live here, and `reconcile()` is THE entry
point for display-state changes — it derives the named LIVE|PARKED|PLAYING mode
(TimeContext.mode, I-8) once and makes every chart's ownership + drawn content
match it. Charts never decide ownership; per-key sets, `own` flags, and the
per-tick clear-on-Play calls are gone. The live bus feed still reaches panels
directly (that seam moves in step 3).

Collaborators are injected as zero-arg accessors because they are created in
stages during app startup and are None in degraded modes (no durable store,
headless); accessors also keep ChartFeed constructible in Qt-free tests.

I-13 — the asynchronous curve-result delivery invariant (DESIGN §22; it replaced
I-11 (1) "newest request wins" on 2026-12-15, after the v1.4.0 hub-load flicker).
Each curve has TWO request slots: BASE (the window envelope: a navigation's draw, a
route backfill, a prefetch-fill refresh, their retries) and DETAIL (the chart's
wanted view, the last settled pan/zoom, which ChartFeed holds per chart). A
window/zoom query result that lands after its submit (ReadService → GUI thread) is
applied only if:

1. it is the current request of ITS slot for that (panel, key) — checked on the GUI
   thread at delivery (`_seq`/`_win_req`), not only on the read worker. A request
   affects only its own slot (the ReadService key is per slot too), so a coarse base
   never cancels a finer detail. In the BASE slot the newest request wins. In the
   DETAIL slot one read is in flight per curve: a newer request waits as the slot's
   next (a newer one replaces it) and is sent when the one in flight lands or fails
   (unless it came back failed with a retry due: the retry reads the wanted view,
   I-14), so a drag on a slow hub still lands its reads (spliced over their own spans). A
   navigation (a reconcile that is forced or changes the mode) starts a new
   generation and drops every detail in flight or waiting;
2. an UN-OWNED result (LIVE reset, PLAYING backdrop, LIVE/PLAYING route backfill,
   LIVE zoom) never overwrites samples newer than its own last sample: buffered
   samples past the envelope's end (the live tail, or advance() slices that landed
   while it was in flight) are kept — `set_window_curve(..., keep_newer=True)`; and
3. an OWNED (PARKED) result additionally requires the key to still be query-owned
   (the feed is gated off for owned keys).

I-12 — "never less". A result is SPLICED over its own span (`set_window_curve(...,
span=, keep=)`), never over the whole curve, so a zoom or pan never removes what the
chart drew outside the new view. Only a navigation's base draw (onto a buffer
clear_history just emptied, or the pause redraw) and a new route's first draw
replace the whole curve. A base result never overwrites the span of a detail drawn
in this generation, a detail never overwrites a FINER detail (a zoom-out's wider
view is read coarser), and no result overwrites a span its own read failed to serve.

The PARKED display spec (I-13 phase B, I-15): a navigation frames each chart on
exactly the window (ChartPanel.frame_window) and that is its view; the BASE reads the
window united with the view widened by one view width each side (never past now) at
up to 3x the pixel budget, the DETAIL the view and one view width each side at the
view's density, and a gesture re-asks the base when the view nears its span — so a
drag past the window edge finds data drawn. A pause (no navigation) holds each
chart's X where it is and that is its view; 'A' frames the window again
(ChartPanel.frame_target); entering PLAYING puts a held X the user left alone back
on autorange, so the chart follows the playhead. The parked reads bracket their edges
(the sample just outside each one, never across a real gap; _clip keeps it). Each
chart's window and its view with a quarter view width each side (their union, not
the base span's hull) are published as `prefetch_spans` for the playback
prefetcher's full-resolution backfill, with the curves drawn there
(`prefetch_keys`: no trace, no gauge-only value). LIVE and
PLAYING read exactly the window (a LIVE zoom its view). `view_spec=False` (the
recording plot export) turns the parked spec and the loading band off: it draws
exactly its window, as before.

I-14 — failure is not data. The display read is Resolver.query_display (through
ReadService.query_display): a span a failing tier could not serve (a hub Query error,
a hub coverage not known) keeps what the curve showed there, and the read is retried
with backoff (`later`, the app's QTimer.singleShot) from the CURRENT spec — the base
span for a base, the wanted view for a detail. After the last retry the curve is
marked "failed to load" (ChartPanel.set_load_state), its drawing still kept; a slot
so marked gets ONE more attempt on each prefetch fill (and its base on a gesture's
first step), a success clearing the mark. One retry read is in flight per feed (a
hung hub keeps at most one read worker on retries). A prefetch fill is not
navigation: `refresh(filled)` re-requests a base only where the fill can change it
(never drawn, failed, drawn empty with its source filled, or drawn with filled data
it does not show — _base_stale) and leaves the other curves alone; filled data a
detail piece does not show is read by the detail again as well (_late_detail). Each slot's
request in flight (less what it already served) and the spans a failed
read did not serve reach the panel as its loading band (ChartPanel.set_pending):
"loading", then "failed" once the retries ran out, only where nothing is drawn. Only
a span a read FAILED to serve breaks the line; a request in flight never does (I-12:
a zoom between two drawn samples keeps the segment joining them until it lands).

The live and play ticks trim the panels behind the sliding window through
`trim_live()` as well (I-6): a chart whose X the user holds (a pan or zoom switched
its X autorange off) keeps one view width left of its view, so a LIVE zoom into the
past is not cut away again on the next tick (I-12).

Every envelope is clipped to its request's t1 before it is handed over.

A request's callbacks hold its panel WEAKLY: a read worker drops them, and a panel
whose last reference went with them would be finalised on that worker thread (its
Qt objects destroyed off the GUI thread, which crashes Qt later). A panel gone
before delivery is simply not drawn.

`draws_pending()` counts the window/zoom draws still in flight (one per (panel, key,
slot), closed by the current result or by a failed read) and the retries scheduled,
so a caller that must see the charts complete — the recording plot export — can wait
for them; `failed_reads()` then names what a read could not serve (the export fails
on it instead of writing an incomplete plot).

I-16 — completeness (ui/chartcomplete.py). `on_change(panel)` is told of every change
of a chart's read state (a request sent or waiting, a read's outcome, a navigation);
`checked_keys(panel)` names the curves the check counts — PARKED the query-owned
ones, LIVE the stored curves of a chart whose X the user holds (a zoom or pan, or a
linked sibling's), which its gesture re-queried under the live tail, and none on a
chart following the live edge or playing; `read_state(panel, key)` hands out a
curve's reads in flight, the spans its reads served and failed to serve and when its
last read settled (by `clock`, the check's clock too), `asked_until(panel)` the
"now" of the chart's last navigation or gesture (LIVE: the live edge its reads
stopped at). `reread()` reads a curve's missing stretches again and `retry()` gives a
chart's failed reads a fresh retry chain (the badge's "Incomplete — retry"), LIVE
through the LIVE reads (un-owned, under the tail), never the parked owned window.
"""

from __future__ import annotations

import logging
import time
import weakref

import numpy as np

from ..core.reading import Reading
from ..core.trace import Trace
from ..store.intervals import merge as _merge
from ..store.intervals import subtract as _subtract
from ..store.replay import Mode

_BACKFILL_POINTS = 4000
# I-14: a failed chart read is retried after these delays (ms), then marked "failed to
# load". The first retry is quiet (no label): a hiccup that heals on it shows nothing.
_RETRY_MS = (250, 1000, 4000)
_BASE, _DETAIL = "base", "detail"            # the two request slots of a curve (I-13)
# I-15: the playback prefetcher backfills each parked chart's window and its view with
# this fraction of a view width each side (the base READ reaches a whole view width
# past the view: one pixel-budgeted Query; a full-resolution backfill of that margin
# tripled the hub ReadRaw traffic of every Timeline load).
_PREFETCH_MARGIN = 0.25

log = logging.getLogger("ferrodac")


def _clip(res, t1, bracket=False):
    """The query envelope up to the request's t1 (defensive: I-13 (2) keeps the
    buffered samples past the envelope's last x, so that edge must not overshoot).
    ``bracket`` (an owned, bracketed read, I-15) keeps the ONE sample (envelope
    bucket) past t1 the read added so the line reaches the right edge."""
    x = np.asarray(res[0], dtype="f8")
    y = np.asarray(res[1], dtype="f8")
    keep = ~(x > t1)                       # NaN gap markers pass; the panel strips them
    if bracket:
        after = np.isfinite(x) & (x > t1)
        if after.any():
            keep |= np.isfinite(x) & (x == x[after].min())
    return x[keep], y[keep]


def _minus(span, cuts):
    """``span`` (a, b) less the ``cuts`` [(a, b), ...] → the sub-spans left, in order
    (empty when the cuts cover it)."""
    out = [span]
    for ca, cb in cuts:
        nxt = []
        for lo, hi in out:
            if cb <= lo or ca >= hi:
                nxt.append((lo, hi))                 # untouched
                continue
            if ca > lo:
                nxt.append((lo, ca))
            if cb < hi:
                nxt.append((cb, hi))
        out = nxt
    return out


_PIECES = 64           # detail pieces remembered per curve (the coarsest go first)


def _pieces_after(pieces, served, sec):
    """A curve's detail pieces [(a, b, seconds per point)] once a detail read at
    ``sec`` was drawn over the ``served`` spans: what those spans held before is
    gone, they hold the new read now; neighbouring pieces of one density merge."""
    out = [(lo, hi, r) for a, b, r in pieces for lo, hi in _minus((a, b), served)]
    out += [(float(a), float(b), float(sec)) for a, b in served]
    out.sort()
    merged: list = []
    for a, b, r in out:
        if merged and merged[-1][2] == r and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b), r)
        else:
            merged.append((a, b, r))
    if len(merged) > _PIECES:
        merged = sorted(sorted(merged, key=lambda p: p[2])[:_PIECES])
    return merged


def _unpack(res, t1, bracket=False):
    """A display read's ``(x, y, failed)`` → the envelope clipped to t1 (see _clip) and
    the spans its read failed to serve (I-14); a plain ``(x, y)`` (a headless read)
    has none."""
    x, y = _clip(res, t1, bracket)
    failed = [(float(a), float(b)) for a, b in res[2]] if len(res) > 2 else []
    return x, y, failed


class ChartFeed:
    def __init__(self, panels, resolver, reads, time_context, replay, later=None,
                 view_spec: bool = True, port_dtype=None, routed=None):
        self._panels = panels           # () -> iterable of dashboard panels
        # (key) -> the source port's dtype ('trace', 'float', …) or None: what the live
        # descriptor or the historic catalog says, the route backfill's evidence while
        # the hub's catalog has not named the source yet; (key) -> the sink keys the
        # source is routed to (a display's is its panel id). Both None: no evidence,
        # every route counts as still routed.
        self._port_dtype = port_dtype
        self._routed = routed
        # source key -> {id(panel)}: routes backfilled as scalars while the hub could
        # still name the source a trace (dtype_pending); recheck_dtypes() backfills
        # them again once its catalog does
        self._dtype_wait: dict[str, set[int]] = {}
        self._resolver = resolver       # () -> Resolver | None
        self._reads = reads             # () -> ReadService | None
        self._tc = time_context         # () -> TimeContext | None
        self._replay = replay           # () -> ReplayController | None
        self._later = later             # (ms, fn): a GUI-thread single-shot for the I-14
        #                                 retries; None (tests, the plot export) = no retry
        # I-13/I-15 for a PARKED chart: a navigation frames it on the window, its base
        # and detail reach one view width past the view, the reads bracket the edges.
        # The recording plot export passes False: it frames its own copies and draws
        # exactly the recording's window, as it always did.
        self._view_spec = bool(view_spec)
        self._last_mode: Mode | None = None
        self._is_derived = lambda key: False         # set by attach()
        # I-13 (1): the newest request per (id(panel), key, slot). A result whose seq
        # no longer matches was superseded in its slot and is dropped at delivery.
        self._seq = 0
        self._win_req: dict[tuple[int, str, str], int] = {}
        # The display spec beyond (mode, window) and each curve's read state, all
        # reset by a navigation (_new_generation): the wanted view per chart (the
        # last settled pan/zoom, I-13), the pieces each curve's details SERVED with
        # their seconds per point (a base result keeps them all, a coarser detail the
        # finer ones, I-12), the curves whose base drew data (refresh() leaves them
        # alone), consecutive failed reads per slot and the retries scheduled (I-14).
        self._gen = 0
        self._view: dict[int, tuple[float, float]] = {}
        self._detail_span: dict[tuple[int, str], list[tuple[float, float, float]]] = {}
        self._base_ok: set[tuple[int, str]] = set()
        self._late_due: set[tuple[int, str]] = set()
        self._fails: dict[tuple[int, str, str], int] = {}
        self._retry_due: set[tuple[int, str, str]] = set()
        self._retry_read: tuple | None = None       # (tag, seq): the retry read in flight
        # PARKED: the base span each chart's curves were last asked for (the view's
        # margin is grown from it, I-13), the span of each slot's newest request and
        # the spans its last read failed to serve (the loading band, I-14), and the
        # base spans the playback prefetcher keeps cached with the curves they are
        # drawn for (rebound, never mutated: the prefetch worker reads them).
        self._base_req: dict[int, tuple[float, float]] = {}
        self._pf_req: dict[int, list] = {}
        self._inflight: dict[tuple[int, str, str], tuple[float, float]] = {}
        self._next_detail: dict[tuple[int, str, str], tuple] = {}
        self._detail_req: dict[int, tuple] = {}     # per chart: its last detail request
        self._failed_spans: dict[tuple[int, str, str], list] = {}
        self._served: dict[tuple[int, str, str], list] = {}
        self.prefetch_spans: tuple = ()
        self.prefetch_keys: frozenset = frozenset()
        # I-16 (ui/chartcomplete.py): `on_change(panel)` is told whenever a chart's read
        # state changed; per curve the monotonic time its last read settled, per chart
        # "now" at its last navigation or gesture (data stamped later is not expected
        # yet: a parked chart at the live edge is never "loading" what arrives after)
        self.on_change = None
        self.clock = time.monotonic                  # the settle stamps' clock (a test's
        #                                              frame clock replaces it)
        self._settled_at: dict[tuple[int, str], float] = {}
        self._detail_failed: dict[tuple[int, str, str], list] = {}   # the last detail's
        #   failed spans as it failed them: a detail reads the wanted view at its density,
        #   so what an earlier (coarser) read drew there does not make its failure good
        self._spec_now: dict[int, float] = {}
        # LIVE, per chart whose X a gesture holds: the stored curves that gesture
        # re-queried under the live tail (on_chart_zoom), plus a curve routed or
        # first drawn onto it since — what the check counts there (checked_keys). A
        # set lookup, as PARKED's _query_owned: recomputing _stored_keys took the
        # store's lock (ZarrStore.has, source_dtype) on the GUI thread for every
        # hub-only curve on every check, tick and drag frame; it also dropped those
        # curves (badge, summary, strip) when the hub was disconnected.
        self._live_keys: dict[int, set[str]] = {}
        # advance() pump (PLAYING slices, off the GUI thread): one read in flight
        # per generation; `_adv_range` accumulates what the playhead walked
        # meanwhile; `_adv_trace` caches _is_trace per play session. _adv_reset()
        # (from reconcile) starts a new generation and drops in-flight results.
        self._adv_gen = 0
        self._adv_busy = False
        self._adv_range: tuple[float, float] | None = None
        self._adv_trace: dict[str, bool] = {}

    def draws_pending(self) -> int:
        """Window/zoom draws submitted and not yet settled: one per (panel, key, slot)
        whose newest request has neither delivered nor failed (I-13 (1) keeps exactly
        that entry), plus the retries scheduled (I-14). Zero in the synchronous (no
        ReadService) path."""
        return len(self._win_req) + len(self._retry_due)

    def cancel_pending(self) -> None:
        """Forget every window/zoom draw in flight and every retry scheduled: a result
        that lands later is no longer the newest in its slot, so it is dropped at
        delivery (I-13 (1)) without touching the panel, and a retry that fires finds
        a new generation. For a feed whose panels are about to be deleted (the
        recording plot export's off-screen copies)."""
        self._win_req.clear()
        self._retry_due.clear()
        self._inflight.clear()
        self._next_detail.clear()
        self._gen += 1

    # -- feed streams (DESIGN §22 steps 3+4) ---------------------------------------
    def attach(self, live_bus, playback_bus=None, is_derived=None) -> None:
        """Wire the two feed streams through this single forwarding point (I-6/I-7/I-9):

        - ENGINE bus → panels, only while mode is LIVE (the live tail is a LIVE-mode
          optimization; a parked/playing chart shows its historic window and live
          acquisition must not pollute it — the gate the old _on_live provided).
        - Playback bus → panels, filtered to DERIVED readings and TRACES. Raw
          historic scalars never reach a panel: parked curves are query-drawn,
          playing curves append via advance() — the re-stream serves PROCESSORS
          (I-9) and waterfall/spectrum trace displays.

        In degraded mode (no durable store) there is no playback bus, no
        TimeContext, and the engine feeds everything, exactly as before. An
        off-screen feed (the recording plot export) passes live_bus=None: it shows
        a past window only, so no live tail."""
        self._is_derived = is_derived or (lambda key: False)
        if live_bus is not None:
            live_bus.subscribe(self._forward_live)
        if playback_bus is not None and playback_bus is not live_bus:
            playback_bus.subscribe(self._forward_playback)

    def _forward_live(self, batch) -> None:
        tc = self._tc()
        if tc is not None and not tc.following:
            return                                   # parked/playing: live stays out
        self._deliver(batch)

    def _forward_playback(self, batch) -> None:
        filt = [r for r in batch
                if isinstance(r.value, Trace) or self._is_derived(r.key)]
        if filt:
            self._deliver(filt)

    def _deliver(self, batch) -> None:
        """Fan a batch to every display panel's feed — the same per-sink isolation
        the Bus gives inline subscribers (one bad panel never starves the rest)."""
        for panel in self._panels():
            feed = getattr(panel, "feed", None)
            if feed is None:
                continue                             # input widgets have no feed
            try:
                feed(batch)
            except Exception:                        # noqa: BLE001 — panels isolated
                log.debug("panel feed failed", exc_info=True)

    def advance(self, seg0: float, seg1: float) -> None:
        """PLAYING: the playhead walked prev→new front — append the newly-entered
        slice to each chart's stored scalar curves through the owner (§22 step 4:
        raw re-stream data no longer reaches panels; this is the ONE raw path into
        a playing chart). Synthetic Readings go through feed() so conversion, σ
        lanes, and the monotonic guard apply unchanged.

        The slice reads are NOT cheap (each read_raw partitions every local tier's
        coverage before reading; measured 35-259 ms per 50 ms tick for 4 curves),
        so with a ReadService they run off the GUI thread as a single-flight
        pump: this extends the pending range and submits it only when no read is
        in flight; each delivery submits whatever accumulated meanwhile. The
        playhead never waits: the chart tail trails it by at most one read.
        Headless (no ReadService) reads synchronously, as before."""
        resolver, replay = self._resolver(), self._replay()
        if resolver is None or replay is None or seg1 <= seg0:
            return
        if self._reads() is None:                    # headless/tests: synchronous
            self._advance_sync(resolver, replay, seg0, seg1)
            return
        rng = self._adv_range
        self._adv_range = (seg0, seg1) if rng is None \
            else (min(rng[0], seg0), max(rng[1], seg1))
        if not self._adv_busy:
            self._adv_submit()

    def _advance_sync(self, resolver, replay, seg0, seg1) -> None:
        """advance() without a ReadService: read and feed each slice inline."""
        for panel in self._panels():
            if not hasattr(panel, "set_window_curve"):
                continue                             # not a scalar chart
            feed = getattr(panel, "feed", None)
            if feed is None:
                continue
            for key in panel.curve_keys():
                # LOCAL tiers only: this runs per play tick (20 Hz) — the hub
                # tier's networked coverage/read (4 s timeout) must be
                # unreachable from here. A hub-only curve simply doesn't
                # advance point-by-point; the next park/render draws it whole.
                if replay.playback._is_trace(key) \
                        or not resolver.knows(key, local_only=True):
                    continue                         # traces ride the re-stream
                try:
                    t, v = resolver.read_raw(key, seg0, seg1, local_only=True)
                except Exception:                    # noqa: BLE001 — one bad curve
                    continue
                if not len(t):
                    continue
                dev, _, src = key.rpartition("/")
                feed([Reading(dev, src, float(t[i]), float(v[i]))
                      for i in range(len(t))])

    def _adv_submit(self) -> None:
        """Submit the accumulated range as ONE pool read covering every chart's
        stored scalar keys. The ticket key ('chart-advance', gen, lo) is unique
        (ranges are contiguous and move forward within a generation), so the
        ReadService never supersedes a slice — dropping one would leave a hole
        the monotonic guard can never refill."""
        reads, resolver, replay = self._reads(), self._resolver(), self._replay()
        rng, self._adv_range = self._adv_range, None
        if rng is None or reads is None or resolver is None or replay is None:
            return
        keys = list(dict.fromkeys(                   # GUI thread: panels are Qt objects
            k for panel in self._panels()
            if hasattr(panel, "set_window_curve")
            and getattr(panel, "feed", None) is not None
            for k in panel.curve_keys()))
        if not keys:
            return
        lo, hi = rng
        gen, trace = self._adv_gen, self._adv_trace
        is_trace = replay.playback._is_trace

        def work():                                  # read pool: no panel access
            out = {}
            for key in keys:
                try:
                    tr = trace.get(key)
                    if tr is None:                   # once per key per play session
                        tr = trace[key] = bool(is_trace(key))
                    # traces ride the re-stream. LOCAL tiers only, as in the sync
                    # path: a networked hub read (4 s timeout) would hold the tail
                    # back by the RPC and tie up a pool worker every tick; a
                    # hub-only curve is drawn whole by the next park/render.
                    if tr or not resolver.knows(key, local_only=True):
                        continue
                    t, v = resolver.read_raw(key, lo, hi, local_only=True)
                except Exception:                    # noqa: BLE001 — one bad curve
                    continue
                if len(t):
                    dev, _, src = key.rpartition("/")
                    out[key] = [Reading(dev, src, float(t[i]), float(v[i]))
                                for i in range(len(t))]
            return out

        self._adv_busy = True
        try:
            reads.call(work, key=("chart-advance", gen, lo),
                       on_result=lambda res: self._adv_done(gen, res),
                       on_error=lambda exc: self._adv_done(gen, {}))
        except Exception:                            # noqa: BLE001 — pool shut down
            self._adv_busy = False
            log.debug("chart advance read not submitted", exc_info=True)

    def _adv_done(self, gen, res) -> None:
        """A slice read landed (GUI thread). Dropped if a reset started a new
        generation since submit (that generation owns the busy flag now);
        otherwise fan each key's Readings out to the charts showing it, then
        submit what the playhead walked meanwhile."""
        if gen != self._adv_gen:
            return                                   # navigated / mode flipped since submit
        self._adv_busy = False
        if res:
            for panel in self._panels():
                if not hasattr(panel, "set_window_curve"):
                    continue
                feed = getattr(panel, "feed", None)
                if feed is None:
                    continue
                batch = [r for key in panel.curve_keys() for r in res.get(key, ())]
                if not batch:
                    continue
                try:
                    feed(batch)
                except Exception:                    # noqa: BLE001 — panels isolated
                    log.debug("chart advance feed failed", exc_info=True)
        if self._adv_range is not None:
            self._adv_submit()

    def _adv_reset(self) -> None:
        """Start a new advance generation: in-flight slice reads are dropped at
        delivery, the pending range and the _is_trace cache are discarded."""
        self._adv_gen += 1
        self._adv_busy = False
        self._adv_range = None
        self._adv_trace = {}                         # a new dict: in-flight work keeps its own

    # -- the sliding window's trim (I-6/I-7) -------------------------------------
    def trim_live(self, t0: float) -> None:
        """The live tick (LIVE following) and the play tick slide the window: each
        panel drops what it buffered before the window start `t0`
        (Widget.trim_to), through the owner of the curve buffers (I-6). A chart whose
        X the user holds (a pan or zoom, or a linked sibling's, switched its X
        autorange off: ChartPanel.held_x_range) keeps one view width left of its
        view as well: it trims at min(t0, view left - view width). A LIVE zoom into
        the past draws that history (on_chart_zoom); trimming it at t0 on the next
        500 ms tick made it vanish on every tick and come back on every settle.
        While the view is held the cut stays put as the tail appends, so that chart
        buffers like the default grow mode (bounded by the CurveBuffer cap and its
        in-place decimation) until 'A' or a navigation puts X back on autorange —
        not a leak. A chart following on autorange, and every other panel, trims at
        t0 as before."""
        for panel in self._panels():
            cut = t0
            held = getattr(panel, "held_x_range", None)
            try:
                view = held() if held is not None else None
                if view is not None and view[1] > view[0]:
                    cut = min(t0, view[0] - (view[1] - view[0]))
                panel.trim_to(cut)
            except Exception:                        # noqa: BLE001 — panels isolated
                log.debug("panel trim failed", exc_info=True)

    # -- route backfill (#8) ---------------------------------------------------
    def backfill_route(self, source_key: str, panel) -> None:
        """A source was just routed onto a display → backfill it from its recorded history
        over the CURRENT window, so the display shows the existing data instead of starting
        live from the click moment (#8). Delivered DIRECTLY to that panel (not the shared
        replay bus) so panels already showing this source aren't double-fed.

        Every DATA read (query / query_trace) is ASYNC via ReadService (§21.4), off the
        calling (GUI) thread. This fires per display route, including import_layout
        restores and device rebinds, and the query is hub-capable: run inline it cost
        64-608 ms per route (a 4 s RPC timeout on a stalled hub). The one synchronous
        resolver touch left is the dtype lookup behind `playback._is_trace` (trace vs
        scalar path): cache only, never an RPC on this thread (the hub tier's catalog is
        fetched in the background; a project switch on an overloaded hub stalled the GUI
        49 s with one blocking ListSources per route). While the hub has not named the
        source, the source port's dtype (the live descriptor, the historic catalog) is
        the evidence, else it backfills as a scalar and is remembered: when the catalog
        lands and calls it a TRACE, recheck_dtypes() backfills the route again. Until the
        result lands the chart shows its legend entry plus the live tail (LIVE) or nothing
        (PARKED); a value display keeps what it showed (a new readout: its placeholder).

        - Charts: ownership is assigned synchronously (PARKED → the query owns the curve,
          so the feed gate is right at once; a DERIVED key — processor output, never
          stored — stays on the feed path), then the pixel-budgeted min/max envelope is
          requested through `_query_window_curve` — the same BASE slot as the parked
          window draw, so a later reconcile supersedes it, and delivery follows I-13:
          owned results replace the curve, un-owned ones (LIVE/PLAYING) land under the
          newer buffered samples.
        - Value displays (7-seg, bars): only the window's LAST sample is fed; their feed's
          per-key time guard keeps a newer live value that arrived meanwhile.
        - Traces: a bounded full read (≤400 scans).

        Headless (no ReadService): every path reads synchronously from the LOCAL tiers
        only. No-op with no store / no feed target."""
        replay, resolver, tc = self._replay(), self._resolver(), self._tc()
        if (replay is None or resolver is None
                or tc is None or not hasattr(panel, "feed")):
            return
        t0, t1 = tc.window
        try:
            if self._route_is_trace(source_key, panel, replay):
                waits = self._dtype_wait.get(source_key)
                if waits is not None:                # backfilled as a trace now:
                    waits.discard(id(panel))         # recheck_dtypes has nothing to redo
                # ASYNC (ReadService): the full trace read blocked the GUI for the
                # whole zarr read during a project load (watchdog: 1.8 s locally,
                # worse on the lab box). Off-thread it may also wait on the hub —
                # so a hub-only trace now backfills too (the old local_only existed
                # ONLY because this was synchronous). Scans are bounded (~400) and
                # the waterfall bins by absolute time, so late delivery interleaving
                # with live scans is order-safe.
                reads = self._reads()
                if reads is None:              # headless/tests: bounded sync read
                    readings = replay.playback.read_window([source_key], t0, t1,
                                                           local_only=True)
                    if readings:
                        panel.feed(readings)
                    return
                dev, _, src = source_key.rpartition("/")

                def _deliver(blocks, panel=panel, dev=dev, src=src):
                    readings = [Reading(dev, src, float(t[j]), Trace(x=x, y=Y[j]))
                                for (t, Y, x) in blocks for j in range(len(t))]
                    try:
                        if readings:
                            panel.feed(readings)
                    except RuntimeError:       # the panel was removed before the
                        pass                   # read landed — nothing to draw on
                reads.query_trace(source_key, t0, t1, max_scans=400,
                                  key=("backfill-trace", source_key),
                                  on_result=_deliver)
                return
            if hasattr(panel, "set_window_curve"):
                # ONE envelope representation end-to-end (§22 I-10): draw the same
                # min/max polyline the parked/zoom paths use. The old midline
                # collapse halved every spike, so the identical data showed a
                # different amplitude depending on which path drew it. Ownership
                # follows the mode, exactly like reconcile: PARKED → the query owns
                # the new curve (feed skips it); LIVE/PLAYING → un-owned (I-13 (2)):
                # samples already buffered past the envelope's end are kept, and the
                # tail / play slices append on top. A DERIVED key (processor output,
                # never stored) stays on the feed path even PARKED — the synchronous
                # stand-in for the old "no data → not owned" check, which needed the
                # read itself.
                owned = (tc.mode is Mode.PARKED
                         and not self._is_derived(source_key))
                self._hook_frame(panel)
                if owned:
                    panel.set_query_owned(panel._query_owned | {source_key})
                held = self._live_keys.get(id(panel))
                if (held is not None and tc.mode is Mode.LIVE
                        and self._stored_keys(panel, resolver, replay, [source_key])):
                    # I-16: a curve routed onto a chart whose X a LIVE gesture holds
                    # is checked there too, as PARKED owns it; its view is drawn by
                    # the check's re-read of what it misses (reread: the LIVE detail)
                    held.add(source_key)
                self._forget_curve(panel, source_key)                   # a new route
                a, b, mp = self._base_spec(panel, tc, owned)
                self._query_window_curve(panel, source_key, a, b, mp, owned)
                return
            # non-chart value displays (7-seg, bars): only the latest value is shown
            dev, _, src = source_key.rpartition("/")

            def _latest(res, panel=panel, dev=dev, src=src):
                from ..store.decimate import envelope_midline
                x, y = _clip(res, t1)
                ok = np.isfinite(x)                  # drop NaN gap markers
                # the last bucket's (min, max) pair → its mid value, as before
                x, y = envelope_midline(x[ok][-2:], y[ok][-2:])
                if not len(x):
                    return
                try:
                    panel.feed([Reading(dev, src, float(x[-1]), float(y[-1]))])
                except RuntimeError:                 # the panel was removed before
                    pass                             # the read landed

            reads = self._reads()
            if reads is None:                        # headless/tests: sync, LOCAL only
                _latest(resolver.query(source_key, t0, t1, _BACKFILL_POINTS,
                                       local_only=True))
                return

            def _failed(exc, key=source_key):
                log.debug("route backfill failed for %s: %s", key, exc)
            reads.query(source_key, t0, t1, _BACKFILL_POINTS,
                        key=("backfill-val", id(panel), source_key),
                        on_result=_latest, on_error=_failed)
        except Exception as exc:                    # noqa: BLE001 — never break a route
            log.debug("route backfill failed for %s: %s", source_key, exc)

    def _route_is_trace(self, key, panel, replay) -> bool:
        """backfill_route's trace-or-scalar choice, from caches only: the reader's
        dtype (local store, prefetch cache, the hub's catalog), else the source port's
        (the live descriptor). A scalar answer the hub may still overturn
        (Resolver.dtype_pending) is remembered for recheck_dtypes."""
        if replay.playback._is_trace(key):
            return True
        port = self._port_dtype
        try:
            if port is not None and port(key) == "trace":
                return True
        except Exception:                            # noqa: BLE001 — no evidence
            log.debug("port dtype of %s unavailable", key, exc_info=True)
        pending = getattr(replay.playback, "dtype_pending", None)
        if pending is not None and pending(key):
            self._dtype_wait.setdefault(key, set()).add(id(panel))
        return False

    def recheck_dtypes(self) -> None:
        """The hub's catalog landed (GUI thread): every route backfilled as a scalar
        while the hub could still name its source a TRACE, and that the catalog now
        does, is backfilled again, so a waterfall restored before the catalog gets
        its history. A route the catalog settled otherwise is forgotten; one it still
        does not name keeps waiting; a removed panel or route is dropped. No replay
        (being rebuilt): every route keeps waiting for the next catalog."""
        if not self._dtype_wait:
            return
        replay = self._replay()
        if replay is None:
            return
        wait, self._dtype_wait = self._dtype_wait, {}
        pending = getattr(replay.playback, "dtype_pending", None)
        panels = {id(p): p for p in self._panels()}
        for key, pids in wait.items():
            live = [panels[i] for i in pids if i in panels]
            routed = self._routed
            if routed is not None:
                try:
                    sinks = set(routed(key))
                except Exception:                    # noqa: BLE001 — treat as unrouted
                    sinks = set()
                live = [p for p in live if getattr(p, "panel_id", None) in sinks]
            if not live:
                continue
            if replay.playback._is_trace(key):
                for panel in live:
                    self.backfill_route(key, panel)  # the trace path now
            elif pending is not None and pending(key):
                self._dtype_wait.setdefault(key, set()).update(id(p) for p in live)

    # -- reconcile: THE display-state entry point (DESIGN §22 I-8) ---------------
    def reconcile(self, force: bool = False) -> None:
        """Derive the named mode ONCE and make every chart match it.

        - LIVE:    the feed owns every curve. On a reset (force=True — go-live or
                   the grow tail dragged back), draw the window's historic envelope
                   UN-OWNED so feed() keeps appending the live tail on top (the
                   feed monotonicity guard drops the overlap; a tail that landed
                   while the query was in flight is kept — I-13 (2)).
        - PARKED:  the query owns each STORED SCALAR curve (derived / trace /
                   unrecorded keys stay on the feed path): assign ownership, then
                   draw pixel-budgeted envelopes.
        - PLAYING: the feed owns every curve again (release ownership so the play
                   slices from advance() append). The window's historic envelope is
                   REDRAWN un-owned so the whole selected window stays visible with
                   the playhead sweeping across it. This redraw is essential: since
                   §22 step 4 the re-stream no longer refeeds raw scalars, so nothing
                   else rebuilds the backdrop — without it, hitting Play blanked the
                   chart down to the sliver advance() had swept forward.

        Cheap when nothing changed: transport ticks call this every frame and it
        no-ops unless the mode flipped or force=True (navigation: the reset path —
        window or sources changed, so owned curves must redraw). Either one also
        resets the advance() pump: a play slice read in flight is dropped when it
        lands, so it can never append to the redrawn view; and it starts a new
        generation (I-13): zoom details in flight and scheduled retries are dropped,
        the wanted views and read states start over. A prefetch fill is NOT this
        path (see refresh())."""
        tc = self._tc()
        if tc is None:
            return
        mode = tc.mode
        changed = mode is not self._last_mode
        self._last_mode = mode
        if not changed and not force:
            return
        self._adv_reset()
        self._new_generation()
        if changed:
            # Marker density is review-time UI: while live-following, panels keep a
            # SMALL materialized marker set with no labels (the view transform
            # changes every advance and every scene item pays per-paint geometry —
            # the overnight watchdog's dominant classes); parked/playing gets the
            # full budget + labels. See Panel.live_follow.
            follow = mode is Mode.LIVE
            for panel in self._panels():
                if getattr(panel, "live_follow", None) is not None \
                        and panel.live_follow != follow:
                    panel.live_follow = follow
                    t = getattr(panel, "_marker_win_timer", None)
                    if t is not None:
                        t.start()                    # charts: re-sync on the throttle
                    elif hasattr(panel, "_sync_markers"):
                        try:
                            panel._sync_markers()    # waterfalls: direct (cheap diff)
                        except Exception:            # noqa: BLE001 — display-only
                            pass
        if mode is Mode.PARKED:
            self._draw_windows(tc, owned=True, frame=force)
        else:
            for panel in self._panels():
                if hasattr(panel, "set_query_owned"):
                    panel.set_query_owned(())        # release → clears released bufs
                if mode is Mode.PLAYING and changed and self._view_spec:
                    # a parked frame the user left alone goes back on X autorange,
                    # so the chart follows the playhead as before the frame (I-15)
                    release = getattr(panel, "release_hold", None)
                    if release is not None:
                        try:
                            release()
                        except Exception:            # noqa: BLE001 — display-only
                            log.debug("chart X hold not released", exc_info=True)
            if mode is Mode.PLAYING or force:
                # Historic envelope drawn UNDER the appending tail: on every
                # PARKED→PLAYING transition (so the window is visible from the first
                # play frame), and on the LIVE reset path (go-live / grow-extend-back).
                # Un-owned so feed()/advance() keep appending on top (the monotonicity
                # guard drops the overlap) — owned would make the feed skip it and the
                # curve would scroll out of view as the window slides forward. The
                # envelope lands async: what was appended meanwhile past its last
                # sample survives the draw (I-13 (2)).
                self._draw_windows(tc, owned=False)
        for panel in self._panels():                 # I-16: a mode or navigation
            self._notify(panel)                      #   change re-checks every chart

    def _new_generation(self) -> None:
        """Navigation (a reconcile that is forced or changes the mode): the details in
        flight are dropped at delivery, a scheduled retry is dropped when it fires,
        and the display spec + read state start over — the wanted views, the detail
        spans, the base-drawn set and base spans, the failure counts, the load labels
        and the loading bands (I-13)."""
        self._gen += 1
        self._win_req = {t: s for t, s in self._win_req.items() if t[2] != _DETAIL}
        dropped = {(t[0], t[1]) for t in self._inflight if t[2] == _DETAIL}
        self._inflight = {t: s for t, s in self._inflight.items() if t[2] != _DETAIL}
        self._next_detail.clear()
        self._detail_req.clear()
        self._retry_due.clear()
        self._view.clear()
        self._live_keys.clear()
        self._detail_span.clear()
        self._base_ok.clear()
        self._late_due.clear()
        self._base_req.clear()
        self._pf_req.clear()
        self._served.clear()
        self._settled_at.clear()
        self._spec_now.clear()
        self.prefetch_spans = ()
        self.prefetch_keys = frozenset()
        marked = {(t[0], t[1]) for t in self._fails}
        marked |= {(t[0], t[1]) for t in self._failed_spans}
        self._fails.clear()
        self._failed_spans.clear()
        self._detail_failed.clear()
        if not marked and not dropped:
            return
        for panel in self._panels():
            for pid, key in marked | dropped:
                if pid != id(panel):
                    continue
                fn = getattr(panel, "set_load_state", None)
                if fn is not None and (pid, key) in marked:
                    try:
                        fn(key, None)
                    except Exception:                # noqa: BLE001 — display-only
                        log.debug("load state not cleared", exc_info=True)
                self._show_pending(panel, key)

    def _forget_curve(self, panel, key) -> None:
        """A route (re)drawn from scratch — a new route, or a re-route after a
        rename, a route toggle or a collaborator's display names (remove_source +
        add_source + backfill_route): the panel's buffer for the key is new, so the
        old curve's detail span, base-drawn flag and failure counts no longer
        describe it. A kept detail span over the fresh buffer would drop the new
        base draw inside the user's view (I-12 keeps what is DRAWN)."""
        pk = (id(panel), key)
        self._detail_span.pop(pk, None)
        self._base_ok.discard(pk)
        self._late_due.discard(pk)
        self._settled_at.pop(pk, None)
        self._detail_req.pop(id(panel), None)        # the new curve has no detail yet
        for slot in (_BASE, _DETAIL):
            self._fails.pop((*pk, slot), None)
            self._failed_spans.pop((*pk, slot), None)
            self._served.pop((*pk, slot), None)
        self._detail_failed.pop((*pk, _DETAIL), None)

    def _stored_keys(self, panel, resolver, replay, keys=None) -> list:
        """The chart's STORED SCALAR curves, the ones the window/zoom queries draw:
        every key a LOCAL tier holds (O(1) presence test) and, with a hub attached,
        every non-derived one as well (see _draw_windows). Traces and derived keys
        stay on the feed path. `keys`: test only those (default: all its curves).
        Not free — a key no RAM tier holds asks the store under its lock — so it
        runs at a navigation, a gesture, a route, never per check (I-16)."""
        remote = resolver.remote is not None
        return [k for k in (panel.curve_keys() if keys is None else keys)
                if not replay.playback._is_trace(k)          # scalars only
                and (resolver.knows(k, local_only=True)
                     or (remote and not self._is_derived(k)))]

    def _draw_windows(self, tc, owned: bool, frame: bool = False) -> None:
        """Draw each chart's stored SCALAR curves from a pixel-budgeted store query
        (a min/max envelope) rather than the full-res re-stream fanned into the
        CurveBuffer — one uniform reduction, no old→new fidelity gradient, and zoom
        re-resolves. The re-stream still runs for PROCESSORS; derived / trace /
        not-yet-recorded curves stay on the feed path.

        ASYNC via ReadService (§21.4): ownership flips synchronously (the feed gate
        must be correct immediately) but the queries ride the read pool and each
        envelope lands when ready — the old synchronous loop claimed it 'stays
        local+sync so it can never block on the hub', yet the field watchdog caught
        it blocking the GUI 3.5 s MEDIAN × 67 events (big dirty epochs + store-lock
        contention during prefetch backfill; the local store is not free either).
        Delivery follows I-13 (module docstring): superseded per (panel, key) in the
        BASE slot — the zoom re-query has its own DETAIL slot, which a navigation
        drops — owned results guarded by ownership, un-owned ones merged under the
        newer buffered samples.

        ``frame`` (a PARKED navigation, I-15): each time chart is framed on EXACTLY
        the window (ChartPanel.frame_window: no padding, Y keeps autoranging) and that
        becomes its view, so its base reaches one window width past both edges
        (_base_spec): the line runs to the plot's edges, and a drag past them shows
        data at once. A PARKED draw without ``frame`` (a pause: LIVE or PLAYING →
        PARKED, no navigation) HOLDS each chart's X where it is (ChartPanel.hold_view:
        no jump) and that is its view, so the base reads past the view's edges too —
        also a view the user set wholly before the window (a LIVE zoom into older
        history): the base spans the view and the window, so the history shown is
        drawn again, not replaced by the window's envelope alone."""
        resolver, replay = self._resolver(), self._replay()
        if resolver is None or replay is None:
            return
        t0, t1 = tc.window
        for panel in self._panels():
            if not hasattr(panel, "set_window_curve"):
                continue                             # not a chart
            self._hook_frame(panel)
            if owned:
                self._spec_now[id(panel)] = self._now(tc)    # I-16: expected until now
            if owned and self._view_spec:
                try:
                    if frame:
                        fw = getattr(panel, "frame_window", None)
                        if fw is not None:
                            fw(t0, t1)
                            self._view[id(panel)] = (float(t0), float(t1))
                    else:
                        hold = getattr(panel, "hold_view", None)
                        view = hold(t0, t1) if hold is not None else None
                        if view is not None:
                            self._view[id(panel)] = (float(view[0]), float(view[1]))
                except Exception:                    # noqa: BLE001 — display-only
                    log.debug("chart not framed", exc_info=True)
            try:
                # Every stored scalar the chart shows: the ones a LOCAL tier holds
                # (O(1) presence test) and, with a hub attached, every non-derived one
                # as well. The query is async and hub-capable (ReadService), so a
                # hub-only curve gets the same pixel-budgeted window draw, and the
                # same zoom re-query, as a local one. The old local-only filter dated
                # from the synchronous draw: it left a hub-only curve un-owned, so a
                # park never redrew it and a zoom never re-resolved it, and the chart
                # kept magnifying whatever envelope the route backfill had drawn (the
                # coarse zoom on a hub viewer, 2026-12-02). A DERIVED key (processor
                # output, never stored) stays on the feed path; a key no tier holds
                # draws empty, which is what a parked window has for it.
                keys = self._stored_keys(panel, resolver, replay)
                if not keys:
                    continue
                panel.set_query_owned(keys if owned else ())
                a, b, mp = self._base_spec(panel, tc, owned)
                for key in keys:
                    self._query_window_curve(panel, key, a, b, mp, owned)
            except Exception:                        # noqa: BLE001 — never break a park
                log.debug("parked window draw failed", exc_info=True)

    # -- the display spec: window, view, budget (I-13/I-15) -------------------------
    def _spec_on(self, tc, owned) -> bool:
        return self._view_spec and owned and tc.mode is Mode.PARKED

    def _hook_frame(self, panel) -> None:
        """Give a chart its 'A' frame (ChartPanel.frame_target), once: PARKED it frames
        the window, any other time the plain autorange (_frame_target decides)."""
        if self._view_spec and getattr(panel, "frame_target", False) is None:
            ref = weakref.ref(panel)                 # weak: the panel holds the hook
            panel.frame_target = lambda: self._frame_target(ref)

    def _frame_target(self, ref):
        """A chart's 'A' button (or a linked sibling's): PARKED, the window — the
        chart frames it exactly and it becomes the chart's view (I-15; the window and
        its margins are drawn since the navigation, so nothing is read); else None,
        the plain autorange."""
        tc, panel = self._tc(), ref()
        if tc is None or panel is None or not self._spec_on(tc, True):
            return None
        t0, t1 = (float(v) for v in tc.window)
        if not t1 > t0:
            return None
        self._view[id(panel)] = (t0, t1)
        self._spec_now[id(panel)] = self._now(tc)
        return t0, t1

    @staticmethod
    def _budget(panel) -> int:
        return max(400, int(panel.plot.width()) * 2)

    @staticmethod
    def _now(tc) -> float:
        fn = getattr(tc, "now", None)
        return float(fn()) if fn is not None else float("inf")

    def _base_spec(self, panel, tc, owned=True):
        """(a, b, max_points) of `panel`'s BASE reads. PARKED with a view (framed at
        navigation, or a settled gesture): the window and the view widened by one view
        width each side, never past now — at up to 3x the pixel budget, so a window
        framed exactly keeps its old density. Otherwise exactly the window at the
        pixel budget."""
        t0, t1 = (float(v) for v in tc.window)
        mp = self._budget(panel)
        view = self._view.get(id(panel)) if self._spec_on(tc, owned) else None
        if view is None or not view[1] > view[0]:
            return t0, t1, mp
        lo, hi = view
        w = hi - lo
        a = min(t0, lo - w)
        b = max(t1, min(hi + w, self._now(tc)))
        return a, b, int(mp * min(3.0, max(1.0, (b - a) / w)))

    def _detail_spec(self, panel, tc, lo, hi, owned):
        """(a, b, max_points) of a DETAIL read for the view [lo, hi]. PARKED: one view
        width past it each side (never past now) at the view's pixel density, so a pan
        or drag of up to a view width shows detail at once. LIVE: the view itself."""
        mp = self._budget(panel)
        if not self._spec_on(tc, owned) or not hi > lo:
            return lo, hi, mp
        w = hi - lo
        a, b = lo - w, min(hi + w, max(hi, self._now(tc)))
        return a, b, int(mp * (b - a) / w)

    def _set_base_req(self, panel, key, a, b) -> None:
        """Record the base span `panel`'s curves were asked for, and publish what the
        playback prefetcher backfills for them (_publish_prefetch)."""
        if key not in self.prefetch_keys:
            self.prefetch_keys = self.prefetch_keys | {key}
        self._base_req[id(panel)] = (a, b)
        self._publish_prefetch(panel)

    def _publish_prefetch(self, panel) -> None:
        """Publish the spans the playback prefetcher backfills for the parked charts'
        curves (I-15; it reads only those curves there): per chart the window and its
        view with a quarter view width each side (_PREFETCH_MARGIN, never past now),
        their UNION — not the base span, the hull of both: after a drag away from the
        window the hull's full-resolution backfill read every hour between the two,
        the hours the user looks at last."""
        tc = self._tc()
        if tc is None:
            return
        t0, t1 = (float(v) for v in tc.window)
        spans = [(t0, t1)]
        view = self._view.get(id(panel)) if self._spec_on(tc, True) else None
        if view is not None and view[1] > view[0]:
            m = _PREFETCH_MARGIN * (view[1] - view[0])
            a, b = view[0] - m, min(view[1] + m, self._now(tc))
            if b > a:
                spans.append((a, b))
        spans = _merge(spans)
        if self._pf_req.get(id(panel)) == spans:
            return
        self._pf_req[id(panel)] = spans
        self.prefetch_spans = tuple(_merge([s for v in self._pf_req.values() for s in v]))

    def _grow_base(self, panel, tc, keys) -> None:
        """A settled gesture (PARKED): re-ask the base when the view came within half
        a view width of the span the base was asked for, over the new spec (a full
        view width): a drag or zoom-out past the window keeps finding data drawn
        beyond the view. Spliced (I-12): what was drawn outside the new span stays."""
        have = self._base_req.get(id(panel))
        view = self._view.get(id(panel))
        if have is None or view is None or not self._spec_on(tc, True):
            return
        lo, hi = view
        w = hi - lo
        t0, t1 = tc.window
        need_lo = min(t0, lo - 0.5 * w)
        need_hi = max(t1, min(hi + 0.5 * w, self._now(tc)))
        if have[0] <= need_lo and have[1] >= need_hi:
            return
        a, b, mp = self._base_spec(panel, tc, True)
        for key in keys:
            self._query_window_curve(panel, key, a, b, mp, True, whole=False)

    def _stamp(self, panel, key, slot, span=None):
        """Issue the newest request id for (panel, key) in `slot` — I-13 (1). A retry
        still scheduled for the slot is void: this request covers it. `span` is what
        it asks for (the loading band shows it until it is served)."""
        self._seq += 1
        tag = (id(panel), key, slot)
        self._win_req[tag] = self._seq
        self._retry_due.discard(tag)
        if span is not None:
            self._inflight[tag] = (float(span[0]), float(span[1]))
            self._show_pending(panel, key)
        return tag, self._seq

    def _settle(self, tag, seq) -> bool:
        """At delivery (GUI thread): True iff `seq` is still the newest request for
        `tag` (I-13 (1)); settles that entry so it does not outlive its request."""
        if self._win_req.get(tag) != seq:
            return False                             # superseded by a newer request
        del self._win_req[tag]
        self._inflight.pop(tag, None)
        return True

    def _query_window_curve(self, panel, key, t0, t1, mp, owned, whole=True) -> None:
        """The BASE slot: draw `key`'s envelope over the base span [t0, t1] (the window,
        or for a parked chart the window and its view with margins, _base_spec). `whole`
        (a navigation's draw, a route backfill) replaces the whole curve; otherwise (a
        fill refresh, a retry, a grown margin) the result is spliced over [t0, t1]
        (I-12). Either way a detail drawn in this generation and the spans the read
        failed to serve keep what the curve showed there. A parked read brackets its
        edges (I-15)."""
        reads = self._reads()
        if reads is None:                            # headless/tests: synchronous
            try:
                x, y = _clip(self._resolver().query(key, t0, t1, mp, local_only=True), t1)
                panel.set_window_curve(key, x, y, keep_newer=not owned)
            except Exception:                        # noqa: BLE001 — one bad curve ≠ blank chart
                log.debug("window query failed for %s", key, exc_info=True)
            return
        if owned:
            self._set_base_req(panel, key, t0, t1)
        tc = self._tc()
        bracket = tc is not None and self._spec_on(tc, owned)
        tag, seq = self._stamp(panel, key, _BASE, (t0, t1))
        ref = weakref.ref(panel)                     # weak: see the module docstring

        def draw(res, key=key, owned=owned):
            if not self._settle(tag, seq):
                return                               # superseded since submit (I-13 (1))
            panel = ref()
            if panel is None:
                return                               # the panel is gone
            if owned and key not in getattr(panel, "_query_owned", ()):
                self._show_pending(panel, key)
                return                               # re-parked / gone live since submit
            x, y, failed = _unpack(res, t1, bracket)
            keep = list(failed)                      # I-14: a failed span keeps its drawing
            keep += [(a, b) for a, b, _r in          # I-12: finer detail stays
                     self._detail_span.get((id(panel), key), ())]
            try:
                if whole and not keep:
                    panel.set_window_curve(key, x, y, keep_newer=not owned)   # I-13 (2)/(3)
                else:
                    panel.set_window_curve(key, x, y, keep_newer=not owned,
                                           span=None if whole else (t0, t1), keep=keep)
            except RuntimeError:                     # panel removed before delivery
                return
            self._outcome(panel, key, _BASE, failed, span=(t0, t1),
                          drawn=bool(np.isfinite(x).any()))
            if (id(panel), key) in self._late_due and self._idle((id(panel), key, _BASE)):
                self._late_due.discard((id(panel), key))
                self._reissue(panel, key, _BASE)     # late data landed while it read

        def failed(exc, key=key):
            if not self._settle(tag, seq):
                return                               # superseded: the newer one decides
            log.debug("window query failed for %s: %s", key, exc)
            panel = ref()
            if panel is not None:
                self._outcome(panel, key, _BASE, [(t0, t1)], drawn=False, span=(t0, t1))
        kw = {"bracket": True} if bracket else {}
        reads.query_display(key, t0, t1, mp, key=("chart-win", id(panel), key),
                            on_result=draw, on_error=failed, **kw)

    # -- read outcomes: retry, then "failed to load" (I-14) ---------------------------
    def _outcome(self, panel, key, slot, failed, drawn, span=None) -> None:
        """How a curve's read in `slot` over `span` ended. Served whole: the slot's
        failure count resets, and a base records whether it drew data (refresh()
        redraws a base that did not). A span failed: the drawing there was kept
        (I-14); a retry is scheduled with backoff, and after the last one the curve is
        marked failed. The loading band shows what of the failed spans this slot never
        served in this generation (a retry that fails as a whole does not make the
        parts an earlier read drew "missing")."""
        pk = (id(panel), key)
        tag = (*pk, slot)
        self._settled_at[pk] = self.clock()          # I-16: the coverage map must be
        #                                              newer to call the curve complete
        if span is not None:
            got = _minus((float(span[0]), float(span[1])), failed)
            if got:
                self._served[tag] = _merge(self._served.get(tag, []) + got)
        if slot == _DETAIL:
            if failed:
                self._detail_failed[tag] = _merge([(float(a), float(b)) for a, b in failed])
            else:
                self._detail_failed.pop(tag, None)
        if not failed:
            self._fails.pop(tag, None)
            self._failed_spans.pop(tag, None)
            if slot == _BASE:
                if drawn:
                    self._base_ok.add(pk)
                else:
                    self._base_ok.discard(pk)
        else:
            if slot == _BASE:
                self._base_ok.discard(pk)
            served = self._served.get(tag, [])
            self._failed_spans[tag] = [p for a, b in failed
                                       for p in _minus((float(a), float(b)), served)]
            n = self._fails.get(tag, 0) + 1
            self._fails[tag] = n
            if self._later is not None and n <= len(_RETRY_MS):
                self._retry_due.add(tag)
                ref, gen = weakref.ref(panel), self._gen
                try:
                    self._later(_RETRY_MS[n - 1],
                                lambda: self._retry(ref, tag, gen))
                except Exception:                    # noqa: BLE001 — no timer, no retry
                    self._retry_due.discard(tag)
                    log.debug("chart read retry not scheduled", exc_info=True)
        self._mark(panel, key)
        self._show_pending(panel, key)

    def _show_pending(self, panel, key) -> None:
        """The curve's reads not served yet → its loading band (ChartPanel.set_pending):
        each slot's request in flight (banded, never a line break: I-12, a read on its
        way takes nothing away), "loading" over the spans a failed read will retry,
        "failed" over the spans whose retries ran out. Not for a feed with
        view_spec=False (the recording plot export): the band is a scene item and
        would land in the exported image."""
        self._notify(panel)                          # I-16: its read state changed
        fn = getattr(panel, "set_pending", None)
        if fn is None or not self._view_spec:
            return
        loading, failed, inflight = [], [], []
        for slot in (_BASE, _DETAIL):
            tag = (id(panel), key, slot)
            span = self._inflight.get(tag)
            if span is not None:
                # not over what the slot already served in this generation: a re-read
                # there (a known-empty curve, a fill's late data) draws no "loading"
                inflight.extend(_minus(span, self._served.get(tag, [])))
            spans = self._failed_spans.get(tag)
            if spans:
                (failed if self._terminal(tag) and self._idle(tag) else loading).extend(spans)
        try:
            fn(key, loading, failed, inflight)
        except Exception:                            # noqa: BLE001 — display-only
            log.debug("loading band not shown", exc_info=True)

    def _terminal(self, tag) -> bool:
        """The slot's retries ran out (or there are none): its curve shows "failed to
        load" until a read in that slot succeeds."""
        n = self._fails.get(tag, 0)
        return n > 0 and (self._later is None or n > len(_RETRY_MS))

    def _idle(self, tag) -> bool:
        """No request of the slot is in flight and no retry of it is due."""
        return tag not in self._win_req and tag not in self._retry_due

    def _mark(self, panel, key) -> None:
        """The curve's load label (ChartPanel.set_load_state): none while its reads
        succeed or the first retry is due, "loading" while later retries are due,
        "failed" once they ran out (or with no retries at all)."""
        fn = getattr(panel, "set_load_state", None)
        if fn is None:
            return
        n = max(self._fails.get((id(panel), key, s), 0) for s in (_BASE, _DETAIL))
        if n == 0:
            state = None
        elif self._later is None or n > len(_RETRY_MS):
            state = "failed"
        else:
            state = "loading" if n >= 2 else None
        try:
            fn(key, state)
        except Exception:                            # noqa: BLE001 — display-only
            log.debug("load state not shown", exc_info=True)

    def _retry(self, ref, tag, gen) -> None:
        """A failed read's retry is due (GUI thread): re-issue it from the CURRENT spec
        — the window for a base, the wanted view for a detail (I-13) — unless a
        navigation started a new generation, the panel or curve is gone, or a newer
        request took over the slot.

        ONE retry read is in flight per feed: a retry due while another one's read is
        on its way waits its own delay again (still due, so the slot stays "loading").
        Every (curve, slot) runs its own chain, and on a hung hub each retry held one
        of the ReadService's two workers for the whole RPC deadline: 4 curves x
        {base, detail} kept both busy for ~40 s after a gesture, starving the
        Timeline's coverage tick, waterfall backfills and value displays."""
        if gen != self._gen or tag not in self._retry_due:
            return                                   # navigated, or a newer request
        busy, later = self._retry_read, self._later  #   covers the slot
        if (busy is not None and later is not None
                and self._win_req.get(busy[0]) == busy[1]):
            n = max(1, min(self._fails.get(tag, 1), len(_RETRY_MS)))
            try:
                later(_RETRY_MS[n - 1], lambda: self._retry(ref, tag, gen))
            except Exception:                        # noqa: BLE001 — no timer, no retry
                self._retry_due.discard(tag)
                log.debug("chart read retry not rescheduled", exc_info=True)
            return
        self._retry_due.discard(tag)
        panel = ref()
        if panel is None:
            return
        self._reissue(panel, tag[1], tag[2])
        seq = self._win_req.get(tag)
        self._retry_read = None if seq is None else (tag, seq)

    def _reissue(self, panel, key, slot) -> None:
        """Re-issue `key`'s read in `slot` from the CURRENT spec (I-13): the base span
        for a base (spliced, I-12), the wanted view for a detail. Nothing while PLAYING
        (advance() draws; the slot's count and label are dropped), for a curve gone
        from the chart or no longer query-owned while PARKED, or a detail with no
        wanted view."""
        tc = self._tc()
        if tc is None:
            return
        if tc.mode is Mode.PLAYING:                  # advance() draws while playing:
            self._fails.pop((id(panel), key, slot), None)   # no retry, no stale label
            self._failed_spans.pop((id(panel), key, slot), None)
            self._detail_failed.pop((id(panel), key, slot), None)
            self._mark(panel, key)
            self._show_pending(panel, key)
            return
        owned = tc.mode is Mode.PARKED
        try:
            if key not in panel.curve_keys() or (
                    owned and key not in getattr(panel, "_query_owned", ())):
                return
            if slot == _BASE:
                a, b, mp = self._base_spec(panel, tc, owned)
                self._query_window_curve(panel, key, a, b, mp, owned, whole=False)
                return
            view = self._view.get(id(panel))
            if view is None:
                return
            self._detail_req.pop(id(panel), None)    # this curve's detail differs now
            lo, hi = view
            if not owned:
                hi = min(hi, float(tc.head))         # nothing past the live edge
            if hi > lo:
                a, b, mp = self._detail_spec(panel, tc, lo, hi, owned)
                self._query_zoom_curve(panel, key, a, b, mp, owned=owned)
        except Exception:                            # noqa: BLE001 — never break a tick
            log.debug("chart read retry failed for %s", key, exc_info=True)

    # -- prefetch fill (I-13: not navigation) ---------------------------------------
    def refresh(self, filled=None) -> None:
        """A prefetch fill landed (MainWindow._flush_prefetch_redraw). NOT navigation:
        re-request the base draw, spliced over the base span, only of curves the fill
        can change (_base_stale): one never drawn in this generation (a hub-only key
        the last navigation could not see) or whose base read failed (the hub may
        answer again); one drawn empty, when the fill brought its source data in its
        base span; one drawn, when the fill brought its source data there in a stretch
        the curve draws nothing in (_late_holes: data the hub received after the base
        read — a window ending near now, an hour an acquisition PC is still uploading,
        the minute a backlog re-uploads inside a gap the base drew). Such a hole inside
        a detail piece leaves the piece, and the detail is read again (_late_detail):
        a base result keeps every detail piece (I-12) and a gesture inside the last
        detail asks nothing, so the late data was never drawn there. ``filled`` is
        where the fills brought data, {source: [(a, b), ...]}
        (PlaybackPrefetcher.take_filled); None (not known) re-requests every curve
        whose base is not complete. A curve whose base read is in flight when its
        late data lands is read once more after it (_late_due). Redrawing every curve
        over tc.window on each fill (the old reconcile(force=True)) replaced zoom
        detail with the coarse window envelope, dropped what a pan had drawn outside
        the window and cancelled zoom re-queries in flight — the pops of the v1.4.0
        report, timed by the hub. PLAYING: nothing (advance() draws the head area).

        A slot whose retries ran out (I-14, "failed to load") gets ONE more attempt per
        fill while none of its reads is in flight — the base above, and the detail from
        the wanted view — its count kept: a success clears the label, a failure leaves
        it "failed" without a new retry chain (re-arming the chain on every fill made
        the label blink failed → none → loading → failed, 4 reads a cycle)."""
        tc, resolver, replay = self._tc(), self._resolver(), self._replay()
        if tc is None or resolver is None or replay is None or self._reads() is None:
            return
        self.reconcile()                             # a mode flip since the last tick
        mode = tc.mode
        if mode is Mode.PLAYING:
            return
        owned = mode is Mode.PARKED
        for panel in self._panels():
            if not hasattr(panel, "set_window_curve"):
                continue                             # not a chart
            try:
                pid = id(panel)
                keys = self._stored_keys(panel, resolver, replay)
                a, b, mp = self._base_spec(panel, tc, owned)
                todo = []
                for k in keys:
                    holes = self._late_holes(panel, k, filled, a, b, mp)
                    if holes:
                        self._late_detail(panel, k, holes)
                    if not self._base_stale(panel, k, filled, a, b, holes):
                        continue
                    if self._idle((pid, k, _BASE)):
                        todo.append(k)
                    elif (pid, k) in self._base_ok:
                        self._late_due.add((pid, k))   # read once more after this one
                        self._notify(panel)            # I-16: a read is due
                if todo:
                    if owned:
                        panel.set_query_owned(set(panel._query_owned) | set(todo))
                    elif pid in self._live_keys:     # I-16: as PARKED owns it, a held
                        self._live_keys[pid].update(todo)   # LIVE chart checks it
                    for key in todo:
                        if not self._terminal((pid, key, _BASE)):
                            self._fails.pop((pid, key, _BASE), None)   # a fresh chain
                        self._query_window_curve(panel, key, a, b, mp, owned,
                                                 whole=False)
                for key in keys:
                    tag = (pid, key, _DETAIL)
                    if self._terminal(tag) and self._idle(tag):
                        self._reissue(panel, key, _DETAIL)
            except Exception:                        # noqa: BLE001 — never break a fill
                log.debug("chart refresh failed", exc_info=True)

    def _base_stale(self, panel, key, filled, a, b, holes) -> bool:
        """refresh(): may the fill have changed what `key`'s base draws over its base
        span [a, b]? Never drawn or failed: yes. Drawn empty: if the fill brought its
        source data in [a, b] (always while `filled` is None). Drawn: if the fill
        brought data in a stretch the curve draws nothing in (`holes`, _late_holes;
        never while `filled` is None). A fill the curve already draws (the backfill of
        a window the base read from the hub) is no reason to read it again."""
        pid = id(panel)
        tag = (pid, key, _BASE)
        if (pid, key) not in self._base_ok:
            if self._fails.get(tag) or tag not in self._served:
                return True                          # failed, or never drawn
            return filled is None or any(fb >= a and fa <= b
                                         for fa, fb in filled.get(key, ()))
        return bool(holes)

    @staticmethod
    def _late_holes(panel, key, filled, a, b, mp) -> list:
        """Where the fill brought `key`'s source data in [a, b] (the base span, read at
        `mp` points) that the curve does not draw: the stretches of each filled
        stretch, and of four base points (~2 px) round its ends, wider than eight of
        the base's points with no drawn sample (ChartPanel.gaps; a base bucket holds
        its samples' extremes) — the late data after a drawn right edge, or inside a
        gap the base or a detail drew before the hub had it. None while `filled` is
        None. A real gap inside a filled stretch is one too: its re-read draws nothing
        there and costs one read for that fill."""
        gaps = getattr(panel, "gaps", None)
        if gaps is None or not filled:
            return []
        tol = 4.0 * (b - a) / max(1, int(mp))
        out = []
        for fa, fb in filled.get(key, ()):
            lo, hi = max(float(fa), a), min(float(fb), b)
            if hi >= lo:
                out += gaps(key, lo - tol, hi + tol, 2.0 * tol)
        return out

    def _late_detail(self, panel, key, holes) -> None:
        """refresh(): a fill brought data inside a detail piece drawn in this
        generation, in `holes` the curve draws nothing in. A base result keeps every
        detail piece (I-12), a detail keeps a finer one, and a gesture inside the last
        detail asks nothing (_detail_covers): that data was never drawn, and once its
        coverage closed the gap the line was drawn straight across it. The holes leave
        the pieces (the base re-read draws them; around them the pieces keep what they
        drew: a real gap draws nothing either way), and the detail is read again from
        the wanted view — after its read in flight, if any (I-13 (1))."""
        pk = (id(panel), key)
        pieces = self._detail_span.get(pk)
        if not pieces or not any(hb > pa and ha < pb for ha, hb in holes
                                 for pa, pb, _r in pieces):
            return
        self._detail_span[pk] = [(lo, hi, r) for pa, pb, r in pieces
                                 for lo, hi in _minus((pa, pb), holes)]
        self._detail_req.pop(id(panel), None)        # a nudge asks again
        self._reissue(panel, key, _DETAIL)

    # -- zoom re-query (Fix B) ---------------------------------------------------
    def on_chart_zoom(self, panel, t0, t1, linked: bool = True) -> None:
        """A manual pan/zoom settled on a chart → re-query the VISIBLE sub-window at
        pixel resolution so zooming in returns real store detail rather than magnifying the
        full-window envelope (Fix B). With the X-link on (`linked`: View ▸ Link time axes,
        passed by Dashboard._chart_zoomed) every time-chart moved to this range, so re-query
        them all for it; with it off only this chart moved, so only it is re-queried — a
        sibling keeps its curve, its wanted view and its base span (re-querying every chart
        regardless wrote one chart's view into its unmoved siblings' spec). The range
        becomes each moved chart's wanted view (the DETAIL
        slot, I-13) and the result is SPLICED over it (I-12): what the chart drew outside
        the view stays, so a pan or zoom-out never reveals blank plot where data was.
        PARKED: the owned curves (I-13 (3)). LIVE: a manual zoom holds the chart's X
        (pyqtgraph switches its autorange off), so the user is reviewing history under a
        live tail — the same re-query for every stored curve, clipped to the live edge and
        drawn UN-OWNED under the newer buffered samples (I-13 (2)) so the tail keeps
        appending. LIVE used to be a no-op ("the live tail is the buffer's job"), which
        left a zoom into an old stretch of a long grow window magnifying the route-time
        envelope: minutes per point (2026-12-02). Such a held LIVE chart is checked for
        completeness like a parked one (I-16, checked_keys): its "now" is the live edge
        the reads stop at, so the tail appended after the gesture is never "missing".

        A gesture re-arms a failed detail's retries once they ran out (a new view, a
        new spec). While its retry is due it asks nothing: that retry reads the wanted
        view, this one, when it is due (one retry read in flight per feed); while a
        read of it is in flight the view waits as the slot's next, its count kept. On
        a hung hub every gesture re-armed every failed curve, one read worker each for
        the RPC deadline, all the time: the other UI reads (the Timeline, value
        displays, local charts) waited 15-28 s instead of 5-12 s, and a curve never
        reached "failed to load" while the user kept gesturing. A curve whose BASE
        retries ran out ("failed to load") gets one more base attempt from the window,
        its count kept (see refresh()): without it the label outlived a hub that
        answers again until the next navigation."""
        tc, reads, resolver = self._tc(), self._reads(), self._resolver()
        if tc is None or reads is None or resolver is None:
            return
        lo, hi = (t0, t1) if t0 <= t1 else (t1, t0)
        # the wanted view is the view the chart shows; LIVE the reads stop at the live
        # edge (and _reissue clips a retry there again), the view does not: the
        # completeness check compares it with the chart's X range (I-16)
        view = (lo, hi)
        live = bool(tc.following)
        # a gesture's first re-query, not a 150 ms throttle tick of it (ChartPanel.
        # zoom_trailing): a "failed to load" base gets its one more attempt only here —
        # on every tick of a drag each attempt held a read worker for the RPC deadline
        # on a hung hub
        leading = not getattr(panel, "zoom_trailing", False)
        if live:
            hi = min(hi, float(tc.head))             # nothing past the live edge
        if hi - lo <= 0:
            return
        replay = self._replay()
        for p in self._panels():
            if p is not panel and not linked:
                continue                             # unlinked: this chart did not move
            if live:
                if replay is None or not hasattr(p, "set_window_curve"):
                    continue                         # not a chart
                keys = self._stored_keys(p, resolver, replay)   # the parked draw's rule
            else:
                keys = list(getattr(p, "_query_owned", None) or ())
            if not keys:
                continue                             # nothing stored on this chart
            self._view[id(p)] = view                 # the wanted view (I-13)
            # I-16: expected until now — LIVE until the live edge the reads stop at,
            # so what the tail appends after the gesture is new data, never missing
            self._spec_now[id(p)] = float(tc.head) if live else self._now(tc)
            if live:                                 # I-16: what the check counts
                self._live_keys[id(p)] = set(keys)
            a, b, mp = self._detail_spec(p, tc, lo, hi, not live)
            ask = not self._detail_covers(p, keys, lo, hi)
            if ask:
                self._detail_req[id(p)] = (lo, hi, a, b, frozenset(keys))
            for key in keys:
                tag = (id(p), key, _DETAIL)
                if ask and tag not in self._retry_due:       # due: the retry reads it
                    if self._terminal(tag):
                        self._fails.pop(tag, None)           # a gesture re-arms
                    self._query_zoom_curve(p, key, a, b, mp, owned=not live)
                base = (id(p), key, _BASE)
                if leading and self._terminal(base) and self._idle(base):
                    self._reissue(p, key, _BASE)
            if not live:
                if id(p) in self._pf_req:
                    self._publish_prefetch(p)        # the backfill follows the view
                self._grow_base(p, tc, keys)         # the margin follows the view
            self._notify(p)                          # I-16: the view moved

    def _detail_covers(self, panel, keys, lo, hi) -> bool:
        """Whether the chart's last detail request (in flight, waiting or drawn, in this
        generation) still serves the view [lo, hi], so a gesture need not ask again:
        about the same width (within 25 %: the same density) and the view inside the
        request's span with half a view width to spare each side, for the same curves,
        none of whose detail reads failed (but for one whose retry is due: the retry
        reads the wanted view). The zoom throttle re-asks every 150 ms of a
        drag: 5 of every 8 fires were inside the last detail with data already drawn
        (32 hub Queries per second of drag for 4 curves). A LIVE detail is the view
        itself, so it never covers a moved view."""
        req = self._detail_req.get(id(panel))
        if req is None:
            return False
        rlo, rhi, a, b, rkeys = req
        w, rw = hi - lo, rhi - rlo
        if not (rw > 0 and 0.8 * rw <= w <= 1.25 * rw):
            return False
        if lo - 0.5 * w < a or hi + 0.5 * w > b:
            return False
        due = self._retry_due
        return all(k in rkeys and (not self._fails.get((id(panel), k, _DETAIL))
                                   or (id(panel), k, _DETAIL) in due) for k in keys)

    def _query_zoom_curve(self, panel, key, t0, t1, mp, owned: bool = True) -> None:
        """The DETAIL slot: the wanted view at pixel density over [t0, t1] (PARKED: the
        view and one view width each side, bracketed, _detail_spec), SPLICED over that
        span (I-12) — owned (PARKED) or under the live tail (LIVE, keep_newer).

        ONE detail read per curve is in flight (I-13 (1)): a request made while one is
        on its way does not cancel it; it waits as the slot's next (a newer one
        replaces it) and is sent when the one in flight lands or fails — but not when
        that read came back with a span failed and its retry is due: the retry reads
        the wanted view, one retry read in flight per feed (I-14; sending the waiting
        view at once kept a read worker per hub curve busy on a hung hub). A late detail
        is harmless — spliced over its own span, never over a finer one (I-12). When
        the newest request cancelled the older, a drag on a hub slower than the 150 ms
        zoom throttle had no detail land until the user paused longer than the hub's
        latency: the line under half drawn in view for 312 of ~840 frames (1 s hub)."""
        tag = (id(panel), key, _DETAIL)
        if tag in self._win_req:
            self._next_detail[tag] = (weakref.ref(panel), t0, t1, mp, owned)
            self._inflight[tag] = (float(t0), float(t1))   # the band shows what is wanted
            self._show_pending(panel, key)
            return
        tc = self._tc()
        bracket = tc is not None and self._spec_on(tc, owned)
        tag, seq = self._stamp(panel, key, _DETAIL, (t0, t1))
        ref = weakref.ref(panel)                     # weak: see the module docstring

        def draw(res):
            if not self._settle(tag, seq):
                return                               # navigated since submit (I-13 (1))
            try:
                land(res)
            finally:
                if tag in self._retry_due:           # it failed: the retry reads the
                    self._next_detail.pop(tag, None) #   wanted view, one at a time (I-14)
                self._send_next(tag)                 # the slot's next request, if any

        def land(res):
            panel = ref()
            if panel is None:
                return                               # the panel is gone
            if (key in getattr(panel, "_query_owned", ())) != owned:
                # owned: gone live / re-parked since submit; un-owned (a LIVE zoom):
                # parked meanwhile, its owner redraws
                self._show_pending(panel, key)
                return
            x, y, failed = _unpack(res, t1, bracket)
            # I-12: a detail never overwrites a FINER one drawn in this generation (the
            # wider view after a zoom-out is read coarser than the zoomed-in one was)
            pk = (id(panel), key)
            sec = (t1 - t0) / max(1, int(mp))        # this read's seconds per point
            pieces = self._detail_span.get(pk, [])
            finer = [(a, b) for a, b, r in pieces if r < 0.99 * sec and b > t0 and a < t1]
            try:
                panel.set_window_curve(key, x, y, keep_newer=not owned,
                                       span=(t0, t1), keep=list(failed) + finer)
            except RuntimeError:                     # panel removed before delivery
                return
            # the detail is drawn where it was SERVED: a failed span still shows what
            # was there before (maybe nothing), so a later base must not keep it
            served = _minus((t0, t1), list(failed) + finer)
            if served:
                self._detail_span[pk] = _pieces_after(pieces, served, sec)
            self._outcome(panel, key, _DETAIL, failed, drawn=True, span=(t0, t1))

        def failed(exc):
            if not self._settle(tag, seq):
                return                               # navigated: the newer one decides
            log.debug("zoom query failed for %s: %s", key, exc)
            if tag in self._next_detail:             # a newer view waits: it is the
                self._send_next(tag)                 #   slot's request now, as if this
                return                               #   one had been superseded
            panel = ref()
            if panel is not None:
                self._outcome(panel, key, _DETAIL, [(t0, t1)], drawn=False,
                              span=(t0, t1))
        kw = {"bracket": True} if bracket else {}
        try:
            self._reads().query_display(key, t0, t1, mp,
                                        key=("chart-zoom", id(panel), key),
                                        on_result=draw, on_error=failed, **kw)
        except Exception:
            self._settle(tag, seq)                   # not in flight: never blocks the next
            raise

    def _send_next(self, tag) -> None:
        """Send the detail request that waited for `tag`'s read in flight (I-13 (1))."""
        nxt = self._next_detail.pop(tag, None)
        if nxt is None:
            return
        ref, t0, t1, mp, owned = nxt
        panel = ref()
        if panel is None:
            return
        try:
            self._query_zoom_curve(panel, tag[1], t0, t1, mp, owned)
        except Exception:                            # noqa: BLE001 — a delivery callback
            log.debug("chart detail read not sent", exc_info=True)

    # -- completeness (I-16, ui/chartcomplete.py) ---------------------------------
    def _notify(self, panel) -> None:
        """Tell the completeness check (on_change) that `panel`'s read state changed."""
        cb = self.on_change
        if cb is None:
            return
        try:
            cb(panel)
        except Exception:                            # noqa: BLE001 — display-only
            log.debug("chart completeness not updated", exc_info=True)

    @property
    def generation(self) -> int:
        """The navigation generation (I-13): a new one starts the read state over."""
        return self._gen

    @staticmethod
    def _curve_keys(panel) -> list:
        """panel.curve_keys(), [] for a panel being torn down."""
        try:
            return list(panel.curve_keys())
        except Exception:                            # noqa: BLE001 — a panel torn down
            return []

    def owned_keys(self, panel) -> list:
        """The curves of `panel` the window/zoom reads draw (query-owned), in curve
        order: the ones a completeness check of a parked chart counts."""
        owned = getattr(panel, "_query_owned", ())
        return [k for k in self._curve_keys(panel) if k in owned]

    def live_held(self, panel) -> bool:
        """The user holds the chart's X — a pan or zoom, or a linked sibling's,
        switched its X autorange off (ChartPanel.held_x_range) — and that gesture gave
        it a wanted view (on_chart_zoom): LIVE it shows a stretch of history its
        detail reads drew under the live tail (I-13 (2)). Back on autorange ('A', a
        navigation, going live) it follows the live edge: nothing to load. The mode
        is the caller's to check."""
        if self._view.get(id(panel)) is None:
            return False
        held = getattr(panel, "held_x_range", None)
        try:
            return held is not None and held() is not None
        except Exception:                            # noqa: BLE001 — a panel torn down
            return False

    def checked_keys(self, panel) -> list:
        """The curves of `panel` the completeness check counts (I-16), in curve order:
        PARKED the query-owned ones (owned_keys); LIVE, on a chart whose X the user
        holds (live_held), the stored scalar curves its gesture re-queried (the
        parked draw's rule, _stored_keys, applied at the gesture) and any routed or
        first drawn onto it since, drawn un-owned under the live tail; none on a
        chart following the live edge, or PLAYING (advance() draws). A set lookup
        either way: it runs on every check, tick and drag frame."""
        tc = self._tc()
        if tc is None:
            return []
        if tc.mode is Mode.PARKED:
            return self.owned_keys(panel)
        if tc.mode is not Mode.LIVE or not self.live_held(panel):
            return []
        keys = self._live_keys.get(id(panel), ())
        return [k for k in self._curve_keys(panel) if k in keys]

    def asked_until(self, panel) -> float:
        """"now" at the chart's last navigation, pause, 'A' or gesture (+inf when not
        known): data stamped later than that is not expected in the chart yet. LIVE
        it is the live edge (tc.head) the gesture's reads stopped at: what the tail
        appends after it is new data."""
        return self._spec_now.get(id(panel), float("inf"))

    def wanted_view(self, panel):
        """The chart's wanted view (the last settled pan/zoom, I-13), or None."""
        return self._view.get(id(panel))

    def read_state(self, panel, key) -> dict:
        """`key`'s reads on `panel` in this generation, for the completeness check:

        - ``inflight``: the spans its reads in flight (or waiting, the next detail) ask
          for, [(a, b)];
        - ``due``: a retry of one of its reads is scheduled, or a read once more after
          the one in flight (a fill's late data);
        - ``served``: what its reads (both slots) served, merged;
        - ``failed``: what the last detail read failed to serve (it reads the wanted
          view at its density: an earlier, coarser drawing there does not make it
          good) and what a base read failed to serve that no read served since, of
          the slots whose retries ran out (or that have none), merged;
          ``retrying``: the same of the slots whose retry is due or whose read is in
          flight;
        - ``settled``: when its last read settled, by `clock` (0.0: none yet)."""
        pid = id(panel)
        inflight, served, failed, retrying = [], [], [], []
        due = (pid, key) in self._late_due
        for slot in (_BASE, _DETAIL):
            tag = (pid, key, slot)
            span = self._inflight.get(tag)
            if span is not None:
                inflight.append(span)
            nxt = self._next_detail.get(tag)
            if nxt is not None:
                inflight.append((float(nxt[1]), float(nxt[2])))
            due = due or tag in self._retry_due
            served += self._served.get(tag, [])
        served = _merge(served)
        for slot in (_BASE, _DETAIL):
            tag = (pid, key, slot)
            if slot == _BASE:                        # a base failure a read drew since
                spans = _subtract(self._failed_spans.get(tag, []), served)   # is good
            else:                                    # the view's own read failed there
                spans = self._detail_failed.get(tag, [])
            if spans:
                (failed if self._terminal(tag) and self._idle(tag)
                 else retrying).extend(spans)
        return {"inflight": inflight, "due": due, "served": served,
                "failed": _merge(failed), "retrying": _merge(retrying),
                "settled": self._settled_at.get((pid, key), 0.0)}

    def failed_reads(self) -> list:
        """[(panel, key, [(a, b), ...])]: the spans each curve's reads failed to serve
        and no read served since (I-14), once its retries ran out — for the recording
        plot export, which fails instead of writing a plot that misses them."""
        out = []
        for panel in self._panels():
            if not hasattr(panel, "set_window_curve"):
                continue
            for key in self._curve_keys(panel):
                st = self.read_state(panel, key)
                lost = _merge(st["failed"] + st["retrying"])
                if lost:
                    out.append((panel, key, lost))
        return out

    def reread(self, panel, key, spans) -> bool:
        """Read `key`'s data in `spans` again (ChartCompleteness: stretches its
        coverage map holds and the chart does not draw — data a hub received after the
        read, a read that never reached them). For a curve the check counts
        (checked_keys): PARKED, or LIVE on a chart whose X the user holds. The spans
        leave the curve's detail pieces (a base keeps every piece and a gesture inside
        the last detail asks nothing, I-12/I-13, so data there would never be drawn)
        and the detail is read again from the wanted view, spliced; without a wanted
        view (PARKED) the base is. LIVE the detail read is the LIVE one (_reissue):
        clipped to the live edge, un-owned under the tail (I-13 (2)). Returns whether
        a read was asked."""
        tc = self._tc()
        if tc is None or tc.mode is Mode.PLAYING or self._reads() is None:
            return False
        if key not in self.checked_keys(panel):
            return False
        pid = id(panel)
        spans = [(float(a), float(b)) for a, b in spans if b > a]
        pieces = self._detail_span.get((pid, key))
        if pieces and spans:
            self._detail_span[(pid, key)] = [(lo, hi, r) for pa, pb, r in pieces
                                             for lo, hi in _minus((pa, pb), spans)]
        self._detail_req.pop(pid, None)              # a nudge asks again
        slot = _DETAIL if self._view.get(pid) is not None else _BASE
        self._reissue(panel, key, slot)
        return (pid, key, slot) in self._win_req

    def retry(self, panel) -> int:
        """The completeness badge's "Incomplete — retry" (ChartCompleteness.retry):
        each curve of `panel` the check counts (checked_keys) whose read failed gets
        a fresh retry chain (its count reset, so the backoff runs again) and is read
        again from the current spec — the base span, the wanted view. PARKED, or LIVE
        on a chart whose X the user holds: LIVE through the LIVE reads (_reissue: the
        wanted view clipped to the live edge, the window, both un-owned under the
        tail). Returns the reads asked."""
        tc = self._tc()
        if tc is None or tc.mode is Mode.PLAYING or self._reads() is None:
            return 0
        pid, n = id(panel), 0
        for key in self.checked_keys(panel):
            for slot in (_BASE, _DETAIL):
                tag = (pid, key, slot)
                if not self._fails.get(tag) or not self._idle(tag):
                    continue
                self._fails.pop(tag, None)           # a fresh chain: the backoff again
                if slot == _DETAIL:
                    self._detail_req.pop(pid, None)
                self._reissue(panel, key, slot)
                n += tag in self._win_req
            self._mark(panel, key)
        return n
