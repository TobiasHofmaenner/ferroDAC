"""The RAM tier (HistoryBuffer + RamTier): per-call cost independent of the
ring size, and results identical to the original deque implementation.

Every resolver call used to copy the WHOLE ring (a Python list comprehension
under the history lock: ~50 ms per call at 1 kHz × 300 s), paid per key per
50 ms play tick. The ring is now per-key numpy arrays sliced by searchsorted and
coverage comes from the first/last ok sample. The cost tests compare a big ring
against a small one (a ratio, so machine speed cancels); the oracle tests replay
random feeds through a copy of the old deque code and demand exactly the same
slice/span/keys/coverage/read_raw/query answers, plus the ok_extent (first, last,
max step) that coverage's fast path rests on, computed by brute force. Qt-free.
"""

from __future__ import annotations

import math
import random
import threading
import time
from collections import deque

import numpy as np
import pytest

from ferrodac.core.history import HistoryBuffer
from ferrodac.core.reading import Reading, scalar_value
from ferrodac.store import RamTier, Resolver
from ferrodac.store.decimate import downsample, interleave
from ferrodac.store.intervals import GAP_MIN_S, split_intervals

T0 = 1_700_000_000.0


# -- the old implementation, kept as the oracle -----------------------------------
class _DequeHistory:
    """HistoryBuffer as it was before the numpy ring (feed/slice/span/keys)."""

    def __init__(self, window_s=300.0):
        self._window = window_s
        self._data = {}

    def feed(self, batch):
        for r in batch:
            if getattr(r, "partial", False):
                continue
            v = scalar_value(r.value)
            if v is None:
                continue
            dq = self._data.get(r.key)
            if dq is None:
                dq = self._data[r.key] = deque()
            if dq and r.t < dq[-1][0]:
                dq.clear()
            dq.append((r.t, v, r.status))
            cutoff = r.t - self._window
            while dq and dq[0][0] < cutoff:
                dq.popleft()

    def slice(self, key, t0, t1):
        return [(t, v, s) for (t, v, s) in self._data.get(key, ()) if t0 <= t <= t1]

    def keys(self):
        return list(self._data)

    def span(self, key):
        dq = self._data.get(key)
        return (dq[0][0], dq[-1][0]) if dq else None


def _ref_coverage(h, key):
    sp = h.span(key)
    if not sp:
        return []
    ts = [t for (t, _v, s) in h.slice(key, sp[0], sp[1]) if s == 0]
    return split_intervals(np.asarray(ts, dtype="f8")) if ts else [sp]


def _ref_read_raw(h, key, t0, t1):
    pts = [(t, v) for (t, v, s) in h.slice(key, t0, t1) if s == 0]
    if not pts:
        return np.array([]), np.array([])
    return (np.array([p[0] for p in pts], dtype="f8"),
            np.array([p[1] for p in pts], dtype="f8"))


def _ref_query(h, key, t0, t1, max_points):
    t, v = _ref_read_raw(h, key, t0, t1)
    if len(t) > max_points * 2:
        f = max(2, len(t) // max_points)
        return interleave(*downsample(t, v, v, f))
    return t, v


def _ref_ok_extent(h, key):
    """(first, last, max_step) over the ok samples, brute force: pins the ring's
    sliding-max step bookkeeping, which the exact slow coverage path would hide."""
    ok = [t for (t, _v, s) in h.slice(key, -math.inf, math.inf) if s == 0]
    if not ok:
        return None
    return ok[0], ok[-1], float(max(np.diff(ok))) if len(ok) > 1 else 0.0


def _same(a, b):
    np.testing.assert_array_equal(np.asarray(a[0]), np.asarray(b[0]))
    np.testing.assert_array_equal(np.asarray(a[1]), np.asarray(b[1]))


# -- cost: independent of the ring size -------------------------------------------
def _filled(n, hz=1000.0):
    """A ring holding n contiguous ok samples at `hz` (window sized to keep all)."""
    h = HistoryBuffer(window_s=n / hz + 10.0)
    t = T0 + np.arange(n) / hz
    for i in range(0, n, 5000):
        h.feed([Reading("d", "p", float(x), float(j)) for j, x in enumerate(t[i:i + 5000])])
    return h, float(t[-1])


def _best(fn, reps=40):
    best = math.inf
    for _ in range(reps):
        a = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - a)
    return best


