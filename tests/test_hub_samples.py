"""Samples on the wire and on the hub (DESIGN §18.2).

The hub keeps samples in a JsonRecordTable shaped exactly like tags: LWW publish,
durable tombstones, snapshot-then-live watch, rollback-safe persistence; ids must be
safe ids. HubSampleSync is the RecordSync user for the channel, and the app wires
it like tags (snapshot on connect, local edits published, peers merged quietly).
"""

from __future__ import annotations

import asyncio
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
    # a corrupt document is never overwritten
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[{broken")
    h3 = _hub(path)
    assert h3.samples.partial
    h3.publish_sample(pb.Sample(id="s9", version=1))
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "[{broken"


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


# -- the client channel: HubSampleSync against a real in-process hub ----------------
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
            a.stop()
            b.stop()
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
