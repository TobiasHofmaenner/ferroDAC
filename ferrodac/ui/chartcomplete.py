"""ChartCompleteness — "is all the data in, and is it right?" per chart (DESIGN §22
I-16, the user's ask of 2026-12-15: a visual aid that says the data is all in, or
still loading and not complete yet, and the assurance that in the end it is all
there).

Each PARKED chart, and each LIVE chart whose X the user holds — a zoom or pan, or a
linked sibling's under View ▸ Link time axes (ChartFeed.live_held): it shows a
stretch of history its gesture re-queried, drawn under the live tail (I-13 (2)) —
gets one of three states, shown as a badge in the margin under its time axis, at
the right (ChartPanel.set_completeness), and summed up in the status bar
(`on_summary`):

- COMPLETE — only after the data the chart holds for its view was COMPARED with
  the coverage map (Resolver.coverage_display: the hub's GetCoverage for each
  curve's source, asked after the curve's last read settled, and the local base
  tiers' coverage): every covered stretch of the view is drawn. A recording gap
  (not in the map) is not "missing". Never while a covered stretch is undrawn,
  failed or has a read in flight or a retry due, and never when the hub was not
  heard from after the read (with a hub attached).
- LOADING NN % — reads in flight or due, the map not asked yet since the last read,
  or a stretch still missing that the check is about to read again; NN is the
  share of the view's covered time that is drawn.
- INCOMPLETE — a read failed and its retries ran out (ChartFeed, I-14), the hub did
  not answer when asked for its map after the read (for a curve this PC holds too:
  only this PC's data could be checked) or is not attached although one is set up
  on this PC (`hub_configured`: the same — only this PC's data was checked), or a
  stretch stayed missing after its re-reads. Clicking the badge (or the status
  bar) reads it again; a map the hub did not give is asked again by itself, so the
  chart turns complete once the hub answers and nothing is missing.

How a stretch counts as drawn: the curve's reads (ChartFeed.read_state) SERVED it,
and the curve's buffer has no hole there (`holes`): no step between two drawn
samples wider than both GAP_MIN_S and GAP_K times the local cadence — the rule the
store splits its coverage with (store.intervals.gap_threshold), so a covered
stretch with such a hole holds data the chart does not show (a hub that received it
after the read). A missing stretch is read again by `check()` (ChartFeed.reread),
at most _REREADS times PER STRETCH (a hole met later, elsewhere, has its own); a
hole that a successful re-read leaves is a real gap the map does not split
(verified, not read again until the map changes there). A map that changed for a
curve (data arriving: a bench uploading its backlog) starts its re-read budget over.

The map job (the hub's coverage per curve, one GetCoverage each) rides the
ReadService: ONE job at a time, never a second while its worker still runs; it
stops asking the hub after _JOB_BUDGET_S (the rest go in the next job) or after one
ask that sat on its deadline (a hung hub), after which the hub is asked again only
every _BACKOFF_S, one curve first — so a hung hub holds at most one read worker for
one RPC timeout per minute (§21.4, I-14). A job of periodic re-asks only (the
map of a chart already compared, asked again for late data or a hub that comes
back) starts no sooner than _DUTY_K times the last job's length after it, so on a
slow hub that still answers the re-asks keep a read worker busy at most about
1 / (1 + _DUTY_K) of the time; a curve whose map is not compared yet (its first,
or after a read) is asked at once. A key a job answered is not asked again because
a tick wanted it while the job ran.

"Expected" ends at "now" of the chart's last navigation or gesture
(ChartFeed.asked_until): data stamped after it is new data, not missing data, so a
parked chart at the live edge is not "loading" forever. For a held LIVE chart that
"now" is the live edge its gesture's reads stopped at: the samples the tail appends
after it never count, so the chart neither waits for them nor turns incomplete as
the tail moves on; its missing stretches and its retry are read through the LIVE
reads (ChartFeed.reread / retry: un-owned, under the tail). A LIVE chart following
the live edge (X on autorange) and a PLAYING one show no badge: there is nothing to
load. When a held LIVE chart goes back on autorange ('A', a navigation, going live)
its badge hides and the strip is given back — LIVE no badge comes back soon; only
PLAYING keeps the strip, for the pause (every hide while playing does, the feed's
notifications at Play included, so the plot never jumps at play and pause). Curves
the window reads do not draw (processor outputs: computed from other channels, live
or from the replay re-stream) are not counted: the badge's tooltip names them, a
complete chart with such curves reads "✓ Stored data complete" (not a bare ✓) and
the status-bar summary counts them; waterfalls and spectra are not checked.

Display only. Times are the feed's clock (ChartFeed.clock: the monotonic time its
reads settle by). Qt-free (the panels are duck-typed).
"""

