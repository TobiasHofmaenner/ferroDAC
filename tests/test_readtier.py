"""HubReadTier coverage must never block the GUI thread (DESIGN §21.2).

Regression for the watchdog freezes seen with a connected hub: the resolver
partitions a window (per play tick, per redraw) by asking every tier's
coverage() ON THE GUI THREAD, and HubReadTier.coverage() used to run a blocking
gRPC GetCoverage there. Now it serves cached/stale on the main thread and
refreshes in the background, while a worker thread still blocks for a fresh
value (export / the async read facade / analysis need accuracy)."""

import threading
import time

import pytest

pytest.importorskip("grpc")

from ferrodac.net.readtier import HubReadTier  # noqa: E402


class _Ivl:
    def __init__(self, a, b):
        self.t0, self.t1 = a, b


class _Resp:
    def __init__(self, ivs):
        self.intervals = [_Ivl(a, b) for a, b in ivs]


class _Stub:
    def __init__(self):
        self.calls = []

    def GetCoverage(self, req, timeout=None):   # noqa: N802 — mimics the gRPC stub
        self.calls.append(req.source)
        return _Resp([(1.0, 2.0)])


def _tier(reads=None):
    t = HubReadTier.__new__(HubReadTier)        # bypass __init__ (needs a real channel)
    t.stub = _Stub()
    t.token = ""
    t.timeout = 1.0
    t._cov_ttl = 3.0
    t._cov_cache = {}
    t._cov_inflight = set()
    t._cov_lock = threading.Lock()
    t._reads = reads                            # ReadService | None (thread fallback)
    return t


def test_coverage_is_nonblocking_on_the_gui_thread():
    t = _tier()
    # main (GUI) thread, cold cache → returns [] AT ONCE, refreshes in the background
    assert t.coverage("s1") == []
    for _ in range(400):                         # let the daemon refresh land
        if t._cov_cache.get("s1"):
            break
        time.sleep(0.005)
    assert t._cov_cache["s1"][1] == [(1.0, 2.0)]     # background refresh updated the cache
    assert t.coverage("s1") == [(1.0, 2.0)]          # warm → served from cache, still no block


def test_coverage_blocks_for_a_fresh_value_off_the_gui_thread():
    t = _tier()
    out = {}

    def worker():                                # a worker (export/analysis) → accuracy
        out["cov"] = t.coverage("s2")
    th = threading.Thread(target=worker)
    th.start()
    th.join(timeout=3)
    assert out.get("cov") == [(1.0, 2.0)]        # fetched synchronously off-thread
    assert t.stub.calls == ["s2"]


class _Reads:
    """ReadService stand-in that RECORDS call() submissions without running them —
    lets a test observe the queue deterministically, then run the job by hand."""

    def __init__(self):
        self.calls = []                          # (fn, key)

    def call(self, fn, *, key, on_result=None, on_error=None):
        self.calls.append((fn, key))


def test_gui_thread_refresh_rides_the_read_service_and_dedupes():
    """§21.4: with a ReadService, the GUI-thread coverage miss submits the refresh
    to it (namespaced key) instead of spawning a 'hub-cov-refresh' thread — and the
    per-series inflight gate still coalesces a burst to ONE submission."""
    reads = _Reads()
    t = _tier(reads)
    assert t.coverage("s1") == []                # cold cache → stale-now, refresh queued
    assert [k for _f, k in reads.calls] == ["hub-cov:s1"]
    assert t.stub.calls == []                    # nothing blocked the GUI thread
    assert t.coverage("s1") == []                # refresh inflight → deduped
    assert len(reads.calls) == 1                 # ONE submission for the burst
    fn, _key = reads.calls[0]
    fn()                                         # the pool worker runs the job
    assert t.stub.calls == ["s1"]
    assert t.coverage("s1") == [(1.0, 2.0)]      # cache update IS the delivery
    assert "s1" not in t._cov_inflight           # gate released for the next TTL expiry


def test_refresh_lands_through_a_real_read_service():
    """End-to-end through store.asyncread.ReadService: the background refresh runs
    on the pool and fills the cache (resolver unused — call()-kind jobs are
    self-contained; deliver defaults to inline)."""
    from ferrodac.store.asyncread import ReadService
    reads = ReadService(None)
    t = _tier(reads)
    try:
        assert t.coverage("s3") == []            # main thread, cold → [] at once
        for _ in range(400):                     # let the pool job land
            if t._cov_cache.get("s3"):
                break
            time.sleep(0.005)
        assert t._cov_cache["s3"][1] == [(1.0, 2.0)]
        assert t.coverage("s3") == [(1.0, 2.0)]
    finally:
        reads.shutdown()


