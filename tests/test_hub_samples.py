"""Samples on the wire and on the hub (DESIGN §18.2).

The hub keeps samples in a JsonRecordTable shaped exactly like tags: LWW publish,
durable tombstones, snapshot-then-live watch, rollback-safe persistence; ids must be
safe ids. HubSampleSync is the RecordSync user for the channel, and the app wires
it like tags (snapshot on connect, local edits published, peers merged quietly).
"""

from __future__ import annotations

import asyncio
import glob
import json
import os

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402

from ferrodac.core.samples import Sample, SampleStore        # noqa: E402
from ferrodac.net import convert                             # noqa: E402


def _hub(path=None):
    from hub.core import Hub
    return Hub(samples_path=path)


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# -- convert -----------------------------------------------------------------------
def test_sample_round_trip():
    s = Sample("abc123", "wafer", "sapphire", ["p1", "p2"], {"batch": "B1"},
               "2026-12-02T10:00:00+00:00", "2026-12-02T11:00:00+00:00", "me", 4, False)
    w = convert.sample_to_proto(s)
    assert list(w.parents) == ["p1", "p2"] and dict(w.fields) == {"batch": "B1"}
    assert convert.sample_from_proto(w) == s
    tomb = Sample("abc123", version=5, deleted=True)
    assert convert.sample_from_proto(convert.sample_to_proto(tomb)) == tomb
    odd = Sample("x", fields={"n": 3})                 # non-string values go as strings
    assert convert.sample_from_proto(convert.sample_to_proto(odd)).fields == {"n": "3"}


# -- hub -----------------------------------------------------------------------------
def test_publish_delete_watch_and_events():
    h = _hub()
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    h.add_sample_watcher(q)
    assert h.publish_sample(pb.Sample(id="s1", name="wafer", version=1))
    assert not h.publish_sample(pb.Sample(id="s1", name="dup", version=1))
    assert h.publish_sample(pb.Sample(id="s1", name="wafer 2", version=2))
    assert not h.publish_sample(pb.Sample(id="s1", name="stale", version=1))
    assert h.delete_sample("s1", 1, "me")              # bumped to 3
    evs = _drain(q)
    assert [pb.SampleEvent.Type.Name(e.type) for e in evs] == ["ADDED", "UPDATED",
                                                                "REMOVED"]
    tomb = evs[-1].sample
    assert tomb.deleted and tomb.version == 3 and tomb.name == "wafer 2"
    assert tomb.origin_id == "me"
    h.remove_sample_watcher(q)
    assert [s.id for s in h.sample_snapshot()] == ["s1"]


def _lineage_store():
    """A -> B -> C (wafer, die, chip), every record as the hub would carry it."""
    st = SampleStore(origin_id="ferrodac@a")
    a = st.create("wafer", fields={"batch": "B1"})
    b = st.create("die", description="cut 3", parents=[a.id], fields={"x": "1"})
    c = st.create("chip", parents=[b.id])
    return st, a, b, c


def test_hub_delete_keeps_the_full_record_so_lineage_survives():
    """DeleteSample (older clients, tools): the hub's tombstone is a copy of the
    record it holds — parents, fields, description — not a bare id + name."""
    st, a, b, c = _lineage_store()
    h = _hub()
    for s in st.snapshot():
        assert h.publish_sample(convert.sample_to_proto(s))
    assert h.delete_sample(b.id, 0, "ferrodac@b")
    tomb = h.samples.get(b.id)
    assert tomb.deleted and tomb.version == b.version + 1
    assert tomb.origin_id == "ferrodac@b"
    assert list(tomb.parents) == [a.id] and dict(tomb.fields) == {"x": "1"}
    assert tomb.description == "cut 3" and tomb.name == "die"
    # every client merges the hub's tombstone: C's lineage still reaches A
    assert st.upsert(convert.sample_from_proto(tomb))
    assert st.ancestors(c.id) == [b.id, a.id]
    assert st.raw(b.id).parents == [a.id]


