"""The tiered resolver (DESIGN §7.4) — one query() over many tiers.

A **tier** is anything implementing ``coverage(series) -> [(t0,t1), ...]`` and
``query(series, t0, t1, max_points) -> (x, y)``. ``ZarrStore`` already is one;
``RamTier`` adapts the live ``HistoryBuffer``; the remote hub becomes one later.

The resolver holds tiers **nearest → far** (RAM ring → local store → remote) and,
for a window, **partitions it into sub-ranges each served by the nearest tier
that covers it** (overlap → nearer wins: fresher + cheaper), then **stitches** the
pieces — seamlessly where data is continuous across a tier handoff, with a NaN
break only at a real coverage gap. Local-first: with no remote tier it's just
RAM + local. Qt-free.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np

from .decimate import downsample as _downsample
from .decimate import interleave as _interleave
from .intervals import GAP_JOIN_EPS, GAP_MIN_S
from .intervals import merge as _merge
from .intervals import split_intervals as _split_intervals
from .intervals import widen as _widen


class RamTier:
    """Adapts the live in-RAM HistoryBuffer to the tier protocol.

    Reads cost O(log n + k) in the ring size n and the k samples returned (the
    buffer slices its sorted per-key arrays by searchsorted), so a play tick's
    few-sample read costs the same on a 1 kHz × 300 s ring as on a near-empty
    one. Coverage is O(1) from the first/last ok sample; it takes one vectorized
    pass over the ring only while a hole wider than GAP_MIN_S is live in it (or
    the ring also holds failed readings). Failed readings (status != 0) are
    never served."""

    def __init__(self, history):
        self.history = history

    def has(self, series) -> bool:
        return self.history.span(series) is not None

    def coverage(self, series):
        # Gap-aware: a plain (oldest, newest) span would advertise ONE continuous interval
        # over a 30 s–300 s outage that the store correctly split, and _merge would union the
        # store's split back into one → the chart draws a line across a real gap again. Split
        # the ring's ok samples on the same dt rule so RAM and store agree (still one interval
        # when the ring truly is continuous — no false breaks).
        ext = self.history.ok_extent(series)
        if ext is None:                                  # no ok sample: the span, if any
            sp = self.history.span(series)
            return [sp] if sp else []
        first, last, max_step = ext
        if max_step <= GAP_MIN_S:
            # split_intervals never cuts at a step <= GAP_MIN_S, so the answer is one
            # interval from the first/last ok sample — O(1), no pass over the ring.
            return [_widen(first, last)]
        # a hole wider than the floor is live in the ring (rare: for one RAM window after
        # an outage) — the exact rule needs the cadence median, so split the ring's ok times
        t, _v = self.history.ok_window(series, -np.inf, np.inf)
        return _split_intervals(t)

    def query(self, series, t0, t1, max_points=2000):
        t, v = self.history.ok_window(series, t0, t1)
        if len(t) > max_points * 2:                      # denser than asked → bucket
            f = max(2, len(t) // max_points)
            return _interleave(*_downsample(t, v, v, f))
        return t, v

    def read_raw(self, series, t0, t1):                  # FULL-RES (replay/analysis)
        return self.history.ok_window(series, t0, t1)


_NOT_KNOWN = object()   # _partition owner of a span a tier could not say anything about


def _interval_at(tier, series, t):
    """The (lo, hi) coverage interval of ``tier`` holding ``t``, or None. The hub
    answers from its last known coverage (cached_coverage: no RPC; the partition
    that just ran asked it), a local tier from coverage()."""
    cov_fn = getattr(tier, "cached_coverage", None) or tier.coverage
    try:
        cov = cov_fn(series)
    except Exception:  # noqa: BLE001  # silent-ok: coverage not known, so no bracket
        return None
    for lo, hi in cov:
        if lo <= t <= hi:
            return float(lo), float(hi)
    return None


def _edge_sample(tier, series, edge, limit, step, probes=12):
    """``tier``'s raw sample nearest ``edge`` toward ``limit``: the last one in
    [limit, edge] (limit < edge) or the first in [edge, limit] (limit > edge), as
    (t, v), or None. Read with read_raw over a window growing x8 from ``step``, so a
    dense series costs one small read and a sparse one a few; a window never passes
    ``limit`` (the coverage interval's end: never across a real gap)."""
    rr = getattr(tier, "read_raw", None)
    if rr is None:
        return None
    before = limit < edge
    d = max(float(step), 1e-3)
    for _ in range(probes):
        a, b = (max(limit, edge - d), edge) if before else (edge, min(limit, edge + d))
        try:
            t, v = rr(series, a, b)
        except Exception:  # noqa: BLE001  # silent-ok: the edge sample is optional
            return None
        t = np.asarray(t, dtype="f8")
        v = np.asarray(v, dtype="f8")
        ok = np.isfinite(t) & np.isfinite(v)
        if ok.any():
            t, v = t[ok], v[ok]
            i = int(np.argmax(t)) if before else int(np.argmin(t))
            return float(t[i]), float(v[i])
        if (a <= limit) if before else (b >= limit):
            return None                                  # the whole interval side: none
        d *= 8.0
    return None


def _trim_to_edges(x, y, a, b):
    """A widened read's answer (see Resolver._widened) cut back to [a, b] plus ONE
    sample (an envelope bucket: every point at that x) beyond each edge. NaN epoch
    markers outside [a, b] go (the widening stayed inside one coverage interval,
    so they are no real gaps); the ones between the samples kept stay."""
    x = np.asarray(x, dtype="f8")
    y = np.asarray(y, dtype="f8")
    fin = np.isfinite(x)
    inside = fin & (x >= a) & (x <= b)
    keep = inside.copy()
    idx = np.flatnonzero(inside)
    if idx.size:
        keep[idx[0]:idx[-1] + 1] |= ~fin[idx[0]:idx[-1] + 1]
    before = fin & (x < a)
    if before.any():
        keep |= fin & (x == x[before].max())
    after = fin & (x > b)
    if after.any():
        keep |= fin & (x == x[after].min())
    return x[keep], y[keep]


HUB_NONE = "none"            # no hub tier: the local tiers are the whole map
HUB_ANSWERED = "answered"    # the hub answered just now
HUB_SILENT = "silent"        # the hub was asked just now and did not answer
HUB_CACHED = "cached"        # not asked: its last answer (if any) is in the map


class CoverageMap(NamedTuple):
    """Resolver.coverage_display's answer (DESIGN §22 I-16): ``intervals`` — where
    the local base tiers and the hub (its answer now, or its last one) say the
    series holds data, merged; ``local`` — a local base tier holds the series;
    ``hub`` — HUB_NONE / HUB_ANSWERED / HUB_SILENT / HUB_CACHED; ``hub_known`` — the
    hub's part of ``intervals`` is an answer it gave (now or before), False when it
    never answered; ``took`` — seconds the ask took (0.0: not asked)."""
    intervals: list
    local: bool
    hub: str
    hub_known: bool
    took: float


class Resolver:
    # `tiers` is REBOUND atomically on mutation (never mutated in place) and
    # readers bind it locally first — so resolver reads running on worker
    # threads (DESIGN §21.3) can never see a half-edited list when the GUI
    # attaches/detaches the hub tier. No lock on the read path.
    def __init__(self, tiers):
        self._base = list(tiers)                         # nearest → far (RAM, store)
        self._prefetch = None                            # local hub-fill cache (§12.1)
        self._remote = None                              # the hub tier
        self.tiers = list(self._base)                    # rebuilt on any mutation

    def _rebuild(self) -> None:
        # order: base locals → prefetch cache (local) → remote hub (farthest).
        # Rebound atomically (never mutated in place) so worker reads never tear.
        tiers = list(self._base)
        if self._prefetch is not None:
            tiers.append(self._prefetch)
        if self._remote is not None:
            tiers.append(self._remote)
        self.tiers = tiers

    @property
    def remote(self):
        """The hub tier, or None when no hub is attached."""
        return self._remote

    def set_remote(self, tier) -> None:
        """Attach the hub as the FARTHEST tier (local RAM/store/prefetch win on
        overlap; the hub fills history we lack locally). Replaces any prior remote."""
        self._remote = tier
        self._rebuild()

    def clear_remote(self) -> None:
        self._remote = None
        self._rebuild()

    def set_prefetch(self, tier) -> None:
        """A LOCAL cache tier consulted after the store but before the hub — the
        playback prefetcher fills it from the hub so GUI-thread reads stay local
        (§12.1). Counts as local (included in local_only reads)."""
        self._prefetch = tier
        self._rebuild()

    def _tiers(self, local_only: bool = False) -> list:
        """Atomic tier snapshot; local_only drops the remote (hub) tier — for
        callers on the GUI thread or on a per-tick cadence, where a networked
        coverage/read (4 s timeout) must never be reachable."""
        tiers = list(self.tiers)
        if local_only and self._remote is not None:
            tiers = [t for t in tiers if t is not self._remote]
        return tiers

    def coverage(self, series, local_only: bool = False):
        ivs = []
        for tier in self._tiers(local_only):
            ivs += list(tier.coverage(series))
        return _merge(ivs)

    def knows(self, series, local_only: bool = False) -> bool:
        """Does ANY tier hold this series? A cheap presence test (unlike coverage(), which
        builds every tier's interval list) for callers that only need a stored-vs-derived
        filter — a near tier's has() short-circuits before a remote tier's networked
        coverage()."""
        for tier in self._tiers(local_only):
            has = getattr(tier, "has", None)
            if has is not None:
                if has(series):
                    return True
            elif tier.coverage(series):          # tier without has() → fall back (e.g. hub)
                return True
        return False

    def query(self, series, t0, t1, max_points=2000, local_only: bool = False):
        segs = self._partition(series, t0, t1, local_only=local_only)
        owned = [(a, b, tier) for a, b, tier in segs if tier is not None]
        if not owned:
            return np.array([]), np.array([])
        total = sum(b - a for a, b, _ in owned) or 1.0
        xs, ys, prev_b = [], [], None
        for a, b, tier in owned:
            budget = max(50, int(max_points * (b - a) / total))
            qx, qy = tier.query(series, a, b, budget)
            if len(qx) == 0:
                continue
            if prev_b is not None and a > prev_b + GAP_JOIN_EPS:  # a real gap was skipped
                xs.append(np.array([np.nan])); ys.append(np.array([np.nan]))
            xs.append(np.asarray(qx)); ys.append(np.asarray(qy))
            prev_b = b
        if not xs:
            return np.array([]), np.array([])
        return np.concatenate(xs), np.concatenate(ys)

    def query_display(self, series, t0, t1, max_points=2000, local_only: bool = False,
                      bracket: bool = False):
        """query() for the CHART DISPLAY read (ChartFeed, DESIGN §22 I-14) →
        ``(x, y, failed)``. A tier that FAILS is not read as "no data here": a hub
        coverage that is not known (``coverage_known`` raises) leaves every span
        no nearer tier covers unresolved, and a hub Query that errors
        (``query_strict`` raises) leaves its own span unresolved. Those spans are
        listed in ``failed`` [(a, b), ...]; (x, y) hold what the other spans served,
        with the same budget split and NaN gap markers as query(). The chart keeps
        what it drew in a failed span and retries; a real gap (every tier answered,
        none holds data) is not in ``failed``.

        The coverage half is for a series only the hub holds (a viewer, a Timeline
        load; the prefetch cache may hold part of it). A series a LOCAL BASE tier
        (RAM, the local store) holds is partitioned as query() does — an unknown
        hub coverage reads as none, so the windows beyond its recording, its epoch
        gaps and the live edge are gaps, not failures, on an acquisition PC whose
        hub is down; a hub span it does know still fails on a Query error.

        ``bracket`` (the parked chart's read, DESIGN §22 I-15) also returns the
        sample at-or-before t0 and the one at-or-after t1 where the window opens or
        closes INSIDE a coverage interval of the tier serving that edge, so the drawn
        line reaches both window edges whatever level the read lands on (raw, a raw
        fold, a pyramid level at a recording start). Never across a real gap: the
        edge sample is looked for only within that interval. A local tier gives it
        from read_raw (_edge_sample); the hub, whose Query cannot be asked to bracket
        without a contract change, is asked for its edge segment a little wider and
        its answer trimmed to one sample (bucket) beyond each edge (_widened).

        query() itself is unchanged and keeps its contract for every other caller
        (exports, analysis, procedures, the Timeline preview): a failed tier reads
        as no data, and nothing is bracketed."""
        failed: list = []
        segs = self._partition(series, t0, t1, local_only=local_only,
                               known=not self._held_locally(series))
        owned = []
        for a, b, tier in segs:
            if tier is _NOT_KNOWN:
                failed.append((a, b))
            elif tier is not None:
                owned.append((a, b, tier))
        if not owned:
            return np.array([]), np.array([]), failed
        total = sum(b - a for a, b, _ in owned) or 1.0
        xs, ys, prev_b = [], [], None
        for a, b, tier in owned:
            budget = max(50, int(max_points * (b - a) / total))
            strict = getattr(tier, "query_strict", None)
            if strict is None:
                qx, qy = tier.query(series, a, b, budget)
            else:
                qa, qb, qn = (self._widened(tier, series, a, b, budget, t0, t1)
                              if bracket else (a, b, budget))
                try:
                    qx, qy = strict(series, qa, qb, qn)
                except Exception:  # noqa: BLE001  # silent-ok: returned as a failed span
                    failed.append((a, b))
                    continue
                if (qa, qb) != (a, b):
                    qx, qy = _trim_to_edges(qx, qy, a, b)
            if len(qx) == 0:
                continue
            if prev_b is not None and a > prev_b + GAP_JOIN_EPS:  # a real gap was skipped
                xs.append(np.array([np.nan])); ys.append(np.array([np.nan]))
            xs.append(np.asarray(qx)); ys.append(np.asarray(qy))
            prev_b = b
        failed.sort()
        x = np.concatenate(xs) if xs else np.array([])
        y = np.concatenate(ys) if ys else np.array([])
        if bracket:
            x, y = self._bracket_local(series, segs, x, y, t0, t1, max_points)
        return x, y, failed

    # -- bracketed edges (the parked chart's display read, DESIGN §22 I-15) --------
    def _bracket_local(self, series, segs, x, y, t0, t1, max_points):
        """query_display(bracket=True)'s edges from a LOCAL tier: where the window's
        first (last) segment is served by a tier whose coverage interval holding t0
        (t1) starts before t0 (ends after t1), and the envelope does not reach the
        edge, that tier's last raw sample at-or-before t0 (first at-or-after t1)
        within the interval is added. The hub's edges were bracketed by its widened
        request (see _widened)."""
        x = np.asarray(x, dtype="f8")
        y = np.asarray(y, dtype="f8")
        fin = x[np.isfinite(x)]
        step = (t1 - t0) / max(1, int(max_points))
        for i, edge in ((0, t0), (-1, t1)):
            tier = segs[i][2] if segs else None
            if tier is None or tier is _NOT_KNOWN \
                    or getattr(tier, "query_strict", None) is not None:
                continue                                 # a gap, not known, or the hub
            if fin.size and (fin.min() <= edge if i == 0 else fin.max() >= edge):
                continue                                 # the envelope reaches it already
            iv = _interval_at(tier, series, edge)
            if iv is None:
                continue
            limit = iv[0] if i == 0 else iv[1]
            if (limit >= edge) if i == 0 else (limit <= edge):
                continue                                 # the interval starts (ends) here
            got = _edge_sample(tier, series, edge, limit, step)
            if got is None:
                continue
            if i == 0:
                x, y = np.concatenate([[got[0]], x]), np.concatenate([[got[1]], y])
            else:
                x, y = np.concatenate([x, [got[0]]]), np.concatenate([y, [got[1]]])
        return x, y

    @staticmethod
    def _widened(tier, series, a, b, budget, t0, t1):
        """The hub segment [a, b]'s request when bracketing: an edge of the window
        (a == t0, b == t1) inside one of the hub's (last known) coverage intervals is
        moved out by max(2 buckets, min(GAP_MIN_S, b - a)), never past that interval,
        and the budget is scaled with the span so the density stays the same (at
        most 3x the points). Today's hub answers it unchanged (Query is plain
        ZarrStore.query); _trim_to_edges keeps one sample (bucket) beyond each edge.
        Returns (qa, qb, budget)."""
        pad = max(2.0 * (b - a) / max(1, budget), min(GAP_MIN_S, b - a))
        qa, qb = a, b
        if a == t0:
            iv = _interval_at(tier, series, a)
            if iv is not None and iv[0] < a:
                qa = max(iv[0], a - pad)
        if b == t1:
            iv = _interval_at(tier, series, b)
            if iv is not None and iv[1] > b:
                qb = min(iv[1], b + pad)
        if (qa, qb) == (a, b) or b <= a:
            return a, b, budget
        return qa, qb, max(budget, int(round(budget * (qb - qa) / (b - a))))

    def _held_locally(self, series) -> bool:
        """Does a LOCAL BASE tier (RAM, the local store) hold the series? The
        prefetch cache does not count: what it holds is the hub's data."""
        for tier in list(self._base):
            has = getattr(tier, "has", None)
            if has is not None and has(series):
                return True
        return False

    def holds_locally(self, series) -> bool:
        """Public _held_locally: does RAM or the local store hold the series (the
        prefetch cache, a copy of the hub's data, does not count)? The export check
        (store.exportcheck) asks it."""
        return self._held_locally(series)

    def coverage_display(self, series, ask_hub: bool = True) -> "CoverageMap":
        """The COVERAGE MAP the chart completeness check compares a chart's drawing
        with (ui.chartcomplete, DESIGN §22 I-16): where the local base tiers (RAM, the
        local store) and the hub say the series holds data, merged, and what the
        hub's part is (CoverageMap). Not the prefetch cache: its coverage is the
        ranges it FETCHED, empty or not, so it would call a recording gap "data".

        ``ask_hub``: ask the hub NOW, past its TTL cache (HubReadTier.
        coverage_fresh, a worker thread: blocks up to the RPC timeout); False takes
        its last answer without calling it (the check holds back from a hub that
        sat on its deadline). New: query(), coverage() and the display read are
        unchanged."""
        ivs: list = []
        for tier in list(self._base):
            ivs += list(tier.coverage(series))
        local = self._held_locally(series)
        remote = self._remote
        if remote is None:
            return CoverageMap(_merge(ivs), local, HUB_NONE, False, 0.0)
        fresh = getattr(remote, "coverage_fresh", None)
        last = getattr(remote, "coverage_last", None)
        if fresh is None or last is None:            # a hub tier without them
            try:                                     #   (older fakes): the checked read
                ck = getattr(remote, "coverage_known", None) or remote.coverage
                ivs += list(ck(series))
                return CoverageMap(_merge(ivs), local, HUB_ANSWERED, True, 0.0)
            except Exception:  # noqa: BLE001  # silent-ok: returned as not answered
                return CoverageMap(_merge(ivs), local, HUB_SILENT, False, 0.0)
        took = 0.0
        got = None
        if ask_hub:
            got, took = fresh(series)                # took None: not asked (another
        if got is not None:                          #   ask of it is in flight)
            return CoverageMap(_merge(ivs + list(got)), local, HUB_ANSWERED, True,
                               float(took))
        prev = last(series)                          # its last answer, if any
        if prev is not None:
            ivs += prev
        asked = ask_hub and took is not None
        return CoverageMap(_merge(ivs), local, HUB_SILENT if asked else HUB_CACHED,
                           prev is not None, float(took or 0.0))

    @staticmethod
    def _raw_reader(tier, name: str, strict: bool):
        """The tier's read for ``name`` ('read_raw' / 'read_raw_trace'), or None.
        Strict: its ``<name>_bulk`` (paged, long timeout: the hub), else its
        ``<name>_strict``, else ``<name>`` (a local tier); a strict read's failure
        is never caught here, so it reaches the caller."""
        if tier is None:
            return None
        for attr in ((f"{name}_bulk", f"{name}_strict", name) if strict else (name,)):
            fn = getattr(tier, attr, None)
            if fn is not None:
                return fn
        return None

    def read_raw(self, series, t0, t1, local_only: bool = False, *,
                 strict: bool = False, problems: list = None):
        """FULL-RES scalar samples stitched across tiers (nearest-wins per
        sub-range), no decimation — the replay/analysis read. Tiers without a
        read_raw (or with no data) are skipped; the hub fills what's only remote
        (unless local_only — the per-tick play path must never wait on a socket).

        ``strict`` (the export read, see read_raw_strict) asks each tier for its
        strict coverage and reads (see _partition, _raw_reader) and lets a
        failed read RAISE instead of serving the hub's span as empty; a coverage
        that could not be fetched is appended to ``problems`` (a list) as a
        sentence and its last-known value used instead.

        Segment reads are HALF-OPEN at interior handoffs: partition edges are
        coverage endpoints, i.e. real sample times, and every tier's read is
        inclusive at both ends — so a sample sitting exactly on a tier boundary
        was returned by BOTH tiers, duplicating one measurement per seam
        (invisible on a chart, a corrupt row in a CSV; the old exporter's
        {t: v} dict masked it). The boundary sample belongs to the segment that
        STARTS there — unless the next segment is an unowned gap, where this
        interval's true last sample must stay."""
        segs = self._partition(series, t0, t1, local_only=local_only, strict=strict,
                               problems=problems)
        ts, vs = [], []
        for i, (a, b, tier) in enumerate(segs):
            rr = self._raw_reader(tier, "read_raw", strict)
            if rr is None:
                continue
            t, v = rr(series, a, b)
            if len(t) and i + 1 < len(segs) and segs[i + 1][2] is not None:
                keep = np.asarray(t, dtype="f8") < b     # half-open: next owner serves b
                t, v = np.asarray(t)[keep], np.asarray(v)[keep]
            if len(t):
                ts.append(np.asarray(t, dtype="f8")); vs.append(np.asarray(v, dtype="f8"))
        if not ts:
            return np.array([]), np.array([])
        t = np.concatenate(ts); v = np.concatenate(vs)
        order = np.argsort(t, kind="stable")             # tier boundaries → re-order
        return t[order], v[order]

    def read_raw_trace(self, series, t0, t1, local_only: bool = False, *,
                       strict: bool = False, problems: list = None) -> list:
        """FULL-RES trace blocks stitched across tiers that hold traces (local
        store / hub). list of (times[k], Y[k, m], x[m]). Same half-open seam rule
        as read_raw: a scan exactly on a tier boundary must not appear twice.
        `local_only` skips the networked hub tier — the per-tick play/backfill path
        must never wait on a socket (mirrors read_raw; DESIGN §21.2). `strict` and
        `problems` as in read_raw."""
        segs = self._partition(series, t0, t1, local_only=local_only, strict=strict,
                               problems=problems)
        out = []
        for i, (a, b, tier) in enumerate(segs):
            rr = self._raw_reader(tier, "read_raw_trace", strict)
            if rr is None:
                continue
            for (bt, by, bx) in rr(series, a, b):
                if len(bt) and i + 1 < len(segs) and segs[i + 1][2] is not None:
                    keep = np.asarray(bt, dtype="f8") < b
                    bt, by = np.asarray(bt)[keep], np.asarray(by)[keep]
                if len(bt):
                    out.append((bt, by, bx))
        return out

    def read_raw_strict(self, series, t0, t1, local_only: bool = False,
                        problems: list = None):
        """read_raw(strict=True): the EXPORT read. A hub span the coverage claims
        is read in pages (read_raw_bulk) and a failed read raises; a hub coverage
        that cannot be fetched lands in ``problems`` and its last-known value is
        used."""
        return self.read_raw(series, t0, t1, local_only, strict=True,
                             problems=problems)

    def read_raw_trace_strict(self, series, t0, t1, local_only: bool = False,
                              problems: list = None) -> list:
        """read_raw_trace(strict=True); see read_raw_strict."""
        return self.read_raw_trace(series, t0, t1, local_only, strict=True,
                                   problems=problems)

    def query_trace(self, series, t0, t1, max_scans=400, local_only: bool = False) -> list:
        """Display-decimated trace blocks stitched across tiers (the waterfall
        preview path) — full-res read then ~max_scans representative scans/block."""
        out = []
        for (t, Y, x) in self.read_raw_trace(series, t0, t1, local_only=local_only):
            if len(t) > max_scans:
                idx = np.linspace(0, len(t) - 1, max_scans).astype(int)
                t, Y = t[idx], Y[idx]
            out.append((t, Y, x))
        return out

    def source_dtype(self, series) -> str:
        """First tier that actually knows the source's dtype ('trace', 'bool', …;
        'scalar' when none knows better);
        lets the replay pick read_raw vs read_raw_trace for hub-only sources too."""
        for tier in list(self.tiers):
            f = getattr(tier, "source_dtype", None)
            if f is None:
                continue
            dt = f(series)
            if dt and dt != "scalar":
                return dt
        return "scalar"

    def dtype_pending(self, series) -> bool:
        """True while a tier may still name the source's dtype (the hub tier
        before its catalog lists or settles the key): a "scalar" from
        source_dtype is then a placeholder, not an answer. Cache only."""
        for tier in list(self.tiers):
            f = getattr(tier, "dtype_pending", None)
            if f is not None and f(series):
                return True
        return False

    def _partition(self, series, t0, t1, local_only: bool = False,
                   strict: bool = False, problems: list = None, known: bool = False):
        """Tile [t0,t1] into (a, b, tier|None) segments — nearest covering tier
        wins each segment; None = a true gap (no tier has it). `strict` uses the
        coverage_strict of a tier that has one (the hub: fresh, or raises); when
        it raises, a sentence goes to ``problems`` and the tier's cached_coverage
        (its last known, [] without one) stands in. `known` (the display read,
        query_display, for a series no local base tier holds) uses the
        coverage_known of a tier that has one: when it raises, a segment no NEARER
        tier covers is owned by _NOT_KNOWN instead of being called a gap — it may
        hold that tier's data."""
        tiers = self._tiers(local_only)                  # atomic snapshot (§21.2)
        unknown_at = None                                # nearest tier that could not say
        if known:
            covs = []
            for i, tier in enumerate(tiers):
                ck = getattr(tier, "coverage_known", None)
                try:
                    covs.append(list(ck(series) if ck is not None
                                     else tier.coverage(series)))
                except Exception:  # noqa: BLE001  # silent-ok: returned as not known (failed)
                    covs.append([])
                    if unknown_at is None:
                        unknown_at = i
        else:
            covs = [self._tier_coverage(tier, series, strict, problems) for tier in tiers]
        edges = {t0, t1}
        for cov in covs:
            for a, b in cov:
                if t0 < a < t1:
                    edges.add(a)
                if t0 < b < t1:
                    edges.add(b)
        edges = sorted(edges)
        segs = []
        for a, b in zip(edges, edges[1:], strict=False):
            mid = 0.5 * (a + b)
            owner = None
            for i, cov in enumerate(covs):
                if unknown_at is not None and i >= unknown_at:
                    owner = _NOT_KNOWN                   # the unknown tier may hold it
                    break
                if any(lo <= mid <= hi for lo, hi in cov):
                    owner = tiers[i]                     # nearest tier wins
                    break
            if segs and segs[-1][2] is owner:            # merge adjacent same-owner
                segs[-1] = (segs[-1][0], b, owner)
            else:
                segs.append((a, b, owner))
        return segs

    @staticmethod
    def _tier_coverage(tier, series, strict: bool, problems) -> list:
        cs = getattr(tier, "coverage_strict", None) if strict else None
        if cs is None:
            return list(tier.coverage(series))
        try:
            return list(cs(series))
        except Exception as exc:                         # noqa: BLE001 — reported
            cached = getattr(tier, "cached_coverage", None)
            cov = list(cached(series)) if cached is not None else []
            if problems is not None:
                problems.append(
                    f"{series}: hub coverage unavailable ({exc}); used the last "
                    f"known ({len(cov)} interval(s))")
            return cov
