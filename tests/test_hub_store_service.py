"""The hub's Store read RPCs are bounded and never pass an error off as "no data" (SY-4).

ReadRaw / ReadRawTrace used to build the whole response before anything could fail
(+248 MB of RSS for 2M samples, then a send over the message cap), and every read
RPC turned a store exception into an EMPTY success, which a client cannot tell from
a window that holds nothing. Now a read is COUNTED first: over the request's
max_values a paging client gets no data and total_values (and splits the window);
an old client (max_values 0) gets RESOURCE_EXHAUSTED before anything is read. A
store failure aborts INTERNAL. The servicer is called directly with a fake context.
"""

import asyncio

import numpy as np
import pytest

grpc = pytest.importorskip("grpc")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb  # noqa: E402
from hub import service as hub_service  # noqa: E402
from hub.service import StoreServicer  # noqa: E402

from ferrodac.store import ZarrStore  # noqa: E402

KEY = "dev/g1"
BASE = 1_700_000_000.0


class _AbortError(Exception):
    pass


class _Ctx:
    """A grpc.aio context stand-in whose abort raises (as the real one does)."""

    def __init__(self):
        self.code = None
        self.detail = ""

    async def abort(self, code, detail=""):
        self.code = code
        self.detail = detail
        raise _AbortError(detail)


def _store(tmp_path, n=300_000):
    st = ZarrStore(tmp_path / "hub.zarr")
    st.add_source(KEY)
    t = BASE + np.arange(n, dtype="f8") * 0.001
    st.append(KEY, t, np.arange(n, dtype="f8"), epoch="e1")
    return st, t


def _call(method, req):
    ctx = _Ctx()
    try:
        return asyncio.run(method(req, ctx)), ctx
    except _AbortError:
        return None, ctx


def test_readraw_refuses_oversize_with_total_for_paging_clients(tmp_path):
    st, t = _store(tmp_path)
    svc = StoreServicer(st)
    req = pb.RawRequest(source=KEY, t0=t[0], t1=t[-1], max_values=100_000)
    resp, ctx = _call(svc.ReadRaw, req)
    assert ctx.code is None
    assert len(resp.t) == 0 and len(resp.v) == 0
    assert resp.total_values == 300_000
    # a window within the cap is served whole, with its count
    req = pb.RawRequest(source=KEY, t0=t[0], t1=t[999], max_values=100_000)
    resp, ctx = _call(svc.ReadRaw, req)
    assert ctx.code is None and resp.total_values == 1000
    np.testing.assert_array_equal(np.asarray(resp.t), t[:1000])


def test_readraw_legacy_oversize_aborts_before_materialising(tmp_path, monkeypatch):
    st, t = _store(tmp_path, n=5000)
    monkeypatch.setattr(hub_service, "_LEGACY_MAX_SCALARS", 1000)

    def boom(*_a, **_k):
        raise AssertionError("read_raw must not run for an oversize legacy read")
    monkeypatch.setattr(st, "read_raw", boom)
    svc = StoreServicer(st)
    resp, ctx = _call(svc.ReadRaw, pb.RawRequest(source=KEY, t0=t[0], t1=t[-1]))
    assert resp is None
    assert ctx.code == grpc.StatusCode.RESOURCE_EXHAUSTED, (ctx.code, ctx.detail)


def test_readrawtrace_counts_scans_times_bins_and_names_epochs(tmp_path, monkeypatch):
    st = ZarrStore(tmp_path / "hub.zarr")
    st.add_source("rga/spec", dtype="trace")
    ax = np.linspace(1, 50, 16)
    t = BASE + np.arange(40, dtype="f8")
    st.append_traces("rga/spec", t[:20], ax, np.ones((20, 16)), epoch="t1")
    st.append_traces("rga/spec", t[20:], ax, 2 * np.ones((20, 16)), epoch="t2")
    svc = StoreServicer(st)
    resp, ctx = _call(svc.ReadRawTrace, pb.RawRequest(
        source="rga/spec", t0=t[0], t1=t[-1], max_values=100))
    assert ctx.code is None and not resp.blocks and resp.total_values == 40 * 16
    resp, ctx = _call(svc.ReadRawTrace, pb.RawRequest(
        source="rga/spec", t0=t[0], t1=t[-1], max_values=10_000))
    assert [b.epoch for b in resp.blocks] == ["t1", "t2"]
    assert resp.total_values == 40 * 16
    monkeypatch.setattr(hub_service, "_LEGACY_MAX_TRACE_VALUES", 100)
    resp, ctx = _call(svc.ReadRawTrace, pb.RawRequest(
        source="rga/spec", t0=t[0], t1=t[-1]))
    assert resp is None and ctx.code == grpc.StatusCode.RESOURCE_EXHAUSTED


def test_read_errors_are_status_not_empty(tmp_path, monkeypatch):
    st, t = _store(tmp_path, n=100)

    def broken(*_a, **_k):
        raise OSError("disk gone")
    for name in ("count_raw", "read_raw", "coverage", "query", "count_raw_trace",
                 "read_raw_trace_blocks"):
        monkeypatch.setattr(st, name, broken)
    svc = StoreServicer(st)
    for method, req in (
            (svc.ReadRaw, pb.RawRequest(source=KEY, t0=t[0], t1=t[-1],
                                        max_values=1000)),
            (svc.ReadRaw, pb.RawRequest(source=KEY, t0=t[0], t1=t[-1])),
            (svc.ReadRawTrace, pb.RawRequest(source=KEY, t0=t[0], t1=t[-1])),
            (svc.GetCoverage, pb.CoverageRequest(source=KEY)),
            (svc.Query, pb.QueryRequest(source=KEY, t0=t[0], t1=t[-1]))):
        resp, ctx = _call(method, req)
        assert resp is None, method
        assert ctx.code == grpc.StatusCode.INTERNAL, (method, ctx.code)
        assert "disk gone" in ctx.detail


def test_unknown_source_and_missing_store_answer_empty(tmp_path):
    st, t = _store(tmp_path, n=10)
    svc = StoreServicer(st)
    resp, ctx = _call(svc.GetCoverage, pb.CoverageRequest(source="nope"))
    assert ctx.code is None and list(resp.intervals) == []
    resp, ctx = _call(svc.ReadRaw, pb.RawRequest(source="nope", t0=0, t1=1e12,
                                                 max_values=5))
    assert ctx.code is None and len(resp.t) == 0 and resp.total_values == 0
    none = StoreServicer(None)
    resp, ctx = _call(none.ReadRaw, pb.RawRequest(source=KEY, t0=0, t1=1e12))
    assert ctx.code is None and len(resp.t) == 0
