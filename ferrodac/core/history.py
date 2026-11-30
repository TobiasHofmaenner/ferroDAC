"""HistoryBuffer — a bounded, always-on ring of recent readings.

The data plane's hot tier (in RAM): it lets a chart redraw on demand and lets
Record reach *backwards* (pre-roll) when the start marker is dragged before the
moment Record was pressed. Values are stored as plain floats (`scalar_value`:
bools as 0/1, numpy scalars converted); image/trace/text/complex values and
unconvertible ones (np.timedelta64, ints beyond float range) are skipped —
this is the scalar history, not a frame store. Partial (preview) readings are
skipped too, and so are readings with a non-finite timestamp (a NaN never
compares, so it would break the ring's order and stall eviction; an inf would
evict every real sample).

Each key's ring is always sorted by time and bounded by the window: a reading
stamped before the ring's newest (a backward clock step, or a stray reading
from the future followed by normal ones) clears the key's ring, which restarts
on the new clock (the durable store keeps the older samples).

Storage: per key, parallel numpy arrays (t, value, status) whose live region
[lo, hi) is sorted by t, so a time slice is two `searchsorted` calls — O(log n
+ k) in the ring size n and the k samples returned, never a walk over the ring
(the old deque cost ~50 ms per read at 1 kHz × 300 s, paid per key per play
tick). Appends write past `hi`, eviction advances `lo`, a restart moves `lo` up
to `hi`, and growth copies into NEW arrays: memory below `hi` is never
rewritten. Each ring also keeps what the RAM tier's coverage needs in O(1):
its newest ok (status 0) sample, its failed-sample count, and the largest step
between consecutive ok samples (a monotonic deque, O(1) amortized per sample).

Thread-safe (DESIGN §21.2): `feed` runs on the engine drain while reads come
from resolver worker threads. One lock guards the per-key bookkeeping; a read
holds it for two searchsorted calls, a batch for its array stores and eviction
bookkeeping. The per-sample Python work of `feed` runs before taking it, and
reads copy their views after releasing it — safe because published memory is
never rewritten.
"""

from __future__ import annotations

import math
import threading
from collections import deque

import numpy as np

from .reading import scalar_value


def _empty():
    return np.empty(0, dtype="f8"), np.empty(0, dtype="f8")


class _Pending:
    """One key's readings from a single `feed` batch, gathered before the lock."""

    __slots__ = ("ts", "vs", "ss", "restart", "nbad", "first_ok", "last_ok", "steps")

    def __init__(self):
        self.restart = False         # a backward step inside the batch → clear the ring
        self._reset()

    def _reset(self):
        self.ts, self.vs, self.ss = [], [], []
        self.nbad = 0
        self.first_ok = self.last_ok = None
        self.steps = []              # (a, dt) ok→ok steps, dt strictly decreasing (see _Ring)

    def add(self, t, v, s):
        ts = self.ts
        if ts and t < ts[-1]:
            self._reset()            # backward step: only what follows it survives
            self.restart = True
            ts = self.ts
        ts.append(t)
        self.vs.append(v)
        self.ss.append(s)
        if s != 0:
            self.nbad += 1
            return
        last = self.last_ok
        if last is None:
            self.first_ok = t
        else:
            dt = t - last
            steps = self.steps
            while steps and steps[-1][1] <= dt:
                steps.pop()
            steps.append((last, dt))
        self.last_ok = t


class _Ring:
    """One key's samples: parallel arrays, live in [lo, hi), sorted by t.

    `steps` holds (a, dt) for steps between consecutive ok samples, where `a` is
    the step's left sample: only the steps not dominated by a later, at-least-as-
    large one, so dt strictly decreases and steps[0] is the largest live step
    (the sliding-window maximum). A step leaves when its left sample is evicted.
    Bookkeeping is plain Python floats so a one-sample append (the common case:
    a slow source, one reading per drain) costs a few scalar stores, not a
    dozen numpy calls."""

    __slots__ = ("t", "v", "s", "lo", "hi", "newest", "nbad", "last_ok", "steps")

    def __init__(self):
        self.t = self.v = self.s = None      # allocated on the first append
        self.lo = self.hi = 0
        self.newest = None                   # t of the newest live sample
        self.nbad = 0                        # live samples with status != 0
        self.last_ok = None                  # t of the newest live ok sample, if any
        self.steps = deque()

    def clear(self) -> None:
        self.lo = self.hi                    # no rewrite: handed-out views stay valid
        self.newest = self.last_ok = None
        self.nbad = 0
        self.steps.clear()

    def _grow(self, m: int) -> None:
        n = self.hi - self.lo
        cap = max(64, 2 * (n + m))
        t, v, s = np.empty(cap, "f8"), np.empty(cap, "f8"), np.empty(cap, "i8")
        if n:
            t[:n] = self.t[self.lo:self.hi]
            v[:n] = self.v[self.lo:self.hi]
            s[:n] = self.s[self.lo:self.hi]
        self.t, self.v, self.s = t, v, s     # new arrays: old views keep the old ones
        self.lo, self.hi = 0, n

    def append(self, p: _Pending, window: float) -> None:
        m = len(p.ts)
        if self.t is None or self.hi + m > len(self.t):
            self._grow(m)
        i = self.hi
        if m == 1:
            self.t[i], self.v[i], self.s[i] = p.ts[0], p.vs[0], p.ss[0]
        else:
            self.t[i:i + m], self.v[i:i + m], self.s[i:i + m] = p.ts, p.vs, p.ss
        self.hi = i + m
        self.newest = p.ts[-1]
        self.nbad += p.nbad
        if p.first_ok is not None:
            if self.last_ok is not None:     # the step from the ring into the batch
                dt = p.first_ok - self.last_ok
                top = p.steps[0][1] if p.steps else -1.0   # the batch's largest step
                while self.steps and self.steps[-1][1] <= max(dt, top):
                    self.steps.pop()
                if dt > top:
                    self.steps.append((self.last_ok, dt))
            self.steps.extend(p.steps)
            self.last_ok = p.last_ok
        cutoff = self.newest - window        # evict t < newest - window
        t, lo = self.t, self.lo
        if t[lo] >= cutoff:
            return
        # the steady state evicts about one sample per sample appended: a short
        # walk; a long run (a big batch, a forward clock jump) is a searchsorted
        k = 1
        while k < 8 and lo + k < self.hi and t[lo + k] < cutoff:
            k += 1
        if k == 8:
            k = int(t[lo:self.hi].searchsorted(cutoff, "left"))
        if self.nbad:
            self.nbad -= int(np.count_nonzero(self.s[lo:lo + k]))
        self.lo = lo = lo + k
        if self.hi - lo == self.nbad:        # every ok sample aged out
            self.last_ok = None
            self.steps.clear()
        elif self.steps and self.steps[0][0] < t[lo]:
            first = float(t[lo])
            while self.steps and self.steps[0][0] < first:
                self.steps.popleft()