_OPS = {
    "read_raw": lambda tier, res, a, b: tier.read_raw("d/p", a, b),
    "query": lambda tier, res, a, b: tier.query("d/p", a, b, 2000),
    "coverage": lambda tier, res, a, b: tier.coverage("d/p"),
    "resolver.read_raw": lambda tier, res, a, b: res.read_raw("d/p", a, b, local_only=True),
}


@pytest.mark.parametrize("op", sorted(_OPS))
def test_ram_tier_cost_independent_of_ring_size(op):
    """A 50 ms play-tick slice (50 samples) costs the same on a 100 000-sample
    ring as on a 1 000-sample one. The old tier walked the whole ring in Python
    on every call: ~100x slower on the big ring."""
    fn = _OPS[op]
    cost = {}
    for n in (1_000, 100_000):
        h, last = _filled(n)
        tier = RamTier(h)
        res = Resolver([tier])
        a, b = last - 0.05, last
        assert 49 <= len(tier.read_raw("d/p", a, b)[0]) <= 51
        cost[n] = _best(lambda tier=tier, res=res, a=a, b=b: fn(tier, res, a, b))
    # generous: O(log n) bookkeeping + noise; the old code was ~100x
    assert cost[100_000] < 10 * cost[1_000] + 0.5e-3, cost


# -- equivalence with the old implementation --------------------------------------
def _random_stream(rng, n_batches):
    """Batches of readings over a few keys: fast and slow cadences, gaps on both
    sides of the 30 s gap floor, failed readings (single and runs), backward
    clock steps, partial and non-scalar readings, equal timestamps."""
    keys = ["a/fast", "a/slow", "b/mixed"]
    clock = {k: T0 for k in keys}
    cadence = {"a/fast": 0.05, "a/slow": 6.0, "b/mixed": 1.0}
    bad_run = {k: 0 for k in keys}
    for _ in range(n_batches):
        batch = []
        for _ in range(rng.randint(1, 40)):
            k = rng.choice(keys)
            x = rng.random()
            if x < 0.01:
                clock[k] -= rng.choice([0.5, 20.0, 500.0])        # backward step
            elif x < 0.03:
                clock[k] += rng.choice([10.0, 29.0, 31.0, 45.0, 100.0, 400.0])  # gap
            elif x < 0.06:
                pass                                              # equal timestamp
            else:
                clock[k] += cadence[k] * rng.uniform(0.5, 1.5)
            if bad_run[k] == 0 and rng.random() < 0.02:
                bad_run[k] = rng.randint(1, 300)
            status = 0
            if bad_run[k]:
                bad_run[k] -= 1
                status = 1
            elif rng.random() < 0.02:
                status = 2
            dev, src = k.split("/")
            y = rng.random()
            if y < 0.01:
                batch.append(Reading(dev, src, clock[k], 1.0, partial=True))
            elif y < 0.02:
                batch.append(Reading(dev, src, clock[k], "text"))
            elif y < 0.03:
                batch.append(Reading(dev, src, clock[k], True, status=status))
            else:
                batch.append(Reading(dev, src, clock[k], rng.gauss(0, 1), status=status))
        yield batch