def test_client_tombstone_travels_as_the_full_record():
    """HubSampleSync sends a tombstone through PublishSample with the whole record
    (also right for a hub that never saw the live sample), so the hub and every
    peer keep its parents."""
    from ferrodac.net import samples as net_samples
    st, a, b, c = _lineage_store()
    sent = []

    class _Stub:
        async def PublishSample(self, req):          # noqa: N802
            sent.append(("publish", req.sample))

        async def DeleteSample(self, req):           # noqa: N802
            sent.append(("delete", req))

    sync = net_samples.HubSampleSync("127.0.0.1:1")
    sync._stub = _Stub()
    st.remove(b.id)
    asyncio.run(sync._send_one(convert.sample_to_proto(st.raw(b.id))))
    ((how, wire),) = sent
    assert how == "publish" and wire.deleted and list(wire.parents) == [a.id]
    h = _hub()                                      # a hub that never saw B live
    assert h.publish_sample(wire)
    assert list(h.samples.get(b.id).parents) == [a.id]
    peer = SampleStore()
    for s in (a, c):
        peer.upsert(convert.sample_from_proto(convert.sample_to_proto(s)))
    peer.upsert(convert.sample_from_proto(h.samples.get(b.id)))
    assert peer.ancestors(c.id) == [b.id, a.id]


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "with space", "x" * 200])
def test_unsafe_ids_are_refused(bad):
    h = _hub()
    assert not h.publish_sample(pb.Sample(id=bad, name="x", version=1))
    assert not h.delete_sample(bad, 1)
    assert h.sample_snapshot() == []


def test_servicer_refuses_unsafe_ids_and_watches_snapshot_then_live():
    from hub.service import SamplesServicer
    h = _hub()
    svc = SamplesServicer(h)

    async def run():
        ack = await svc.PublishSample(pb.PublishSampleRequest(
            sample=pb.Sample(id="../etc", version=1)), None)
        assert not ack.ok and "invalid" in ack.detail
        ack = await svc.DeleteSample(pb.DeleteSampleRequest(id="a/b", version=1), None)
        assert not ack.ok
        ack = await svc.PublishSample(pb.PublishSampleRequest(
            sample=pb.Sample(id="s1", name="one", version=1)), None)
        assert ack.ok and ack.detail == ""
        ack = await svc.PublishSample(pb.PublishSampleRequest(
            sample=pb.Sample(id="s1", name="one", version=1)), None)
        assert ack.ok and ack.detail == "stale/duplicate"
        await svc.DeleteSample(pb.DeleteSampleRequest(id="gone", version=2), None)
        gen = svc.WatchSamples(pb.WatchSamplesRequest(), None)
        snap = [await gen.__anext__(), await gen.__anext__()]
        kinds = {e.sample.id: pb.SampleEvent.Type.Name(e.type) for e in snap}
        assert kinds == {"s1": "ADDED", "gone": "REMOVED"}
        h.publish_sample(pb.Sample(id="s2", name="live", version=1))
        live = await gen.__anext__()
        assert live.sample.id == "s2"
        await gen.aclose()
        assert not h.samples.watchers

    asyncio.run(run())


