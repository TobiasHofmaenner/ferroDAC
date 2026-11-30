"""Hub payload limits (HY-6): numpy-direct read protos, the PushSegment byte cap and
the hub-side disk guard.

ReadRaw / ReadRawTrace build their protos straight from the store's numpy arrays:
no per-sample Python float objects or lists (a float-by-float conversion costs
~64 B/row of Python heap for rows the wire carries at 16 B each).

PushSegment buffers a streamed segment in memory before importing it: the upload is
capped at MAX_SEGMENT_BYTES, and the import is refused while the hub's video disk is
below DISK_FLOOR_GB. Both refusals are RESOURCE_EXHAUSTED and write nothing.

The servicers are called directly under asyncio.run with a fake context (no gRPC
server).
"""

import asyncio
import tracemalloc

import numpy as np
import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
import grpc                                                   # noqa: E402

from ferrodac_contract.v1 import data_plane_pb2 as pb        # noqa: E402
from ferrodac.core.videostore import VideoStore               # noqa: E402
from ferrodac.store.zarrstore import ZarrStore                # noqa: E402
from hub import service                                       # noqa: E402
from hub.service import StoreServicer, VideoStoreServicer     # noqa: E402

BASE = 1_700_000_000.0


class _Aborted(Exception):
    pass


class _Ctx:
    """Records the status of context.abort and raises, as grpc.aio's abort does."""

    def __init__(self):
        self.code = None
        self.details = ""

    async def abort(self, code, details=""):
        self.code, self.details = code, details
        raise _Aborted(details)


# -- ReadRaw / ReadRawTrace: numpy-direct protos ------------------------------------

def _scalar_store(tmp_path):
    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/a")
    rng = np.random.default_rng(7)
    t = BASE + np.arange(20_000) * 0.01
    st.append("dev/a", t, rng.normal(size=t.size), epoch="e1")
    st.append("dev/a", t + 300.0, rng.normal(size=t.size), epoch="e2")
    return st


def test_readraw_proto_matches_read_raw(tmp_path):
    st = _scalar_store(tmp_path)
    svc = StoreServicer(st)
    for t0, t1 in [(BASE + 12.5, BASE + 410.0), (BASE - 5, BASE + 1e4), (BASE + 250, BASE + 260)]:
        rt, rv = st.read_raw("dev/a", t0, t1)
        resp = asyncio.run(svc.ReadRaw(pb.RawRequest(source="dev/a", t0=t0, t1=t1), _Ctx()))
        np.testing.assert_array_equal(np.asarray(resp.t), rt)
        np.testing.assert_array_equal(np.asarray(resp.v), rv)
    resp = asyncio.run(svc.ReadRaw(pb.RawRequest(source="nope", t0=BASE, t1=BASE + 1), _Ctx()))
    assert len(resp.t) == 0 and len(resp.v) == 0


def test_readrawtrace_proto_matches_read_raw_trace(tmp_path):
    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/b", dtype="trace")
    rng = np.random.default_rng(3)
    for epoch, m, off in (("tr1", 16, 0.0), ("tr2", 24, 100.0)):
        k = 300
        st.append_traces("dev/b", BASE + off + np.arange(k) * 0.1,
                         np.linspace(0, 1, m), rng.normal(size=(k, m)), epoch=epoch)
    svc = StoreServicer(st)
    t0, t1 = BASE + 5.0, BASE + 120.0
    blocks = st.read_raw_trace("dev/b", t0, t1)
    resp = asyncio.run(svc.ReadRawTrace(pb.RawRequest(source="dev/b", t0=t0, t1=t1), _Ctx()))
    assert len(resp.blocks) == len(blocks) == 2
    for blk, (times, Y, x) in zip(resp.blocks, blocks, strict=True):
        assert blk.m == Y.shape[1]
        np.testing.assert_array_equal(np.asarray(blk.t), times)
        np.testing.assert_array_equal(np.asarray(blk.y).reshape(-1, blk.m), Y)
        np.testing.assert_array_equal(np.asarray(blk.x), x)


