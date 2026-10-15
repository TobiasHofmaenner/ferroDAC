"""The hub's durable-store servicers and how the hub opens its stores (SY-5).

A hub without a durable store (HUB_STORE_DIR unset) is a legitimate live-only
hub: its read RPCs answer empty. It must not pretend to accept sync, though:
GetSyncState / PushChunk (and the VideoStore's GetVideoState / PushSegment)
abort FAILED_PRECONDITION, so an agent reports an error instead of a false
'synced' and re-uploading its whole history every pass. A segment push the hub
does not end up holding aborts INTERNAL, and a store directory that is set but
fails to open stops the hub at startup unless HUB_STORE_OPTIONAL /
HUB_VIDEO_OPTIONAL is 1.
"""

import asyncio

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
import grpc  # noqa: E402
from ferrodac_contract.v1 import data_plane_pb2 as pb  # noqa: E402

KEY = "sim:gauge:A/p"
BASE = 1_700_000_000.0


class _AbortError(Exception):
    pass


class _Ctx:
    """A grpc.aio context stand-in whose abort records the status and raises (as
    the real one does)."""

    def __init__(self):
        self.code = None
        self.detail = None

    async def abort(self, code, detail=""):
        self.code, self.detail = code, detail
        raise _AbortError(detail)


def _call(rpc_method, request):
    """Run one servicer RPC; returns (response or None when it aborted, ctx)."""
    ctx = _Ctx()

    async def run():
        try:
            return await rpc_method(request, ctx)
        except _AbortError:
            return None
    return asyncio.run(run()), ctx


def _stream(*messages):
    async def gen():
        for m in messages:
            yield m
    return gen()


def test_storeless_hub_refuses_sync():
    from hub.service import StoreServicer
    svc = StoreServicer(None)

    resp, ctx = _call(svc.GetSyncState, pb.SyncStateRequest())
    assert resp is None
    assert ctx.code == grpc.StatusCode.FAILED_PRECONDITION
    assert "no durable store" in ctx.detail

    chunk = pb.Chunk(source=KEY, epoch="s1", dtype="scalar", t=[BASE, BASE + 1],
                     v=[1.0, 2.0], start=0)
    resp, ctx = _call(svc.PushChunk, chunk)
    assert resp is None                               # no ChunkAck(n=0) to misread
    assert ctx.code == grpc.StatusCode.FAILED_PRECONDITION
    assert "no durable store" in ctx.detail


def test_storeless_hub_refuses_video_sync():
    from hub.service import VideoStoreServicer
    svc = VideoStoreServicer(None)

    resp, ctx = _call(svc.GetVideoState, pb.VideoStateRequest())
    assert resp is None and ctx.code == grpc.StatusCode.FAILED_PRECONDITION

    seg = _stream(pb.VideoSegment(cam="camA", t0=BASE, t1=BASE + 120, data=b"X" * 10))
    resp, ctx = _call(svc.PushSegment, seg)
    assert resp is None                               # no VideoSegmentAck(bytes=0)
    assert ctx.code == grpc.StatusCode.FAILED_PRECONDITION

    cams, ctx = _call(svc.ListVideoCameras, pb.VideoCamerasRequest())
    assert ctx.code is None and list(cams.cams) == []     # reads stay empty


def test_storeless_hub_still_serves_empty_reads():
    from hub.service import StoreServicer
    svc = StoreServicer(None)

    raw, ctx = _call(svc.ReadRaw, pb.RawRequest(source=KEY, t0=0.0, t1=1e12))
    assert ctx.code is None
    assert isinstance(raw, pb.RawScalar) and list(raw.t) == [] and list(raw.v) == []

    for method, request, kind in (
            (svc.ListSources, pb.SourcesRequest(), pb.Sources),
            (svc.GetCoverage, pb.CoverageRequest(source=KEY), pb.Coverage),
            (svc.Query, pb.QueryRequest(source=KEY, t0=0.0, t1=1e12), pb.Series),
            (svc.ReadRawTrace, pb.RawRequest(source=KEY, t0=0.0, t1=1e12), pb.RawTrace)):
        resp, ctx = _call(method, request)
        assert ctx.code is None, method
        assert isinstance(resp, kind) and resp == kind(), method


def test_video_push_commit_failure_is_an_error(tmp_path, monkeypatch):
    from ferrodac.core.videostore import VideoStore
    from hub.service import VideoStoreServicer
    store = VideoStore(str(tmp_path / "video"))
    svc = VideoStoreServicer(store)
    monkeypatch.setattr(store, "commit", lambda *a, **k: False)   # the file never lands

    seg = _stream(pb.VideoSegment(cam="camA", t0=BASE, t1=BASE + 120, data=b"A" * 64),
                  pb.VideoSegment(data=b"B" * 64))
    resp, ctx = _call(svc.PushSegment, seg)
    assert resp is None
    assert ctx.code == grpc.StatusCode.INTERNAL
    assert "not stored" in ctx.detail
    assert store.segments("camA") == []