# -- paged, strict full-res reads (SY-4) ----------------------------------------
# A full-res read used to be ONE ReadRaw with a 4 s timeout: a window over the
# message cap or the timeout came back as an exception the non-strict read turned
# into "no data", and an export silently left the hub's span out. Reads now page:
# each ReadRaw carries max_values, a refused window (total_values, no data) is
# split in time and read piece by piece, and the strict/bulk reads raise.
import grpc  # noqa: E402
import numpy as np  # noqa: E402
from ferrodac_contract.v1 import data_plane_pb2 as pb  # noqa: E402

from ferrodac.net.readtier import HubReadError  # noqa: E402

PBASE = 1_700_000_000.0


class _PagingStub:
    """A hub Store stub over in-RAM arrays: bounds inclusive, max_values enforced
    the way the hub does (over it → no data + total_values; 0 → no cap)."""

    def __init__(self, t, v=None, epochs=None):
        self.t = np.asarray(t, dtype="f8")
        self.v = np.arange(len(self.t), dtype="f8") if v is None else v
        self.epochs = epochs or []                   # [(name, t[k], Y[k, m], x[m])]
        self.calls = []                              # (t0, t1, max_values, timeout)

    def ReadRaw(self, req, timeout=None):            # noqa: N802 — mimics the stub
        self.calls.append((req.t0, req.t1, req.max_values, timeout))
        m = (self.t >= req.t0) & (self.t <= req.t1)
        n = int(m.sum())
        if req.max_values and n > req.max_values:
            return pb.RawScalar(total_values=n)
        return pb.RawScalar(t=self.t[m].tolist(), v=self.v[m].tolist(), total_values=n)

    def ReadRawTrace(self, req, timeout=None):       # noqa: N802
        self.calls.append((req.t0, req.t1, req.max_values, timeout))
        blocks, n = [], 0
        for name, t, Y, x in self.epochs:
            sel = (t >= req.t0) & (t <= req.t1)
            if sel.any():
                n += int(sel.sum()) * Y.shape[1]
                blocks.append(pb.TraceBlock(t=t[sel].tolist(), y=Y[sel].ravel().tolist(),
                                            x=x.tolist(), m=Y.shape[1], epoch=name))
        if req.max_values and n > req.max_values:
            return pb.RawTrace(total_values=n)
        return pb.RawTrace(blocks=blocks, total_values=n)


def _paging_tier(stub, page_values=1000):
    chan = grpc.insecure_channel("127.0.0.1:1")      # lazy: never dialled
    t = HubReadTier(chan, timeout=4.0, bulk_timeout=30.0, page_values=page_values)
    t.stub = stub
    return t, chan


def test_read_raw_bulk_pages_exactly():
    """25k samples read in pages of <= 1000 come back EXACTLY as one read returns
    them (length, order, values), with equal-stamp runs on every first-level split
    edge (BASE + 64 i for the [BASE, BASE + 2048] window: 32 pieces), on the
    second-level edges of a dense region, and one run larger than a page (read
    unpaged once it cannot be split)."""
    rng = np.random.default_rng(7)
    t = np.sort(PBASE + rng.uniform(0.0, 2048.0, 21_000))
    runs = [np.full(40, PBASE + 64.0 * i) for i in range(33)]      # first-level edges
    runs.append(PBASE + 300.0 + rng.uniform(0.0, 64.0, 1500))      # dense: splits again
    runs.append(np.full(30, PBASE + 288.0))                          # its mid edge
    runs.append(np.full(1200, PBASE + 1000.123))                     # > one page
    t = np.sort(np.concatenate([t] + runs))[:25_000]
    stub = _PagingStub(t)
    tier, chan = _paging_tier(stub)
    try:
        for a, b in ((PBASE, PBASE + 2048.0), (PBASE + 63.5, PBASE + 1500.0),
                     (PBASE + 64.0, PBASE + 64.0)):
            stub.calls.clear()
            got_t, got_v = tier.read_raw_bulk("k", a, b)
            m = (t >= a) & (t <= b)
            np.testing.assert_array_equal(got_t, t[m])
            np.testing.assert_array_equal(got_v, stub.v[m])   # order: v is the row index
            assert all(mv in (0, 1000) for _a, _b, mv, _to in stub.calls)
            assert all(to == 30.0 for _a, _b, _mv, to in stub.calls)  # bulk timeout
        stub.calls.clear()
        tier.read_raw_bulk("k", PBASE, PBASE + 2048.0)
        assert any(mv == 0 for _a, _b, mv, _to in stub.calls)  # the >page run, unpaged
        stub.calls.clear()
        got_t, _ = tier.read_raw_strict("k", PBASE, PBASE + 2048.0)
        assert len(got_t) == 25_000
        assert {to for _a, _b, _mv, to in stub.calls} == {4.0}  # prefetch: short pages
    finally:
        chan.close()