class _ArrayStore:
    """read_raw / read_raw_trace hand back preallocated arrays, so any Python-heap
    allocation measured during the RPC is the proto conversion's own."""

    def __init__(self, n):
        self.t = BASE + np.arange(n) * 0.001
        self.v = np.random.default_rng(1).normal(size=n)
        self.Y = np.random.default_rng(2).normal(size=(n // 10, 10))

    def read_raw(self, uuid, t0, t1):
        return self.t, self.v

    def read_raw_trace(self, uuid, t0, t1):
        return [(self.t[:len(self.Y)], self.Y, np.arange(10.0))]

    # SY-4: the hub counts a window before it reads it, and reads trace blocks
    # with their epoch; a count under the cap takes the read path measured here
    def count_raw(self, uuid, t0, t1):
        return len(self.t)

    def count_raw_trace(self, uuid, t0, t1):
        return int(self.Y.size)

    def read_raw_trace_blocks(self, uuid, t0, t1):
        return [("e0", t, Y, x) for t, Y, x in self.read_raw_trace(uuid, t0, t1)]


def _peak_bytes(fn):
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_read_protos_build_without_python_float_lists():
    """A float-by-float list comprehension (or .tolist()) allocates a Python float
    object and a list slot per sample: ~64 B/row for (t, v). Built from the arrays,
    the proto holds the doubles in its own arena and the Python heap stays flat."""
    n = 200_000
    svc = StoreServicer(_ArrayStore(n))
    req = pb.RawRequest(source="dev/a", t0=0.0, t1=1e12)
    out = {}
    peak = _peak_bytes(lambda: out.setdefault(
        "s", asyncio.run(svc.ReadRaw(req, _Ctx()))))
    assert len(out["s"].t) == n
    assert peak < 8 * n, f"ReadRaw peaked at {peak} B of Python heap for {n} rows"
    peak = _peak_bytes(lambda: out.setdefault(
        "tr", asyncio.run(svc.ReadRawTrace(req, _Ctx()))))
    assert len(out["tr"].blocks[0].y) == n
    assert peak < 8 * n, f"ReadRawTrace peaked at {peak} B of Python heap for {n} values"


# -- PushSegment: byte cap + disk guard ---------------------------------------------

async def _stream(msgs):
    for m in msgs:
        yield m


def _segment_msgs(n_slices, size=1024, cam="camA", t0=BASE, t1=BASE + 120.0):
    msgs = [pb.VideoSegment(cam=cam, t0=t0, t1=t1, data=b"A" * size)]
    msgs += [pb.VideoSegment(data=bytes([66 + i]) * size) for i in range(n_slices - 1)]
    return msgs


class _SpyVideoStore:
    def __init__(self, free=100.0):
        self.free = free
        self.imported = []

    def free_gb(self):
        return self.free

    def import_segment(self, cam, t0, t1, data):
        self.imported.append((cam, t0, t1, data))
        return len(data)


def test_pushsegment_byte_cap(monkeypatch):
    """The upload is cut off at the message that crosses the cap, not after the
    stream is drained: buffering the whole stream and checking its size afterwards
    leaves the hub's buffer as unbounded as the client's upload."""
    monkeypatch.setattr(service, "MAX_SEGMENT_BYTES", 2048)
    store = _SpyVideoStore()
    svc = VideoStoreServicer(store)
    ctx = _Ctx()
    seen = []

    async def recording(msgs):
        for m in msgs:
            seen.append(m)
            yield m

    with pytest.raises(_Aborted):
        asyncio.run(svc.PushSegment(recording(_segment_msgs(6)), ctx))   # 6 x 1 KiB
    assert len(seen) == 3                    # 1 KiB + 1 KiB fit; the 3rd crosses 2048
    assert ctx.code == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert store.imported == []


def test_pushsegment_at_cap_imports(monkeypatch):
    monkeypatch.setattr(service, "MAX_SEGMENT_BYTES", 2048)
    store = _SpyVideoStore()
    svc = VideoStoreServicer(store)
    ack = asyncio.run(svc.PushSegment(_stream(_segment_msgs(2)), _Ctx()))
    assert ack.bytes == 2048
    assert store.imported == [("camA", BASE, BASE + 120.0, b"A" * 1024 + b"B" * 1024)]


def test_pushsegment_refuses_when_disk_low(tmp_path, monkeypatch):
    store = VideoStore(str(tmp_path / "video"))
    monkeypatch.setattr(store, "free_gb", lambda: 1.0)       # below DISK_FLOOR_GB
    svc = VideoStoreServicer(store)
    ctx = _Ctx()
    with pytest.raises(_Aborted):
        asyncio.run(svc.PushSegment(_stream(_segment_msgs(2)), ctx))
    assert ctx.code == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert "disk low" in ctx.details
    assert store.have() == set()

    monkeypatch.setattr(store, "free_gb", lambda: service.DISK_FLOOR_GB + 1.0)
    ack = asyncio.run(svc.PushSegment(_stream(_segment_msgs(2)), _Ctx()))
    assert ack.bytes == 2048
    assert store.read_segment_bytes("camA", BASE) == b"A" * 1024 + b"B" * 1024


@pytest.mark.parametrize("raw, expected", [
    (None, 1 << 30), ("", 1 << 30), ("4096", 4096), ("lots", 1 << 30), ("0", 1 << 30),
    ("-5", 1 << 30)])
def test_max_segment_bytes_env(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("HUB_MAX_SEGMENT_BYTES", raising=False)
    else:
        monkeypatch.setenv("HUB_MAX_SEGMENT_BYTES", raw)
    assert service._max_segment_bytes() == expected