from __future__ import annotations

import logging
import math
import time
import warnings
import weakref
from dataclasses import dataclass, field, replace

import numpy as np

from ..store.exportcheck import span_text
from ..store.intervals import GAP_K, GAP_MIN_S
from ..store.intervals import intersect as _intersect
from ..store.intervals import merge as _merge
from ..store.intervals import subtract as _subtract
from ..store.replay import Mode
from ..store.resolver import HUB_ANSWERED, HUB_CACHED, HUB_NONE, HUB_SILENT

__all__ = ["COMPLETE", "INCOMPLETE", "LOADING", "ChartCheck", "ChartCompleteness",
           "CurveCheck", "holes", "span_text"]

log = logging.getLogger("ferrodac")

COMPLETE, LOADING, INCOMPLETE = "complete", "loading", "incomplete"
_RECHECK_S = 10.0       # a complete chart's coverage map is asked again this often
_SILENT_RECHECK_S = 10.0   # ... and one the hub did not answer for (it comes back)
_BACKOFF_S = 60.0       # after an ask that sat on its deadline (a hung hub), the hub
#                         is asked again only this often, one curve first
_HUNG_RPC_S = 0.5       # an unanswered ask this slow sat on its deadline (readtier)
_JOB_BUDGET_S = 2.0     # a map job stops asking the hub after this; the rest wait
_COV_LOST_S = 30.0      # a job whose worker finished but whose answer never came
_DUTY_K = 4.0           # the next job waits this many times the last one's length
_REREADS = 2            # re-reads of one missing stretch (per stretch, per map)
_NEIGHBOURS = 8         # drawn steps each side of a hole that set its local cadence
_SETTLED = 0.01         # the view counts as settled within this share of its width
_NEVER = -math.inf


def holes(x, spans, floor: float = GAP_MIN_S, k: float = GAP_K,
          n: int = _NEIGHBOURS) -> list:
    """The stretches of `spans` ([(a, b)], each a covered stretch of the view) in
    which the drawn sample times `x` leave a hole: a step between two drawn samples
    (each span's ends count as samples) wider than `floor` and `k` times the local
    cadence (the median of the `n` drawn steps each side). It is the store's own
    coverage split rule, measured on the drawing, so a covered stretch with such a
    hole holds data the chart does not show. A narrower step is not told from the
    cadence; the read bookkeeping answers there."""
    x = np.asarray(x, dtype="f8")
    x = x[np.isfinite(x)]
    if x.size > 1:
        step = np.diff(x)
        if (step < 0).any():                          # the buffer keeps x sorted;
            x = np.sort(x)                            #   a caller's array may not
            step = np.diff(x)
        x = x[np.concatenate(([True], step > 0))]     # an envelope repeats each time
    out = []
    for a, b in spans:
        a, b = float(a), float(b)
        if b - a <= floor:
            continue
        i0 = int(np.searchsorted(x, a, side="right"))
        i1 = int(np.searchsorted(x, b, side="left"))
        pts = np.concatenate(([a], x[i0:i1], [b]))
        d = np.diff(pts)
        c = np.flatnonzero(d > floor)
        if not c.size:
            continue
        pad = np.full(n, np.nan)
        dp = np.concatenate((pad, d, pad))            # dp[j + n] = d[j]
        left = dp[c[:, None] + np.arange(0, n)]       # d[c - n .. c - 1]
        right = dp[c[:, None] + np.arange(n + 1, 2 * n + 1)]   # d[c + 1 .. c + n]
        with warnings.catch_warnings():               # an all-NaN side: no neighbours
            warnings.simplefilter("ignore", RuntimeWarning)
            loc = np.fmax(np.nanmedian(left, axis=1), np.nanmedian(right, axis=1))
        loc = np.nan_to_num(loc, nan=0.0)
        for i in c[d[c] > k * loc]:
            out.append((float(pts[i]), float(pts[i + 1])))
    return out