@pytest.mark.parametrize("seed", range(6))
def test_ram_tier_matches_deque_oracle(seed):
    rng = random.Random(seed)
    window = rng.choice([60.0, 120.0, 300.0])
    new, old = HistoryBuffer(window_s=window), _DequeHistory(window_s=window)
    tier = RamTier(new)
    for batch in _random_stream(rng, 400):
        new.feed(batch)
        old.feed(batch)
        assert sorted(new.keys()) == sorted(old.keys())
        for key in old.keys():
            assert new.span(key) == old.span(key)
            assert tier.has(key)
            assert tier.coverage(key) == _ref_coverage(old, key), key
            assert new.ok_extent(key) == _ref_ok_extent(old, key), key
            sp = old.span(key)
            edges = [sp[0], sp[1], sp[0] - 1.0, sp[1] + 1.0,
                     rng.uniform(sp[0] - 5, sp[1] + 5), rng.uniform(sp[0] - 5, sp[1] + 5)]
            t0, t1 = rng.choice(edges), rng.choice(edges)
            assert new.slice(key, t0, t1) == old.slice(key, t0, t1)
            _same(tier.read_raw(key, t0, t1), _ref_read_raw(old, key, t0, t1))
            _same(tier.query(key, t0, t1, 25), _ref_query(old, key, t0, t1, 25))
    assert not tier.has("nope/x") and tier.coverage("nope/x") == []


def test_ram_coverage_splits_a_live_gap_and_heals_when_it_ages_out():
    """A > 30 s hole inside the ring splits coverage exactly like the store's
    split; once its left side is evicted the ring is one interval again, and its
    step has left the max-step bookkeeping, so coverage is back on the fast path."""
    h = HistoryBuffer(window_s=100.0)
    tier = RamTier(h)
    h.feed([Reading("d", "p", T0 + i, 1.0) for i in range(10)])           # T0..T0+9
    h.feed([Reading("d", "p", T0 + 60 + i, 1.0) for i in range(10)])      # 51 s hole
    assert tier.coverage("d/p") == [(T0, T0 + 9), (T0 + 60, T0 + 69)]
    assert h.ok_extent("d/p")[2] > GAP_MIN_S                 # the slow, exact path
    h.feed([Reading("d", "p", T0 + 70 + i, 1.0) for i in range(41)])      # newest T0+110
    assert tier.coverage("d/p") == [(T0 + 60, T0 + 110)]
    assert h.ok_extent("d/p")[2] == 1.0                      # hole expired: fast path


def test_ram_coverage_only_failed_readings_keeps_the_span():
    """A ring of failed readings only still advertises its span (as before):
    the coverage rule counts ok samples, the span counts everything."""
    h = HistoryBuffer()
    h.feed([Reading("d", "p", T0 + i, 1.0, status=1) for i in range(5)])
    assert RamTier(h).coverage("d/p") == [(T0, T0 + 4)]
    assert RamTier(h).read_raw("d/p", T0, T0 + 10)[0].size == 0
    h.feed([Reading("d", "p", T0 + 5, 1.0)])
    lo, hi = RamTier(h).coverage("d/p")[0]
    assert lo < T0 + 5 < hi and hi - lo < 0.01                  # widened lone ok sample


def test_ram_read_raw_returns_private_arrays():
    """read_raw hands out its own arrays: later feeds (growth, eviction, a clock
    step that restarts the ring) never change them, and writing to them never
    changes the ring."""
    h = HistoryBuffer(window_s=50.0)
    tier = RamTier(h)
    h.feed([Reading("d", "p", T0 + i, float(i)) for i in range(40)])
    t, v = tier.read_raw("d/p", T0, T0 + 39)
    t_copy, v_copy = t.copy(), v.copy()
    for k in range(20):                                   # grow + evict
        h.feed([Reading("d", "p", T0 + 40 + k * 10 + i, -1.0) for i in range(10)])
    h.feed([Reading("d", "p", T0 - 1000.0 + i, -2.0) for i in range(40)])    # restart
    np.testing.assert_array_equal(t, t_copy)
    np.testing.assert_array_equal(v, v_copy)
    t2, v2 = tier.read_raw("d/p", T0 - 1000.0, T0 - 961.0)
    assert len(v2) == 40
    v2[:] = 99.0
    assert [x for (_t, x, _s) in h.slice("d/p", T0 - 1000.0, T0 - 961.0)] == [-2.0] * 40


