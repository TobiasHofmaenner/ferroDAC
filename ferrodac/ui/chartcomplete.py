"""ChartCompleteness — "is all the data in, and is it right?" per chart (DESIGN §22
I-16, the user's ask of 2026-12-15: a visual aid that says the data is all in, or
still loading and not complete yet, and the assurance that in the end it is all
there).

Each PARKED chart gets one of three states, shown as a badge in its plot's
bottom-right corner (ChartPanel.set_completeness) and summed up in the status bar
(`on_summary`):

- COMPLETE — only after the data the chart holds for its view was COMPARED with
  the coverage map (Resolver.coverage_display: the hub's GetCoverage for each
  curve's source, the local base tiers' coverage for local data), the map fetched
  after the curve's last read settled: every covered stretch of the view is drawn.
  A recording gap (not in the map) is not "missing". Never while a covered stretch
  is undrawn, failed or has a read in flight or a retry due.
- LOADING NN % — reads in flight or due, or a stretch still missing that the check
  is about to read again; NN is the share of the view's covered time that is drawn.
- INCOMPLETE — a read failed and its retries ran out (ChartFeed, I-14), the hub did
  not say which data it holds for a curve only it holds, or a stretch stayed missing
  after the re-reads. Clicking the badge (or the status bar) reads it again.

How a stretch counts as drawn: the curve's reads (ChartFeed.read_state) SERVED it,
and the curve's buffer has no hole there (`holes`): no step between two drawn
samples wider than both GAP_MIN_S and GAP_K times the local cadence — the rule the
store splits its coverage with (store.intervals.gap_threshold), so a covered
stretch with such a hole holds data the chart does not show (a hub that received it
after the read). A missing stretch is read again by `check()` (ChartFeed.reread),
at most _REREADS times per curve and navigation; a hole that a successful re-read
leaves is a real gap the map does not split (verified, not read again until the
map changes there).

"Expected" ends at "now" of the chart's last navigation or gesture
(ChartFeed.asked_until): data stamped after it is new data, not missing data, so a
parked chart at the live edge is not "loading" forever. LIVE and PLAYING show no
badge: there is nothing to load.

Display only. Reads ride the ReadService (the coverage map: one job in flight, its
result marshalled to the GUI thread); Qt-free (the panels are duck-typed).
"""

from __future__ import annotations

import logging
import time
import warnings
import weakref
from dataclasses import dataclass, field

import numpy as np

from ..store.exportcheck import span_text
from ..store.intervals import GAP_K, GAP_MIN_S
from ..store.intervals import intersect as _intersect
from ..store.intervals import merge as _merge
from ..store.intervals import subtract as _subtract
from ..store.replay import Mode

__all__ = ["COMPLETE", "INCOMPLETE", "LOADING", "ChartCheck", "ChartCompleteness",
           "CurveCheck", "holes", "span_text"]

log = logging.getLogger("ferrodac")

COMPLETE, LOADING, INCOMPLETE = "complete", "loading", "incomplete"
_RECHECK_S = 10.0       # a complete chart's coverage map is asked again this often
_SLOW_S = 2.0           # a coverage job this slow (a hung hub) ...
_BACKOFF_S = 60.0       # ... holds the periodic re-ask back this long
_REREADS = 2            # re-reads of a curve's missing stretches per navigation
_NEIGHBOURS = 8         # drawn steps each side of a hole that set its local cadence
_COV_STUCK_S = 30.0     # a coverage job not answered after this is asked again
_SETTLED = 0.01         # the view counts as settled within this share of its width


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
    fresh: bool = False                # the map was fetched after its last read


@dataclass
class ChartCheck:
    """A chart: the worst state of its curves and the drawn share (0-100; at most 99
    while not complete)."""
    state: str
    percent: int
    expected: float
    drawn: float
    curves: list = field(default_factory=list)