def _length(spans) -> float:
    return float(sum(b - a for a, b in spans))


@dataclass
class CurveCheck:
    """One curve of a chart: its state, the seconds of the view its coverage map
    holds data in (`expected`) and of those drawn, the stretches missing (not read,
    or a hole) and failed (a read failed, retries out), and why it is not complete."""
    key: str
    name: str
    state: str
    expected: float
    drawn: float
    missing: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    why: str = ""
    idle: bool = False                 # no read in flight or due
    fresh: bool = False                # compared with a map asked after its last read
    silent: bool = False               # the hub did not answer when asked after it
    hub_checked: bool = False          # that map holds the hub's answer, given then


@dataclass
class ChartCheck:
    """A chart: the worst state of its curves and the drawn share (0-100; at most 99
    while not complete). `unchecked`: the names of its curves the check does not
    count (processor outputs, computed from other channels, not stored)."""
    state: str
    percent: int
    expected: float
    drawn: float
    curves: list = field(default_factory=list)
    unchecked: list = field(default_factory=list)


@dataclass
class _Map:
    """A curve's coverage map as the check holds it: the merged intervals, whether a
    local tier holds the series, whether the hub ever gave its part, and when (the
    feed's clock, the job's ask) a map was last COMPARABLE (the hub answered, or
    there is no hub) and the hub was last found not answering."""
    intervals: list
    local: bool = False
    hub_known: bool = False
    hub: str = HUB_NONE
    fresh_at: float = _NEVER
    silent_at: float = _NEVER
    error: bool = False                # the last ask raised (a local tier's error)