class HistoryBuffer:
    def __init__(self, window_s: float = 300.0):
        self._window = window_s
        self._data: dict[str, _Ring] = {}
        self._lock = threading.Lock()

    def feed(self, batch) -> None:
        pend: dict[str, _Pending] = {}
        for r in batch:                      # per-sample work: before the lock
            if getattr(r, "partial", False):
                continue                     # preview frame, not a sample
            v = scalar_value(r.value)
            if v is None:
                continue
            t = float(r.t)
            if not math.isfinite(t):
                continue                     # NaN/inf stamp: not a sample
            p = pend.get(r.key)
            if p is None:
                p = pend[r.key] = _Pending()
            p.add(t, v, r.status)
        if not pend:
            return
        with self._lock:
            for key, p in pend.items():
                ring = self._data.get(key)
                if ring is None:
                    ring = self._data[key] = _Ring()
                elif p.restart or (ring.newest is not None and p.ts[0] < ring.newest):
                    ring.clear()             # backward step: restart on the new
                    #                          clock, so the ring stays sorted and
                    #                          front eviction keeps it bounded
                ring.append(p, self._window)

    def _view(self, key: str, t0: float, t1: float):
        """Views of the samples with t0 <= t <= t1, plus the ring's failed count.
        Caller holds the lock; the views may be read after releasing it."""
        ring = self._data.get(key)
        if ring is None or not t0 <= t1:
            return None
        live = ring.t[ring.lo:ring.hi]
        i = ring.lo + int(live.searchsorted(t0, "left"))
        j = ring.lo + int(live.searchsorted(t1, "right"))
        return ring.t[i:j], ring.v[i:j], ring.s[i:j], ring.nbad

    def slice(self, key: str, t0: float, t1: float) -> list:
        """[(t, value, status), ...] with t0 <= t <= t1, oldest first."""
        with self._lock:
            w = self._view(key, t0, t1)
        if w is None:
            return []
        t, v, s, _ = w
        return list(zip(t.tolist(), v.tolist(), s.tolist(), strict=True))

    def ok_window(self, key: str, t0: float, t1: float):
        """(t, value) float64 arrays of the ok (status 0) samples with
        t0 <= t <= t1, oldest first — the caller's own copies. O(log n + k)."""
        with self._lock:
            w = self._view(key, t0, t1)
        if w is None:
            return _empty()
        t, v, s, nbad = w
        if nbad:
            ok = s == 0
            return t[ok], v[ok]
        return t.copy(), v.copy()

    def ok_extent(self, key: str):
        """(first, last, max_step) over the key's ok (status 0) samples, or None
        when it holds none: the oldest and newest ok timestamps and the largest
        step between two consecutive ok ones (0.0 for a single sample). O(1),
        plus one vectorized pass to find the first ok sample when the ring also
        holds failed readings."""
        with self._lock:
            ring = self._data.get(key)
            if ring is None or ring.last_ok is None:
                return None
            last, step = ring.last_ok, (ring.steps[0][1] if ring.steps else 0.0)
            if not ring.nbad:
                return float(ring.t[ring.lo]), last, step
            t, s = ring.t[ring.lo:ring.hi], ring.s[ring.lo:ring.hi]
        return float(t[int(np.argmax(s == 0))]), last, step

    def keys(self) -> list:
        with self._lock:
            return list(self._data)

    def span(self, key: str):
        """(oldest, newest) timestamp held for `key`, or None — the presence
        test (and the failed-readings-only fallback coverage) of the RAM tier
        (DESIGN §7.4)."""
        with self._lock:
            ring = self._data.get(key)
            if ring is None or ring.hi == ring.lo:
                return None
            return float(ring.t[ring.lo]), float(ring.t[ring.hi - 1])