def test_ram_reads_stay_consistent_under_concurrent_feed():
    """Reads take array views under the lock and copy them after releasing it;
    that is only safe because a feed never rewrites published memory (appends
    go past the end, growth and restarts switch to new arrays). Every value
    equals its timestamp here, so a view overwritten mid-copy shows up as
    v != t or as unsorted times."""
    h = HistoryBuffer(window_s=2.0)
    tier = RamTier(h)
    stop = threading.Event()
    errors = []

    def feeder():
        rng = random.Random(1)
        t = T0
        while not stop.is_set():
            if rng.random() < 0.02:
                t -= 50.0                                    # restart the ring
            batch = []
            for _ in range(rng.randint(1, 200)):
                t += 0.001
                batch.append(Reading("d", "p", t, t))
            h.feed(batch)

    def reader():
        while not stop.is_set():
            try:
                sp = h.span("d/p")
                if sp is None:
                    continue
                t, v = tier.read_raw("d/p", sp[0] - 1.0, sp[1] + 1.0)
                assert np.array_equal(t, v), "torn read"
                assert np.all(np.diff(t) >= 0), "unsorted read"
                tier.coverage("d/p")
                tier.query("d/p", sp[0], sp[1], 50)
            except Exception as e:                            # noqa: BLE001
                errors.append(e)
                return

    threads = [threading.Thread(target=feeder)] + [threading.Thread(target=reader)
                                                    for _ in range(2)]
    for th in threads:
        th.start()
    time.sleep(1.0)
    stop.set()
    for th in threads:
        th.join(10)
    assert not errors, errors


@pytest.mark.parametrize("then", ["restart", "grow", "evict", "compact"])
def test_ring_never_rewrites_a_published_view(then):
    """The invariant behind lock-free copies, made deterministic: a view taken
    under the lock (as every read does) keeps its contents through whatever the
    feeds after it do — a clock-step restart, a growth past capacity, eviction,
    or reaching capacity with evicted room at the front (compaction)."""
    h = HistoryBuffer(window_s=30.0)
    h.feed([Reading("d", "p", T0 + i, float(i)) for i in range(20)])
    with h._lock:
        t, v, s, _ = h._view("d/p", -math.inf, math.inf)
    before = t.copy(), v.copy(), s.copy()
    if then == "restart":
        h.feed([Reading("d", "p", T0 - 500.0 + i, -1.0, status=3) for i in range(20)])
    elif then == "grow":
        h.feed([Reading("d", "p", T0 + 20 + 0.01 * i, -1.0) for i in range(500)])
    elif then == "evict":
        h.feed([Reading("d", "p", T0 + 40 + i, -1.0) for i in range(5)])
    else:                                    # one by one: front eviction, then full
        for i in range(80):
            h.feed([Reading("d", "p", T0 + 20 + i, -1.0)])
    for a, b in zip((t, v, s), before, strict=True):
        np.testing.assert_array_equal(a, b)


# -- non-finite timestamps --------------------------------------------------------
def test_history_skips_non_finite_timestamps():
    """A NaN timestamp at the head of the ring used to block eviction forever
    (nan < cutoff is False), so the ring grew without bound; an inf one evicted
    every real sample. Both are now skipped: the ring stays sorted and bounded."""
    h = HistoryBuffer(window_s=10.0)
    h.feed([Reading("d", "p", math.nan, 1.0)])
    h.feed([Reading("d", "p", T0 + 0.1 * i, 1.0) for i in range(1000)])   # 100 s
    got = [t for (t, _v, _s) in h.slice("d/p", -math.inf, math.inf)]
    assert len(got) <= 101 and got == sorted(got)
    assert h.span("d/p") == (got[0], T0 + 99.9)
    h2 = HistoryBuffer()
    h2.feed([Reading("d", "p", T0, 1.0), Reading("d", "p", math.inf, 2.0),
             Reading("d", "p", -math.inf, 3.0), Reading("d", "p", T0 + 1, 4.0)])
    assert h2.slice("d/p", -math.inf, math.inf) == [(T0, 1.0, 0), (T0 + 1, 4.0, 0)]