class ChartCompleteness:
    """The completeness check of a dashboard's charts (module docstring). Built by
    the app over its ChartFeed; `check()` runs on the app's 500 ms tick, the feed's
    `on_change` re-checks a chart as its reads move."""

    def __init__(self, feed, *, resolver, reads, time_context, panels,
                 hub_configured=None):
        self._feed = feed
        self._resolver = resolver          # () -> Resolver | None
        self._reads = reads                # () -> ReadService | None
        self._tc = time_context            # () -> TimeContext | None
        self._panels = panels              # () -> iterable of dashboard panels
        # () -> bool: a hub is set up on this PC — with none attached, its part of
        # the map is not known (only this PC's data can be checked)
        self._hub_configured = hub_configured or (lambda: False)
        self.on_summary = None             # callback(summary | None), see summary()
        self._cov: dict = {}               # key -> _Map
        self._cov_want: set = set()
        self._cov_urgent: set = set()      # wanted keys not compared yet: no pause
        self._job = None                   # the map job: {"asked", "running"} or None
        self._quiet_until = _NEVER         # a hung hub: not asked before (feed clock)
        self._next_job_at = _NEVER         # the last job's duty pause ends (feed clock)
        self._gen = None
        self._gap_ok: dict = {}            # (pid, key) -> holes a re-read left: gaps
        self._verify: dict = {}            # (pid, key) -> holes a re-read was asked for
        self._tries: dict = {}             # (pid, key) -> [(a, b, n)]: stretches re-read
        self._checks: dict = {}            # pid -> ChartCheck | None (shown)
        self._summary = None
        feed.on_change = self._changed

    def _clock(self) -> float:
        """The feed's clock (ChartFeed.clock): the one its reads settle by."""
        clk = getattr(self._feed, "clock", None) or time.monotonic
        return float(clk())

    # -- what the app and the tests read -----------------------------------------
    def state(self, panel):
        """The chart's last check (ChartCheck), or None (no badge)."""
        return self._checks.get(id(panel))

    def summary(self):
        """(state, percent, incomplete charts, curves not checked) over every chart
        with a badge, or None (no chart to check: LIVE with no chart held, playing,
        no stored curve)."""
        return self._summary

    def busy(self) -> bool:
        """A map job is in flight (its worker runs, or its answer is on its way)."""
        return self._job is not None

    # -- events ------------------------------------------------------------------
    def _changed(self, panel) -> None:
        """ChartFeed.on_change: the chart's read state moved — check it again."""
        self._show(panel)
        self._publish()

    def check(self) -> None:
        """The periodic pass (the app's 500 ms tick): check every chart, read a
        curve's missing stretches again once it is idle and its view settled, and
        ask the coverage map again where it is stale."""
        tc = self._tc()
        mode = None if tc is None else tc.mode
        if mode not in (Mode.PARKED, Mode.LIVE) or self._reads() is None:
            # playing: the badge comes back at the pause — its strip stays, so the
            # plot does not jump at every play / pause
            self._hide_all(keep_room=mode is Mode.PLAYING)
            return
        # LIVE: a chart following the live edge shows none (_evaluate) and gets its
        # strip back; one whose X the user holds is checked as a parked one is
        now = self._clock()
        live = set()
        for panel in list(self._panels()):
            if not hasattr(panel, "set_window_curve"):
                continue
            live.add(id(panel))
            chk = self._show(panel)
            if chk is None:
                continue
            settled = self._settled(panel)
            for c in chk.curves:
                m = self._cov.get(c.key)
                last = _NEVER if m is None else max(m.fresh_at, m.silent_at)
                if c.silent:                             # is the hub back?
                    if now - last > _SILENT_RECHECK_S:
                        self._cov_want.add(c.key)
                elif (c.state == COMPLETE or (c.state == INCOMPLETE and not c.failed)) \
                        and now - last > _RECHECK_S:     # late data: ask the map again
                    self._cov_want.add(c.key)            #   (a change re-reads it)
                if (c.state == LOADING and c.missing and c.idle and c.fresh
                        and settled):
                    self._reread(panel, c)
        for pid in [p for p in self._checks if p not in live]:
            self._checks.pop(pid, None)                  # a removed chart
        self._ask_coverage()
        self._publish()

    def retry(self, panel=None) -> None:
        """"Incomplete — retry" (the badge, or the status bar for every incomplete
        chart): failed reads get a fresh retry chain (ChartFeed.retry), missing
        stretches are read again with their re-read count reset, and the coverage
        map is asked again — the hub too, also while it is held back as hung."""
        tc = self._tc()
        if tc is None or tc.mode not in (Mode.PARKED, Mode.LIVE):
            return
        if panel is None:
            targets = [p for p in self._panels()
                       if getattr(self._checks.get(id(p)), "state", None) == INCOMPLETE]
        else:
            targets = [panel]
        for p in targets:
            pid = id(p)
            keys = self._feed.checked_keys(p)       # LIVE: a held chart's, else none
            for key in keys:
                for d in (self._tries, self._gap_ok, self._verify):
                    d.pop((pid, key), None)
                m = self._cov.get(key)
                if m is not None:                    # stale: Loading until it is asked
                    self._cov[key] = replace(m, fresh_at=_NEVER, silent_at=_NEVER)
                self._cov_want.add(key)
                self._cov_urgent.add(key)
            self._feed.retry(p)
            chk = self._evaluate(p)
            for c in (chk.curves if chk is not None else ()):
                if c.missing and c.idle:
                    self._reread(p, c)
        if targets:
            self._quiet_until = _NEVER               # the user asks the hub now
            self._next_job_at = _NEVER
        self._ask_coverage()
        for p in targets:
            self._show(p)
        self._publish()

    # -- the check ----------------------------------------------------------------
    def _new_generation(self) -> None:
        gen = self._feed.generation
        if gen != self._gen:                         # a navigation: start over
            self._gen = gen
            self._gap_ok.clear()
            self._verify.clear()
            self._tries.clear()

    def _settled(self, panel) -> bool:
        """The chart's view is where its last gesture settled (or it has none)."""
        want = self._feed.wanted_view(panel)
        if want is None:
            return True
        try:
            lo, hi = panel.x_view()
        except Exception:                            # noqa: BLE001 — a panel torn down
            return False
        tol = _SETTLED * max(1e-9, want[1] - want[0])
        return abs(lo - want[0]) <= tol and abs(hi - want[1]) <= tol

    def _tried(self, pk, span) -> int:
        """How often a stretch overlapping `span` was read again (this map)."""
        a, b = span
        return max((n for x, y, n in self._tries.get(pk, ()) if x < b and y > a),
                   default=0)

    def _reread(self, panel, c) -> None:
        pk = (id(panel), c.key)
        todo = [s for s in c.missing if self._tried(pk, s) < _REREADS]
        if not todo:
            return
        if self._feed.reread(panel, c.key, todo):
            counts = [self._tried(pk, s) + 1 for s in todo]
            self._tries.setdefault(pk, []).extend(
                (float(a), float(b), n) for (a, b), n in zip(todo, counts, strict=True))
            self._verify[pk] = _merge(self._verify.get(pk, []) + list(todo))

    def _evaluate(self, panel):
        """The chart's ChartCheck now, or None (no badge): PARKED, or LIVE while the
        user holds its X (ChartFeed.checked_keys names the curves either way)."""
        tc = self._tc()
        if tc is None or self._reads() is None:
            return None
        if tc.mode is Mode.LIVE:
            if not self._held(panel):
                return None                          # following the live edge
        elif tc.mode is not Mode.PARKED:
            return None                              # playing: advance() draws
        self._new_generation()
        keys = self._feed.checked_keys(panel)
        if not keys:
            return None
        try:
            lo, hi = panel.x_view()
        except Exception:                            # noqa: BLE001 — a panel torn down
            return None
        hi = min(hi, self._feed.asked_until(panel))
        curves = [self._curve(panel, key, lo, hi) for key in keys]
        expected = sum(c.expected for c in curves)
        drawn = sum(c.drawn for c in curves)
        states = {c.state for c in curves}
        state = (INCOMPLETE if INCOMPLETE in states else
                 LOADING if LOADING in states else COMPLETE)
        pct = 100 if expected <= 0 else int(100.0 * drawn / expected)
        if state != COMPLETE:
            pct = min(pct, 99)
        owned = set(keys)
        try:
            other = [k for k in panel.curve_keys() if k not in owned]
        except Exception:                            # noqa: BLE001 — a panel torn down
            other = []
        unchecked = [panel.curve_name(k) if hasattr(panel, "curve_name") else str(k)
                     for k in other]
        return ChartCheck(state, max(0, pct), expected, drawn, curves, unchecked)

    def _playing(self) -> bool:
        tc = self._tc()
        return tc is not None and tc.mode is Mode.PLAYING

    @staticmethod
    def _held(panel) -> bool:
        """LIVE: the chart's X is held (ChartPanel.held_x_range) — the cheap test of
        every chart on every tick before the feed is asked (ChartFeed.live_held)."""
        fn = getattr(panel, "held_x_range", None)
        try:
            return fn is not None and fn() is not None
        except Exception:                            # noqa: BLE001 — a panel torn down
            return False

    def _curve(self, panel, key, lo, hi) -> CurveCheck:
        pid = id(panel)
        pk = (pid, key)
        name = panel.curve_name(key) if hasattr(panel, "curve_name") else key
        view = [(lo, hi)] if hi > lo else []
        rs = self._feed.read_state(panel, key)
        m = self._cov.get(key) or _Map([])          # no map yet: asked, never answered
        settled = rs["settled"]
        fresh = m.fresh_at >= settled
        silent = not fresh and m.silent_at >= settled
        # where data is: the map, unless nothing says where (no map yet, or a hub
        # that never answered for a series no local tier holds) — then the view
        mapped = (m.local or m.hub_known or m.hub == HUB_NONE) and key in self._cov
        expected = _intersect(m.intervals, view) if mapped else list(view)
        exp = _length(expected)
        pending = bool(rs["due"] or _intersect(_merge(rs["inflight"]), view))
        failed = _intersect(rs["failed"], expected)
        retrying = _intersect(rs["retrying"], expected)
        unread = _subtract(expected, rs["served"])
        try:
            drawn_x = panel.drawn_x(key, lo, hi)
        except Exception:                            # noqa: BLE001 — a curve torn down
            drawn_x = np.empty(0)
        gaps = _subtract(_merge(holes(drawn_x, expected)), self._gap_ok.get(pk, []))
        idle = not pending and not retrying
        if idle and fresh and pk in self._verify:
            # the re-read landed: a hole it left is a gap the map does not split
            # (every tier answered and holds nothing there, I-14) — not missing
            ok = _intersect(gaps, self._verify.pop(pk))
            if ok:
                self._gap_ok[pk] = _merge(self._gap_ok.get(pk, []) + ok)
                gaps = _subtract(gaps, ok)
        missing = _subtract(_merge(unread + gaps), _merge(failed + retrying))
        lost = _intersect(_merge(failed + retrying + missing), expected)
        drawn = max(0.0, exp - _length(lost))
        why = ""
        if pending or retrying:
            state = LOADING
        elif failed:
            state, why = INCOMPLETE, "the hub did not answer"
        elif fresh:
            if not missing:
                state = COMPLETE
            elif any(self._tried(pk, s) < _REREADS for s in missing):
                state = LOADING                      # read again by the next pass
            else:
                state, why = INCOMPLETE, "data the hub holds is still not drawn"
        elif silent:
            state = INCOMPLETE
            if m.error:
                why = "its list of stretches could not be read (see the Log)"
            elif m.hub == HUB_NONE:
                why = ("the hub is not connected, so only this PC's data could be "
                       "checked (the hub may hold more): connect to it to check")
            elif m.local:
                why = ("the hub did not answer, so only this PC's data could be "
                       "checked (the hub may hold more)")
            elif not m.hub_known:
                why = "the hub did not say which data it holds"
            else:
                why = ("the hub did not answer, so the drawing could not be "
                       "checked against what it holds now")
        else:
            state = LOADING
            self._cov_want.add(key)                  # compare with a newer map
            self._cov_urgent.add(key)                #   (not a re-ask: at once)
        return CurveCheck(key, name, state, exp, drawn, missing, failed, why,
                          idle=idle, fresh=fresh, silent=silent,
                          hub_checked=fresh and m.hub == HUB_ANSWERED)

    # -- showing it -----------------------------------------------------------------
    def _show(self, panel):
        """Check `panel` and set its badge; returns the ChartCheck (None: hidden)."""
        if not hasattr(panel, "set_window_curve"):
            return None
        try:
            chk = self._evaluate(panel)
        except Exception:                            # noqa: BLE001 — display-only
            log.debug("chart completeness check failed", exc_info=True)
            chk = None
        pid = id(panel)
        self._checks[pid] = chk
        fn = getattr(panel, "set_completeness", None)
        if fn is None:
            return chk
        if chk is not None and getattr(panel, "on_completeness_retry", None) is None:
            ref = weakref.ref(panel)                 # weak: the panel holds the hooks
            panel.on_completeness_retry = lambda: self._retry_ref(ref)
            if hasattr(panel, "on_view_moved"):      # the view it checks moved
                panel.on_view_moved = lambda: self._moved_ref(ref)
        try:
            if chk is None and self._playing():
                # playing: the badge is back at the pause, its strip stays (so the
                # plot does not jump). The feed's notifications run this, not only
                # the 500 ms tick: Play's reconcile notifies every chart within a
                # frame, and a plain hide there gave the strip back at every play
                fn(None, keep_room=True)
            elif chk is None:
                fn(None)
            elif chk.state == COMPLETE and chk.unchecked:
                # a bare ✓ over curves it did not check would claim them too
                fn(chk.state, chk.percent, self._tooltip(chk),
                   label="✓ Stored data complete")
            else:
                fn(chk.state, chk.percent, self._tooltip(chk))
        except Exception:                            # noqa: BLE001 — display-only
            log.debug("completeness badge not shown", exc_info=True)
        return chk

    def _retry_ref(self, ref) -> None:
        panel = ref()
        if panel is not None:
            self.retry(panel)

    def _moved_ref(self, ref) -> None:
        panel = ref()
        if panel is not None and self._checks.get(id(panel)) is not None:
            self._changed(panel)                     # a drag: the badge follows the view

    def _hide_all(self, keep_room: bool = False) -> None:
        for panel in list(self._panels()):
            if self._checks.get(id(panel)) is not None:
                fn = getattr(panel, "set_completeness", None)
                if fn is not None:
                    try:
                        if keep_room:
                            fn(None, keep_room=True)
                        else:
                            fn(None)
                    except Exception:                # noqa: BLE001 — display-only
                        log.debug("completeness badge not hidden", exc_info=True)
        self._checks.clear()
        self._publish()

    @staticmethod
    def _tooltip(chk) -> str:
        lines = []
        if chk.state == COMPLETE:
            who = ("the hub and this PC hold" if any(c.hub_checked for c in chk.curves)
                   else "this PC holds")
            what = "stored curve" if chk.unchecked else "curve"
            lines.append(f"Complete: every stretch of this view that holds data is "
                         f"drawn for each {what} — checked against the list of "
                         f"stretches {who} data for.")
        elif chk.state == LOADING:
            lines.append(f"Loading: {chk.percent} % of the time this view holds data "
                         "for is drawn.")
        else:
            lines.append("Incomplete: some data the hub or this PC may hold for this "
                         "view is not drawn, or could not be checked. Click to read "
                         "it again.")
        for c in chk.curves:
            if c.state == COMPLETE:
                continue
            spans = c.failed or c.missing
            where = (", ".join(span_text(a, b) for a, b in spans[:3])
                     + (" …" if len(spans) > 3 else "")) if spans else ""
            text = f"• {c.name}: " + (c.why or ("loading" if c.state == LOADING
                                                 else "not complete"))
            if where and not c.silent:
                text += f" — {where}"
            lines.append(text)
        if chk.unchecked:
            names = ", ".join(chk.unchecked[:4]) + (" …" if len(chk.unchecked) > 4
                                                    else "")
            lines.append(f"Not checked: {names} (computed by a processor from other "
                         "channels, not read from stored data).")
        return "\n".join(lines)

    def _publish(self) -> None:
        live = {id(p) for p in self._panels()}
        checks = [c for pid, c in self._checks.items() if c is not None and pid in live]
        if not checks:
            summary = None
        else:
            expected = sum(c.expected for c in checks)
            drawn = sum(c.drawn for c in checks)
            bad = sum(1 for c in checks if c.state == INCOMPLETE)
            loading = any(c.state == LOADING for c in checks)
            unchecked = sum(len(c.unchecked) for c in checks)
            pct = 100 if expected <= 0 else int(100.0 * drawn / expected)
            if bad:
                summary = (INCOMPLETE, min(pct, 99), bad, unchecked)
            elif loading:
                summary = (LOADING, min(pct, 99), 0, unchecked)
            else:
                summary = (COMPLETE, 100, 0, unchecked)
        if summary == self._summary:
            return
        self._summary = summary
        cb = self.on_summary
        if cb is not None:
            try:
                cb(summary)
            except Exception:                        # noqa: BLE001 — display-only
                log.debug("chart completeness summary not shown", exc_info=True)

    # -- the coverage map -------------------------------------------------------------
    def _ask_coverage(self) -> None:
        """Fetch the coverage map of the wanted keys on the read pool (module
        docstring): ONE job at a time — none while one's worker still runs; one
        whose worker finished but whose answer never came is given up after
        _COV_LOST_S. Keys wanted meanwhile go in the next."""
        now = self._clock()
        job = self._job
        if job is not None:
            if job["running"] or now - job["asked"] < _COV_LOST_S:
                return
            self._job = None                         # finished, its answer lost
        if not self._cov_want:
            return
        if now < self._next_job_at and not (self._cov_want & self._cov_urgent):
            return                                   # re-asks only: the 500 ms tick
            #                                          asks once the pause is over
        reads, resolver = self._reads(), self._resolver()
        if reads is None or resolver is None:
            return
        fn = getattr(resolver, "coverage_display", None)
        if fn is None:
            return
        # the longest unasked first (never asked: first of all), so a job that stops
        # at its budget never starves the keys after it behind the periodic re-asks
        keys = sorted(self._cov_want, key=lambda k: (self._last_ask(k), k))
        self._cov_want.clear()
        quiet = now < self._quiet_until              # a hung hub: do not ask it
        job = {"asked": now, "running": True, "quiet": quiet}

        def work():                                  # read pool: no panel access
            out: dict = {}
            hung = False
            t0 = time.monotonic()
            job["t0"] = t0
            try:
                for k in keys:
                    ask = not (quiet or hung) and time.monotonic() - t0 < _JOB_BUDGET_S
                    try:
                        got = fn(k, ask_hub=ask)
                    except Exception:                # noqa: BLE001 — that key only
                        log.debug("coverage map of %s not read", k, exc_info=True)
                        got = None
                    out[k] = (got, ask)
                    if (ask and got is not None and got.hub == HUB_SILENT
                            and got.took >= _HUNG_RPC_S):
                        hung = True                  # ask no more: a hung hub
            finally:
                job["took"] = time.monotonic() - t0  # the worker's time on it
                job["running"] = False
            return out, hung

        self._job = job
        try:
            reads.call(work, key="chart-coverage-map",
                       on_result=lambda res: self._cov_done(job, keys, res),
                       on_error=lambda exc: self._cov_done(job, keys, None))
        except Exception:                            # noqa: BLE001 — the pool shut down
            self._job = None
            self._cov_want.update(keys)
            log.debug("chart coverage map not asked", exc_info=True)

    def _last_ask(self, key) -> float:
        """When the key's map was last asked (answered or not); never: -inf."""
        m = self._cov.get(key)
        return _NEVER if m is None else max(m.fresh_at, m.silent_at)

    def _cov_done(self, job, keys, res) -> None:
        """The coverage map landed (GUI thread): keep it, start the re-read budget
        over and drop a verified gap where it changed, and check every chart again."""
        if self._job is job:
            self._job = None
        out, hung = res if res is not None else ({}, False)
        asked = job["asked"]
        now = self._clock()
        if hung:                                     # a hung hub held a read worker:
            self._quiet_until = now + _BACKOFF_S     # ask it seldom
        # a slow hub that answers: the next job waits _DUTY_K times this one's
        # length, so the jobs hold a read worker a bounded share of the time
        self._next_job_at = now + _DUTY_K * float(job.get("took") or 0.0)
        quiet = job["quiet"] or hung
        hubbed = None                                # hub_configured(), asked once
        for key in keys:
            got, ask = out.get(key, (None, False))
            old = self._cov.get(key) or _Map([])
            # answered here (or not): a tick during the job wanted it again for the
            # stamps it is about to get — the next job need not ask it (a read that
            # settled after the ask puts it back, _curve)
            self._cov_want.discard(key)
            if got is None or got.hub != HUB_CACHED:
                self._cov_urgent.discard(key)
            if got is None:                          # the job (or this key) failed:
                self._cov[key] = replace(old, silent_at=asked, error=True)
                continue
            ivs = [(float(a), float(b)) for a, b in got.intervals]
            new = replace(old, intervals=ivs, local=bool(got.local),
                          hub_known=bool(got.hub_known), hub=got.hub, error=False)
            if got.hub == HUB_NONE and hubbed is None:
                hubbed = bool(self._hub_configured())
            if got.hub == HUB_ANSWERED or (got.hub == HUB_NONE and not hubbed):
                new = replace(new, fresh_at=asked)
            elif got.hub in (HUB_SILENT, HUB_NONE) or quiet:
                # asked and not answered, held back from a hung hub, or a hub set
                # up here but not attached: only this PC's part is known
                new = replace(new, silent_at=asked)
            elif got.hub == HUB_CACHED:
                self._cov_want.add(key)              # past the job's budget: next job
            if ivs != old.intervals:
                delta = _merge(_subtract(ivs, old.intervals) + _subtract(old.intervals, ivs))
                for pk in [pk for pk in set(self._gap_ok) | set(self._verify)
                           | set(self._tries) if pk[1] == key]:
                    # the map changed (data arriving): what was re-read or verified
                    # there counts for nothing, and the re-read budget starts over
                    if pk in self._gap_ok:
                        self._gap_ok[pk] = _subtract(self._gap_ok[pk], delta)
                    if pk in self._verify:
                        self._verify[pk] = _subtract(self._verify[pk], delta)
                    self._tries.pop(pk, None)
            self._cov[key] = new
        for panel in list(self._panels()):
            self._show(panel)
        self._publish()
        if self._cov_want:
            self._ask_coverage()
