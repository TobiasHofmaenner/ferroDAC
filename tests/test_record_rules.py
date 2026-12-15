"""The record merge rules, pinned before the record-pattern extraction (DESIGN §18.2).

Tags merge last-write-wins on ``version`` with tombstones, on the client
(MarkerModel), on the hub (Hub.publish_tag / delete_tag) and through the sync client
(HubTagSync); hub projects drop on any tombstone (ProjectManager.apply_hub_record).
These tables state the rules exactly as they behave today, so moving the predicate
to ``core/recordkind.py``, the sync to ``net/records.py`` and the hub table to
``server/hub/records.py`` cannot change them unnoticed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest

from ferrodac.core.markers import MarkerModel
from ferrodac.core.tag import Marker


def _m(mid="a", version=1, deleted=False, label="x", t=1.0):
    return Marker(mid, t, label=label, version=version, deleted=deleted)


# -- MarkerModel.upsert (a peer's write) ----------------------------------------
# (current version, current deleted, incoming version, incoming deleted) -> accepted
UPSERT_TABLE = [
    (None, False, 1, False, True),     # unknown id: always taken
    (None, False, 1, True, True),      # an unknown tombstone is stored too
    (2, False, 1, False, False),       # stale live
    (2, False, 1, True, False),        # stale tombstone
    (2, True, 1, False, False),        # stale live over a tombstone
    (2, False, 2, False, False),       # same version live/live: idempotent, no signal
    (2, False, 2, True, True),         # same version tombstone over live: accepted
    (2, True, 2, False, True),         # same version live over tombstone: accepted
    (2, True, 2, True, True),          # same version tombstone over tombstone: accepted
    (2, False, 3, False, True),        # newer live
    (2, True, 3, False, True),         # newer live resurrects a tombstone
    (2, False, 3, True, True),         # newer tombstone
]


@pytest.mark.parametrize("cur_v,cur_d,new_v,new_d,accepted", UPSERT_TABLE)
def test_markermodel_upsert_table(qapp, cur_v, cur_d, new_v, new_d, accepted):
    m = MarkerModel()
    if cur_v is not None:
        assert m.upsert(_m(version=cur_v, deleted=cur_d, label="cur"))
    qapp.processEvents()
    changed, local = [], []
    m.changed.connect(lambda: changed.append(1))
    m.tag_changed.connect(local.append)
    m.tag_removed.connect(local.append)
    assert m.upsert(_m(version=new_v, deleted=new_d, label="new")) is accepted
    qapp.processEvents()
    assert local == []                            # upsert never announces locally
    assert bool(changed) is accepted              # a rejected write signals nothing
    raw = m.raw("a")
    assert raw is not None
    assert raw.label == ("new" if accepted else "cur")
    assert raw.version == (new_v if accepted else cur_v)   # stored as sent, no bump


def test_markermodel_upsert_keeps_the_local_only_fields(qapp):
    """run_dir (where THIS machine keeps a recording's bundle) and immutable never
    travel (convert.tag_to_proto). A peer's rename of a recording arrives without
    them, and used to cut the recording off its bundle on the author's machine."""
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from ferrodac.core.tag import RECORDING
    from ferrodac.net import convert
    m = MarkerModel()
    rid = m.add(1.0, label="REC run 7", kind=RECORDING, run_dir="/data/run7",
                immutable=False)
    mine = m.raw(rid)
    assert mine.run_dir == "/data/run7" and mine.immutable is False
    peer = convert.tag_from_proto(convert.tag_to_proto(mine))   # through the wire
    peer.label, peer.version = "REC run 7 (renamed)", mine.version + 1
    assert peer.run_dir is None and peer.immutable is None      # nothing travels
    assert m.upsert(peer)
    got = m.raw(rid)
    assert got.label == "REC run 7 (renamed)"
    assert got.run_dir == "/data/run7" and got.immutable is False
    # …and a peer's delete keeps them too (the bundle on disk is still this one)
    tomb = convert.tag_from_proto(convert.tag_to_proto(got))
    tomb.version, tomb.deleted = got.version + 1, True
    assert m.upsert(tomb)
    assert m.raw(rid).run_dir == "/data/run7" and m.raw(rid).immutable is False
    # a field the incoming record DOES carry wins; a new id has nothing to keep
    other = _m("b", version=1)
    other.run_dir, other.immutable = "/peer/path", True
    assert m.upsert(other) and m.raw("b").run_dir == "/peer/path"
    assert m.raw("b").immutable is True


@pytest.mark.parametrize("cur_v,cur_d,new_v,new_d,accepted", UPSERT_TABLE)
def test_markermodel_upsert_local_table(qapp, cur_v, cur_d, new_v, new_d, accepted):
    """upsert_local: the same acceptance rule, then +1 version and tag_changed."""
    m = MarkerModel()
    if cur_v is not None:
        assert m.upsert(_m(version=cur_v, deleted=cur_d, label="cur"))
    qapp.processEvents()
    local = []
    m.tag_changed.connect(local.append)
    assert m.upsert_local(_m(version=new_v, deleted=new_d, label="new")) is accepted
    raw = m.raw("a")
    assert raw is not None
    if accepted:
        assert local == ["a"] and raw.label == "new" and raw.version == new_v + 1
    else:
        assert local == [] and raw.label == "cur" and raw.version == cur_v


def test_remove_bumps_version_and_announces_removal(qapp):
    m = MarkerModel()
    mid = m.add(1.0, "x")
    v = m.raw(mid).version
    removed, changed_ids = [], []
    m.tag_removed.connect(removed.append)
    m.tag_changed.connect(changed_ids.append)
    m.remove(mid)
    assert removed == [mid] and changed_ids == []
    assert m.raw(mid).deleted and m.raw(mid).version == v + 1
    assert m.get(mid) is None and m.all() == []
    m.remove(mid)                                 # a second remove is a no-op
    assert removed == [mid] and m.raw(mid).version == v + 1
    m.remove("unknown")                           # unknown id: nothing happens
    assert removed == [mid]


def test_add_and_update_bump_and_announce(qapp):
    m = MarkerModel()
    local = []
    m.tag_changed.connect(local.append)
    mid = m.add(1.0, "x")
    assert m.raw(mid).version == 2                # created at 1, the local bump makes 2
    m.update(mid, label="y")
    assert m.raw(mid).version == 3 and local == [mid, mid]


def test_changed_is_coalesced_per_event_loop_turn(qapp):
    m = MarkerModel()
    qapp.processEvents()
    fired = []
    m.changed.connect(lambda: fired.append(1))
    for i in range(20):
        m.upsert(_m(mid=f"t{i}"))
    m.add(5.0, "local")
    assert fired == []                            # nothing synchronous
    qapp.processEvents()
    assert fired == [1]                           # one emission for the whole burst


def test_from_list_rules(qapp):
    m = MarkerModel()
    m.add(1.0)
    m.add(2.0)                                    # label counter is now 2
    data = [
        {"id": "a", "t": 1.0, "label": "low", "version": 2},
        {"id": "a", "t": 1.0, "label": "high", "version": 5},
        {"id": "a", "t": 1.0, "label": "older", "version": 4},
        {"id": "b", "t": 2.0, "label": "first", "version": 3},
        {"id": "b", "t": 2.0, "label": "later", "version": 3},   # tie: later wins
        {"id": "c", "t": None},                                  # unreadable
        "junk",
    ]
    n, bad = m.from_list(data)
    assert n == 2 and bad == [{"id": "c", "t": None}, "junk"]
    assert m.get("a").label == "high" and m.get("b").label == "later"
    assert m.to_list()[-2:] == bad                # _unparsed kept for the next save
    assert m.get(m.add(3.0)).label == "T1"        # the label counter was reset


# -- ProjectManager.apply_hub_record: any tombstone drops ------------------------
@pytest.mark.parametrize("tomb_version", [1, 2, 3])
def test_apply_hub_record_drops_on_any_tombstone(tmp_path, tomb_version):
    from ferrodac.core.projects import ProjectManager
    mgr = ProjectManager(str(tmp_path / "projects.json"),
                         hub_cache_dir=str(tmp_path / "hub_cache"))
    rec = {"id": "h1", "name": "n", "version": 2, "deleted": False,
           "sources": [], "windows": [], "layouts": {}}
    assert mgr.apply_hub_record(rec) is not None
    # a tombstone drops the project whatever its version, even an older one
    assert mgr.apply_hub_record(dict(rec, version=tomb_version, deleted=True)) is None
    assert mgr.get("h1") is None


# -- Hub.publish_tag / delete_tag ------------------------------------------------
pb = pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")


def _hub(path=None):
    from hub.core import Hub
    return Hub(tags_path=path)


def _watch(h):
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    h.add_tag_watcher(q)
    return q


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


HUB_TABLE = [
    # (current version, current deleted, incoming version, incoming deleted) ->
    #   expected event type name or None (rejected)
    (None, False, 1, False, "ADDED"),
    (None, False, 1, True, "REMOVED"),
    (2, False, 1, False, None),
    (2, False, 2, False, None),
    (2, False, 2, True, "REMOVED"),
    (2, True, 2, False, "UPDATED"),
    (2, True, 2, True, "REMOVED"),
    (2, False, 3, False, "UPDATED"),
    (2, True, 3, False, "UPDATED"),
    (2, False, 3, True, "REMOVED"),
]


@pytest.mark.parametrize("cur_v,cur_d,new_v,new_d,etype", HUB_TABLE)
def test_hub_publish_tag_table(cur_v, cur_d, new_v, new_d, etype):
    h = _hub()
    if cur_v is not None:
        assert h.publish_tag(pb.Tag(id="a", t=1.0, label="cur", version=cur_v,
                                    deleted=cur_d))
    q = _watch(h)
    got = h.publish_tag(pb.Tag(id="a", t=1.0, label="new", version=new_v,
                               deleted=new_d))
    events = _drain(q)
    assert got is (etype is not None)
    if etype is None:
        assert events == []
        assert h.tag_snapshot()[0].label == "cur"
    else:
        assert [pb.TagEvent.Type.Name(e.type) for e in events] == [etype]
        assert events[0].tag.label == "new"


def test_hub_delete_tag_bumps_and_carries_context():
    h = _hub()
    h.publish_tag(pb.Tag(id="a", t=7.0, kind="alarm", label="trip", scope="device:d",
                         severity=pb.TAG_ERROR, version=5, comment="gone"))
    q = _watch(h)
    assert h.delete_tag("a", version=3, origin_id="me")   # too low → cur + 1
    (ev,) = _drain(q)
    assert pb.TagEvent.Type.Name(ev.type) == "REMOVED"
    t = ev.tag
    assert t.deleted and t.version == 6 and t.origin_id == "me"
    assert (t.t, t.kind, t.label, t.scope, t.severity) == (7.0, "alarm", "trip",
                                                           "device:d", pb.TAG_ERROR)
    assert t.comment == ""                        # only the audit context is carried
    # a high enough version is kept as given
    h.publish_tag(pb.Tag(id="b", t=1.0, version=1))
    assert h.delete_tag("b", version=9)
    assert {x.id: x.version for x in h.tag_snapshot()}["b"] == 9
    # deleting an unknown id stores a bare tombstone at the given version
    assert h.delete_tag("zz", version=4)
    zz = [x for x in h.tag_snapshot() if x.id == "zz"][0]
    assert zz.deleted and zz.version == 4 and zz.label == ""
    # a same-version delete of a tombstone bumps again (cur + 1) and is accepted
    assert h.delete_tag("zz", version=4)
    assert [x for x in h.tag_snapshot() if x.id == "zz"][0].version == 5


def test_hub_persists_tombstones(tmp_path):
    path = str(tmp_path / "tags.json")
    h = _hub(path)
    h.publish_tag(pb.Tag(id="a", t=1.0, label="live", version=1))
    h.delete_tag("a", version=1)
    h.publish_tag(pb.Tag(id="b", t=2.0, label="kept", version=3))
    with open(path, encoding="utf-8") as fh:
        on_disk = {d["id"]: d for d in json.load(fh)}
    assert on_disk["a"]["deleted"] is True and on_disk["a"]["version"] == 2
    again = {t.id: t for t in _hub(path).tag_snapshot()}
    assert again["a"].deleted and again["a"].label == "live"
    assert again["b"].label == "kept" and again["b"].version == 3


# -- HubTagSync against a fake stub ------------------------------------------------
class _FakeTagsStub:
    def __init__(self, fail=()):
        self.calls: list = []
        self.fail = set(fail)
        self.events: list = []

    async def PublishTag(self, req):  # noqa: N802
        self.calls.append(("publish", req.tag.id, req.tag.version, req.tag.deleted))
        if "publish" in self.fail:
            raise RuntimeError("hub down")
        return pb.TagAck(ok=True)

    async def DeleteTag(self, req):  # noqa: N802
        self.calls.append(("delete", req.id, req.version, req.origin_id))
        if "delete" in self.fail:
            raise RuntimeError("hub down")
        return pb.TagAck(ok=True)

    def WatchTags(self, req):  # noqa: N802
        events = self.events

        async def gen():
            for e in events:
                yield e
        return gen()


def _tagsync(**kw):
    pytest.importorskip("grpc")
    from ferrodac.net.tags import HubTagSync
    return HubTagSync("127.0.0.1:1", agent_id="A", **kw)


def test_hubtagsync_replay_resends_tombstones_via_publish():
    s = _tagsync()
    s.publish(_m("live", version=2))              # not running → held for replay
    s.publish(_m("gone", version=4, deleted=True))
    s.publish(_m("live", version=3))              # the newest per id wins the slot
    stub = _FakeTagsStub()
    s._stub = stub
    asyncio.run(s._replay())
    assert sorted(stub.calls) == [("publish", "gone", 4, True),
                                  ("publish", "live", 3, False)]


def test_hubtagsync_live_delete_uses_deletetag():
    s = _tagsync()
    stub = _FakeTagsStub()
    s._stub = stub
    tomb = _m("gone", version=4, deleted=True)
    tomb.origin_id = "A"
    from ferrodac.net import convert
    asyncio.run(s._send_one(convert.tag_to_proto(tomb)))
    asyncio.run(s._send_one(convert.tag_to_proto(_m("live", version=2))))
    assert stub.calls == [("delete", "gone", 4, "A"), ("publish", "live", 2, False)]


def test_hubtagsync_send_offline_is_a_noop():
    s = _tagsync()
    from ferrodac.net import convert
    asyncio.run(s._send_one(convert.tag_to_proto(_m())))   # no stub: nothing raises


def test_hubtagsync_reports_errors(caplog):
    from ferrodac.core import errors
    from ferrodac.net import convert
    errors._reset_counts()
    s = _tagsync()
    s._stub = _FakeTagsStub(fail=("publish", "delete"))
    with caplog.at_level(logging.WARNING, logger="hub.tags"):
        asyncio.run(s._send_one(convert.tag_to_proto(_m("p1"))))
        asyncio.run(s._send_one(convert.tag_to_proto(_m("d1", deleted=True))))
    msgs = [r.getMessage() for r in caplog.records if r.name == "hub.tags"]
    assert any("tag publish failed [p1]" in x for x in msgs), msgs
    assert any("tag publish failed [d1]" in x for x in msgs), msgs


def test_hubtagsync_replay_goes_on_past_a_failing_record(caplog):
    """A record whose RPC fails is reported and stays pending for the next
    reconnect; the records after it are still sent now (they used to wait for the
    next reconnect: the replay stopped at the first error)."""
    from ferrodac.core import errors
    errors._reset_counts()
    s = _tagsync()
    for i in range(3):
        s.publish(_m(f"t{i}"))
    stub = _FakeTagsStub(fail=("publish",))
    s._stub = stub
    with caplog.at_level(logging.WARNING, logger="hub.tags"):
        asyncio.run(s._replay())
    assert len(stub.calls) == 3                   # every record was tried
    assert sorted(s._pending) == ["t0", "t1", "t2"]   # …and all stay for the next one
    assert any("tag replay failed" in r.getMessage() for r in caplog.records)


def test_hubtagsync_watch_delivers_markers():
    got = []
    s = _tagsync(on_tag=got.append)
    stub = _FakeTagsStub()
    stub.events = [pb.TagEvent(type=pb.TagEvent.ADDED,
                               tag=pb.Tag(id="w1", t=3.0, label="hi", version=2)),
                   pb.TagEvent(type=pb.TagEvent.REMOVED,
                               tag=pb.Tag(id="w2", t=4.0, version=5, deleted=True))]
    s._stub = stub
    asyncio.run(s._watch())
    assert [(g.id, g.label, g.version, g.deleted) for g in got] == [
        ("w1", "hi", 2, False), ("w2", "", 5, True)]
    assert all(isinstance(g, Marker) for g in got)


def test_hub_tags_file_written_atomically(tmp_path):
    path = str(tmp_path / "sub" / "tags.json")
    h = _hub(path)
    h.publish_tag(pb.Tag(id="a", t=1.0, version=1))
    assert os.path.exists(path) and not os.path.exists(path + ".tmp")