def test_persistence_tombstones_and_rollback_safe_load(tmp_path):
    path = str(tmp_path / "samples.json")
    h = _hub(path)
    h.publish_sample(pb.Sample(id="s1", name="wafer", version=1, parents=["s0"],
                               fields={"k": "v"}))
    h.publish_sample(pb.Sample(id="s2", name="die", version=1))
    h.delete_sample("s2", 1)
    again = {s.id: s for s in _hub(path).sample_snapshot()}
    assert again["s1"].name == "wafer" and list(again["s1"].parents) == ["s0"]
    assert dict(again["s1"].fields) == {"k": "v"}
    assert again["s2"].deleted and again["s2"].version == 2
    # a field from a newer hub and an unreadable entry both survive a flush
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data[0]["future_field"] = {"x": 1}
    data.append({"id": "bad", "version": "not a number"})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    h2 = _hub(path)
    assert set(h2.samples.records) == {"s1", "s2"}
    h2.publish_sample(pb.Sample(id="s3", name="new", version=1))
    with open(path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert any(d.get("future_field") == {"x": 1} for d in saved if isinstance(d, dict))
    assert {"id": "bad", "version": "not a number"} in saved
    # a corrupt document is set aside, never overwritten, and the table is written
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[{broken")
    h3 = _hub(path)
    assert not h3.samples.partial and h3.sample_snapshot() == []
    h3.publish_sample(pb.Sample(id="s9", version=1))
    (aside,) = glob.glob(path + ".corrupt-*")
    with open(aside, encoding="utf-8") as fh:
        assert fh.read() == "[{broken"
    assert [s.id for s in _hub(path).sample_snapshot()] == ["s9"]


def test_samples_path_defaults_beside_the_tags_file(monkeypatch, tmp_path):
    from hub import main
    monkeypatch.delenv("HUB_SAMPLES_PATH", raising=False)
    monkeypatch.setenv("HUB_TAGS_PATH", str(tmp_path / "t" / "tags.json"))
    assert main._samples_path() == str(tmp_path / "t" / "samples.json")
    monkeypatch.setenv("HUB_SAMPLES_PATH", "/x/s.json")
    assert main._samples_path() == "/x/s.json"
    monkeypatch.delenv("HUB_SAMPLES_PATH")
    monkeypatch.delenv("HUB_TAGS_PATH")
    monkeypatch.delenv("HUB_STORE_DIR", raising=False)
    assert main._samples_path() is None


def test_hub_flushes_records_on_demand(tmp_path):
    path = str(tmp_path / "samples.json")
    tags = str(tmp_path / "tags.json")

    async def run():
        from hub.core import Hub
        h = Hub(tags_path=tags, samples_path=path)
        h.publish_sample(pb.Sample(id="s1", version=1))
        h.publish_tag(pb.Tag(id="t1", t=1.0, version=1))
        assert not os.path.exists(path)           # coalesced, not yet written
        h.flush_records()
        return os.path.exists(path) and os.path.exists(tags)

    assert asyncio.run(run())


# -- RecordSync against an older hub (no Samples service: UNIMPLEMENTED) -------------
def _rpc_error(code):
    import grpc
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(),
                                details="Method not found!")


class _FakeSamplesStub:
    """PublishSample / WatchSamples answering like the hub named by ``mode``:
    "old" (no Samples service), "down" (UNAVAILABLE) or "ok" (one event, then
    the stream stays open)."""

    def __init__(self, mode):
        self.mode = mode
        self.calls = 0

    async def PublishSample(self, req):              # noqa: N802
        import grpc
        self.calls += 1
        if self.mode == "old":
            raise _rpc_error(grpc.StatusCode.UNIMPLEMENTED)
        if self.mode == "down":
            raise _rpc_error(grpc.StatusCode.UNAVAILABLE)
        return pb.SampleAck(ok=True)

    def WatchSamples(self, req):                     # noqa: N802
        import grpc
        mode = self.mode

        async def gen():
            if mode == "old":
                raise _rpc_error(grpc.StatusCode.UNIMPLEMENTED)
            if mode == "down":
                raise _rpc_error(grpc.StatusCode.UNAVAILABLE)
            yield pb.SampleEvent(type=pb.SampleEvent.ADDED,
                                 sample=pb.Sample(id="s1", name="w", version=1))
            await asyncio.Event().wait()
        return gen()


def _session(mode, pending=()):
    """Run one RecordSync session against the fake stub; return the state notices,
    whether the session was still running (parked) after 0.3 s, and how it ended."""
    pytest.importorskip("grpc")
    from ferrodac.net.samples import HubSampleSync
    states = []
    s = HubSampleSync("127.0.0.1:1", on_state=lambda c, d: states.append((c, d)))
    for smp in pending:
        s.publish(smp)                                # not running → held for replay
    stub = _FakeSamplesStub(mode)
    s._stub_factory = lambda _ch: stub

    async def run():
        s._stop = asyncio.Event()
        task = asyncio.create_task(s._run_session(None))
        await asyncio.sleep(0.3)
        running = not task.done()
        s._stop.set()
        try:
            await asyncio.wait_for(task, 2.0)
            ended = None
        except Exception as exc:                      # noqa: BLE001 — reported to the test
            ended = exc
        return running, ended

    running, ended = asyncio.run(run())
    return s, states, running, ended


def test_an_older_hub_without_the_channel_parks_the_client_and_says_so_once():
    s, states, running, ended = _session("old", pending=[Sample("s1", "w", version=1)])
    assert running and ended is None                  # parked until stop, no 2 s loop
    assert states == [(False, "sample sync: this hub has no sample channel; "
                              "upgrade the hub")]     # never announced as connected
    assert "s1" in s._pending                         # kept for a newer hub
    s2, states2, running2, _ = _session("old")        # nothing pending: the watch says it
    assert running2 and [c for c, _d in states2] == [False]


def test_a_failed_watch_ends_the_session_with_its_error_and_no_connected():
    import grpc
    _s, states, running, ended = _session("down")
    assert not running and isinstance(ended, grpc.aio.AioRpcError)
    assert states == []                               # _loop_forever reports the error


def test_connected_is_announced_after_the_first_success():
    _s, states, running, ended = _session("ok")
    assert running and ended is None
    assert states == [(True, "sample sync connected to 127.0.0.1:1")]
    _s, states, _r, _e = _session("ok", pending=[Sample("a", version=1),
                                                 Sample("b", version=1)])
    assert [c for c, _d in states] == [True]          # once per session


@pytest.mark.integration
def test_hubsamplesync_against_a_real_hub_without_the_samples_service():
    """The reproduction: a gRPC server with only the Tags service (hub v1.0/v1.1).
    The client says once that the hub has no sample channel and parks — no
    'connected' every 2 s."""
    pytest.importorskip("grpc")
    import grpc
    from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc
    from hub.core import Hub
    from hub.service import TagsServicer

    from ferrodac.net.samples import HubSampleSync

    async def run():
        server = grpc.aio.server()
        rpc.add_TagsServicer_to_server(TagsServicer(Hub()), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        states = []
        c = HubSampleSync(f"127.0.0.1:{port}",
                          on_state=lambda ok, d: states.append((ok, d)))
        c.publish(Sample("s1", "wafer", version=1))
        c.start()
        try:
            for _ in range(60):
                await asyncio.sleep(0.1)
                if states:
                    break
            await asyncio.sleep(2.5)                  # past one 2 s back-off
        finally:
            await asyncio.to_thread(c.stop)
            await server.stop(grace=0.5)
        return states, c

    states, c = asyncio.run(run())
    assert states == [(False, "sample sync: this hub has no sample channel; "
                              "upgrade the hub")], states
    assert "s1" in c._pending


# -- the client channel: HubSampleSync against a real in-process hub ----------------
# integration: a real grpc.aio server on the asyncio.run() loop. On Windows a late
# completion for one of its calls can reach the closed Proactor loop and kill
# grpc's poller for the rest of the process, so the Windows data-plane job (-m "not
# ui and not integration") must not run it; the Linux job (-m "not ui") does. The
# channel logic is covered on every platform by the fake-stub tests above.
@pytest.mark.integration
def test_hubsamplesync_round_trip_through_a_real_hub():
    pytest.importorskip("grpc")
    from hub.main import build_server

    from ferrodac.net.samples import HubSampleSync

    async def run():
        server, hub = build_server()
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        addr = f"127.0.0.1:{port}"
        a_got, b_got = [], []
        a = HubSampleSync(addr, agent_id="A", on_sample=a_got.append)
        b = HubSampleSync(addr, agent_id="B", on_sample=b_got.append)
        a.publish(Sample("s1", "wafer", version=1))           # held, replayed
        a.start()
        b.start()
        try:
            for _ in range(50):
                await asyncio.sleep(0.1)
                if any(x.id == "s1" for x in b_got):
                    break
            assert any(x.id == "s1" and x.name == "wafer" for x in b_got), b_got
            a.publish(Sample("s1", "wafer", version=2, deleted=True))   # live delete
            for _ in range(50):
                await asyncio.sleep(0.1)
                if any(x.id == "s1" and x.deleted for x in b_got):
                    break
            assert any(x.id == "s1" and x.deleted for x in b_got), b_got
            assert hub.samples.get("s1").deleted
        finally:
            # off the server's loop: a blocking stop() would stall the server
            # while the clients tear down (cf. test_net_resilience)
            await asyncio.to_thread(a.stop)
            await asyncio.to_thread(b.stop)
            await server.stop(grace=0.5)

    asyncio.run(run())


# -- the app wiring (hubclient + app) -------------------------------------------------
def test_app_wires_the_sample_store(make_window, tmp_path):
    w = make_window(app_dir=str(tmp_path))
    store = w.samples
    assert isinstance(store, SampleStore)
    assert store.path == os.path.join(str(tmp_path), "samples.json")
    assert w.hub._samples is store
    # a sample from the hub is merged quietly (not published back) and saved
    published = []
    w.hub._samplesync = type("S", (), {"publish": lambda self, s: published.append(s)})()
    w.hub._wire_samples()
    w.hub._on_sample_gui(Sample("peer1", "from a peer", version=3))
    assert store.get("peer1").name == "from a peer" and published == []
    local = store.create("mine")
    assert [s.id for s in published] == [local.id]
    w._save_samples()
    with open(store.path, encoding="utf-8") as fh:
        assert {d["id"] for d in json.load(fh)} == {"peer1", local.id}
    # new tags are stamped with the sample mounted at their time
    from ferrodac.core.samples import open_current
    m = w.dashboard.markers
    open_current(m, local.id, 1000.0, name="mine")
    assert m.get(m.add(1500.0, "x")).refs == [f"sample:{local.id}"]
    w.hub._unwire_samples()
    w.hub._samplesync = None


def test_every_real_server_test_here_is_marked_integration():
    """Guard for the Windows data-plane job: a test in this file that starts a real
    grpc.aio server must carry @pytest.mark.integration (see above)."""
    import inspect
    import sys
    mod = sys.modules[__name__]
    me = test_every_real_server_test_here_is_marked_integration
    real = [f for n, f in vars(mod).items() if n.startswith("test_") and callable(f)
            and f is not me and ("build_server(" in inspect.getsource(f)
                 or "grpc.aio.server(" in inspect.getsource(f))]
    assert len(real) >= 2
    for f in real:
        marks = {m.name for m in getattr(f, "pytestmark", [])}
        assert "integration" in marks, f.__name__