class ChartCompleteness:
    """The completeness check of a dashboard's charts (module docstring). Built by
    the app over its ChartFeed; `check()` runs on the app's 500 ms tick, the feed's
    `on_change` re-checks a chart as its reads move."""

    def __init__(self, feed, *, resolver, reads, time_context, panels):
        self._feed = feed
        self._resolver = resolver          # () -> Resolver | None
        self._reads = reads                # () -> ReadService | None
        self._tc = time_context            # () -> TimeContext | None
        self._panels = panels              # () -> iterable of dashboard panels
        # the clock ChartFeed stamps a settled read with (read_state()["settled"])
        self._clock = time.monotonic
        self.on_summary = None             # callback(summary | None), see summary()
        self._cov: dict = {}               # key -> (asked_at, intervals, known)
        self._cov_want: set = set()
        self._cov_busy: float | None = None   # when the job in flight was asked
        self._recheck_after = 0.0          # no periodic re-ask before (a slow hub)
        self._gen = None
        self._gap_ok: dict = {}            # (pid, key) -> holes a re-read left: gaps
        self._verify: dict = {}            # (pid, key) -> holes a re-read was asked for
        self._tries: dict = {}             # (pid, key) -> re-reads in this generation
        self._checks: dict = {}            # pid -> ChartCheck | None (shown)
        self._summary = None
        feed.on_change = self._changed

    # -- what the app and the tests read -----------------------------------------
    def state(self, panel):
        """The chart's last check (ChartCheck), or None (no badge)."""
        return self._checks.get(id(panel))

    def summary(self):
        """(state, percent, incomplete charts) over every chart with a badge, or
        None (no chart to check: LIVE, playing, no stored curve)."""
        return self._summary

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
        if tc is None or tc.mode is not Mode.PARKED or self._reads() is None:
            self._hide_all()
            return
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
                cov = self._cov.get(c.key)
                if (c.state == COMPLETE and now >= self._recheck_after
                        and (cov is None or now - cov[0] > _RECHECK_S)):
                    self._cov_want.add(c.key)            # late data: ask the map again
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
        map is asked again."""
        tc = self._tc()
        if tc is None or tc.mode is not Mode.PARKED:
            return
        if panel is None:
            targets = [p for p in self._panels()
                       if (self._checks.get(id(p)) or ChartCheck("", 0, 0, 0)).state
                       == INCOMPLETE]
        else:
            targets = [panel]
        for p in targets:
            pid = id(p)
            keys = self._feed.owned_keys(p)
            for key in keys:
                for d in (self._tries, self._gap_ok, self._verify):
                    d.pop((pid, key), None)
                cov = self._cov.get(key)
                if cov is not None:                  # stale: Loading until it is asked
                    self._cov[key] = (float("-inf"), cov[1], cov[2])
                self._cov_want.add(key)
            self._feed.retry(p)
            chk = self._evaluate(p)
            for c in (chk.curves if chk is not None else ()):
                if c.missing and c.idle:
                    self._reread(p, c)
        self._recheck_after = 0.0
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

    def _reread(self, panel, c) -> None:
        pk = (id(panel), c.key)
        n = self._tries.get(pk, 0)
        if n >= _REREADS:
            return
        if self._feed.reread(panel, c.key, c.missing):
            self._tries[pk] = n + 1
            self._verify[pk] = _merge(self._verify.get(pk, []) + list(c.missing))

    def _evaluate(self, panel):
        """The chart's ChartCheck now, or None (no badge)."""
        tc = self._tc()
        if tc is None or tc.mode is not Mode.PARKED or self._reads() is None:
            return None
        self._new_generation()
        keys = self._feed.owned_keys(panel)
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
        return ChartCheck(state, max(0, pct), expected, drawn, curves)

    def _curve(self, panel, key, lo, hi) -> CurveCheck:
        pid = id(panel)
        pk = (pid, key)
        name = panel.curve_name(key) if hasattr(panel, "curve_name") else key
        view = [(lo, hi)] if hi > lo else []
        rs = self._feed.read_state(panel, key)
        cov = self._cov.get(key)
        known = cov is not None and bool(cov[2])
        expected = _intersect(cov[1], view) if cov is not None and known else list(view)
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
        fresh = cov is not None and cov[0] >= rs["settled"]
        idle = not pending and not retrying
        if idle and fresh and known and pk in self._verify:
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
        elif not fresh:
            state = LOADING
            self._cov_want.add(key)                  # compare with a newer map
        elif not known:
            state, why = INCOMPLETE, "the hub did not say which data it holds"
        elif missing:
            if self._tries.get(pk, 0) < _REREADS:
                state = LOADING
            else:
                state, why = INCOMPLETE, "data the hub holds is still not drawn"
        else:
            state = COMPLETE
        return CurveCheck(key, name, state, exp, drawn, missing, failed, why,
                          idle=idle, fresh=fresh)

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
            if chk is None:
                fn(None)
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

    def _hide_all(self) -> None:
        for panel in list(self._panels()):
            if self._checks.get(id(panel)) is not None:
                fn = getattr(panel, "set_completeness", None)
                if fn is not None:
                    try:
                        fn(None)
                    except Exception:                # noqa: BLE001 — display-only
                        log.debug("completeness badge not hidden", exc_info=True)
        self._checks.clear()
        self._publish()

    @staticmethod
    def _tooltip(chk) -> str:
        if chk.state == COMPLETE:
            return ("Complete: every stretch of this view that the hub and this PC "
                    "hold data for is drawn (checked against their coverage).")
        lines = []
        if chk.state == LOADING:
            lines.append(f"Loading: {chk.percent} % of the time this view holds data "
                         "for is drawn.")
        else:
            lines.append("Incomplete: some data the hub or this PC holds for this view "
                         "is not drawn. Click to read it again.")
        for c in chk.curves:
            if c.state == COMPLETE:
                continue
            spans = c.failed or c.missing
            where = (", ".join(span_text(a, b) for a, b in spans[:3])
                     + (" …" if len(spans) > 3 else "")) if spans else ""
            text = f"• {c.name}: " + (c.why or ("loading" if c.state == LOADING
                                                 else "not complete"))
            if where:
                text += f" — {where}"
            lines.append(text)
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
            pct = 100 if expected <= 0 else int(100.0 * drawn / expected)
            if bad:
                summary = (INCOMPLETE, min(pct, 99), bad)
            elif loading:
                summary = (LOADING, min(pct, 99), 0)
            else:
                summary = (COMPLETE, 100, 0)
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
        """Fetch the coverage map of the wanted keys on the read pool: ONE job in
        flight (a stuck one is given up after _COV_STUCK_S); keys wanted meanwhile
        go in the next."""
        now = self._clock()
        if self._cov_busy is not None and now - self._cov_busy < _COV_STUCK_S:
            return
        if not self._cov_want:
            return
        reads, resolver = self._reads(), self._resolver()
        if reads is None or resolver is None:
            return
        fn = getattr(resolver, "coverage_display", None)
        if fn is None:
            return
        keys = sorted(self._cov_want)
        self._cov_want.clear()
        asked = now

        def work():                                  # read pool: no panel access
            return {k: fn(k) for k in keys}

        self._cov_busy = asked
        try:
            reads.call(work, key="chart-coverage-map",
                       on_result=lambda res: self._cov_done(asked, keys, res),
                       on_error=lambda exc: self._cov_done(asked, keys, None))
        except Exception:                            # noqa: BLE001 — the pool shut down
            self._cov_busy = None
            log.debug("chart coverage map not asked", exc_info=True)

    def _cov_done(self, asked, keys, res) -> None:
        """The coverage map landed (GUI thread): keep it, drop a verified gap where
        it changed, and check every chart again."""
        if self._cov_busy == asked:
            self._cov_busy = None
        if self._clock() - asked > _SLOW_S:          # a hung hub held a read worker:
            self._recheck_after = self._clock() + _BACKOFF_S   # re-ask it seldom
        for key in keys:
            got = (res or {}).get(key)
            old = self._cov.get(key)
            if got is None:                          # the job failed: not known
                self._cov[key] = (asked, old[1] if old else [], False)
                continue
            ivs, known = got
            ivs = [(float(a), float(b)) for a, b in ivs]
            if old is not None and old[1] != ivs:
                delta = _merge(_subtract(ivs, old[1]) + _subtract(old[1], ivs))
                for pk in [pk for pk in self._gap_ok if pk[1] == key]:
                    if _intersect(self._gap_ok[pk], delta):
                        self._gap_ok[pk] = _subtract(self._gap_ok[pk], delta)
                        self._tries.pop(pk, None)    # new data there: read it again
            self._cov[key] = (asked, ivs, bool(known))
        for panel in list(self._panels()):
            self._show(panel)
        self._publish()
        if self._cov_want:
            self._ask_coverage()