def test_trace_pages_merge_by_epoch():
    """Trace blocks split across pages come back as ONE block per epoch, equal to
    an unpaged read: the same blocks in the same order with the same scans, also
    for an epoch that overlaps another in time."""
    rng = np.random.default_rng(3)

    def epoch(name, t0, k, m):
        t = np.sort(t0 + rng.uniform(0.0, 100.0, k))
        t[k // 2:k // 2 + 5] = t[k // 2]             # an equal-stamp run
        return (name, t, rng.normal(size=(k, m)), np.arange(float(m)))

    eps = [epoch("e1", PBASE, 400, 4), epoch("e3", PBASE + 50.0, 300, 6),
           epoch("e2", PBASE + 100.0, 500, 3)]
    stub = _PagingStub([], epochs=eps)
    tier, chan = _paging_tier(stub, page_values=200)
    try:
        a, b = PBASE - 1.0, PBASE + 201.0
        got = tier.read_raw_trace_bulk("spec", a, b)
        assert len(stub.calls) > 3                   # it did page
        assert len(got) == len(eps)                  # one block per epoch
        for (bt, by, bx), (_name, t, Y, x) in zip(got, eps, strict=True):
            np.testing.assert_array_equal(bt, t)
            np.testing.assert_array_equal(by, Y)
            np.testing.assert_array_equal(bx, x)
        # a window cutting through: still one block per epoch, rows exact
        a, b = PBASE + 30.0, PBASE + 120.0
        got = tier.read_raw_trace_strict("spec", a, b)
        want = [(t[(t >= a) & (t <= b)], Y[(t >= a) & (t <= b)])
                for _n, t, Y, _x in eps if ((t >= a) & (t <= b)).any()]
        assert len(got) == len(want)
        for (bt, by, _bx), (wt, wy) in zip(got, want, strict=True):
            np.testing.assert_array_equal(bt, wt)
            np.testing.assert_array_equal(by, wy)
    finally:
        chan.close()


class _Exhausted(grpc.RpcError):
    """What an old hub's oversize answer looks like to the client."""

    def code(self):
        return grpc.StatusCode.RESOURCE_EXHAUSTED

    def details(self):
        return "Received message larger than max (90000000 vs. 67108864)"


class _OldHubStub:
    """An old hub: ignores max_values (never sets total_values) and fails an
    oversize window with RESOURCE_EXHAUSTED."""

    def __init__(self):
        self.calls = 0

    def ReadRaw(self, req, timeout=None):            # noqa: N802
        self.calls += 1
        raise _Exhausted()

    ReadRawTrace = ReadRaw

    def GetCoverage(self, req, timeout=None):        # noqa: N802
        raise _Exhausted()


def test_old_hub_oversize_raises():
    tier, chan = _paging_tier(_OldHubStub())
    try:
        with pytest.raises(HubReadError, match="RESOURCE_EXHAUSTED"):
            tier.read_raw_bulk("k", PBASE, PBASE + 10.0)
        with pytest.raises(HubReadError, match="RESOURCE_EXHAUSTED"):
            tier.read_raw_trace_bulk("k", PBASE, PBASE + 10.0)
        with pytest.raises(HubReadError):
            tier.read_raw_strict("k", PBASE, PBASE + 10.0)
        t, v = tier.read_raw("k", PBASE, PBASE + 10.0)   # display path: still empty
        assert len(t) == 0 and len(v) == 0
        assert tier.read_raw_trace("k", PBASE, PBASE + 10.0) == []
    finally:
        chan.close()


def test_coverage_strict_raises_and_cached_coverage_keeps_the_last_known():
    tier = _tier()
    tier.bulk_timeout = 30.0
    assert tier.coverage_strict("s1") == [(1.0, 2.0)]
    assert tier.cached_coverage("s1") == [(1.0, 2.0)]
    assert tier.cached_coverage("never") == []
    tier.stub = _OldHubStub()
    with pytest.raises(HubReadError, match="RESOURCE_EXHAUSTED"):
        tier.coverage_strict("s1")
    assert tier.cached_coverage("s1") == [(1.0, 2.0)]   # untouched by the failure