def test_video_push_acks_bytes_and_a_held_segment(tmp_path):
    """A stored segment acks its byte count; re-pushing one the hub already holds
    acks 0 without an error (the client may still mark it synced)."""
    from ferrodac.core.videostore import VideoStore
    from hub.service import VideoStoreServicer
    store = VideoStore(str(tmp_path / "video"))
    svc = VideoStoreServicer(store)

    def push():
        return _call(svc.PushSegment, _stream(
            pb.VideoSegment(cam="camA", t0=BASE, t1=BASE + 120, data=b"A" * 64),
            pb.VideoSegment(data=b"B" * 64)))

    resp, ctx = push()
    assert ctx.code is None and resp.bytes == 128
    assert store.read_segment_bytes("camA", BASE) == b"A" * 64 + b"B" * 64
    resp, ctx = push()                                # already held
    assert ctx.code is None and resp.bytes == 0
    assert len(store.segments("camA")) == 1


def test_open_store_fails_fast(tmp_path, monkeypatch):
    from hub.main import _open_store
    monkeypatch.delenv("HUB_STORE_OPTIONAL", raising=False)
    not_a_dir = tmp_path / "hub.zarr"
    not_a_dir.write_text("a regular file where the store should be")

    with pytest.raises(SystemExit) as ei:
        _open_store(str(not_a_dir))
    assert "failed to open" in str(ei.value.code)
    assert _open_store(None) is None                  # unset: live-only, not an error
    assert _open_store("") is None

    monkeypatch.setenv("HUB_STORE_OPTIONAL", "1")
    assert _open_store(str(not_a_dir)) is None        # the escape hatch


def test_open_video_store_fails_fast(tmp_path, monkeypatch):
    from hub.main import _open_video_store
    monkeypatch.delenv("HUB_VIDEO_OPTIONAL", raising=False)
    not_a_dir = tmp_path / "video"
    not_a_dir.write_text("a regular file where the video store should be")

    with pytest.raises(SystemExit) as ei:
        _open_video_store(str(not_a_dir))
    assert "failed to open" in str(ei.value.code)
    assert _open_video_store(None) is None

    monkeypatch.setenv("HUB_VIDEO_OPTIONAL", "1")
    assert _open_video_store(str(not_a_dir)) is None

    ok = _open_video_store(str(tmp_path / "fresh" / "video"))   # created on open
    assert ok is not None and (tmp_path / "fresh" / "video").is_dir()


@pytest.mark.integration
def test_storeless_hub_over_grpc(tmp_path):
    """Real gRPC, a hub built without stores: the agent's sync pass raises
    HubStoreUnavailable (not 'synced N'), the video pass raises, and no local
    segment is marked hub-confirmed."""
    import numpy as np

    from ferrodac.core.videostore import VideoStore
    from ferrodac.core.videosync import VideoSyncEngine
    from ferrodac.net.sync import GrpcSyncTransport, HubStoreUnavailable
    from ferrodac.net.videosync import GrpcVideoTransport
    from ferrodac.store import SyncEngine, ZarrStore
    from hub.main import build_server

    local = ZarrStore(tmp_path / "local")
    local.add_source(KEY)
    t = BASE + np.arange(50.0)
    local.append(KEY, t, np.sin(t), epoch="s1")
    video = VideoStore(str(tmp_path / "video"))
    path = video.segment_path("camA", BASE)
    with open(path, "wb") as fh:
        fh.write(b"\x00" * 4096)
    assert video.commit("camA", BASE, BASE + 120, path)

    async def run():
        server, _ = build_server()
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        try:
            with pytest.raises(HubStoreUnavailable):
                await asyncio.to_thread(
                    SyncEngine(local, GrpcSyncTransport(channel)).sync_once)
            vtx = GrpcVideoTransport(channel)
            with pytest.raises(grpc.RpcError) as ei:
                await asyncio.to_thread(VideoSyncEngine(video, vtx).sync_once)
            assert ei.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            with pytest.raises(grpc.RpcError) as ei:   # the push itself is refused too
                await asyncio.to_thread(vtx.push_segment, "camA", BASE, BASE + 120,
                                        b"\x00" * 4096)
            assert ei.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        finally:
            channel.close()
            await server.stop(grace=0)

    asyncio.run(run())
    assert not any(e["synced"] for e in video.segments("camA"))
