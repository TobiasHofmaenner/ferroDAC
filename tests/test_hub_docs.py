"""Hub doc rooms: compaction is a real checkpoint (HY-10).

The hub keeps a room's state as a compacted `baseline` plus a `log` of incrementals.
A leader's compaction (a full Yjs state, sent periodically by the client) replaces the
baseline, is persisted to the .ycrdt blob, and trims the log — keeping only peers'
updates recent enough that the leader may not have folded them in yet. A non-leader's
compaction is dropped, and an idle room whose state is all in the baseline is evicted.

Drives the Hub core directly with DocMember(asyncio.Queue) — no gRPC, no event loop.
The hub never parses Yjs, so the payloads are opaque synthetic bytes.
"""

import asyncio
import os

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
import hub.core as hub_core                                  # noqa: E402
from hub.core import DocMember, Hub                          # noqa: E402

DOC = "proj1::README.md"


def _projects(tmp_path) -> str:
    docs = tmp_path / "proj1" / "docs"
    docs.mkdir(parents=True)
    (docs / "README.md").write_text("# seed\n", encoding="utf-8")
    return str(tmp_path)


def _member(actor: str) -> DocMember:
    return DocMember(asyncio.Queue(), actor)


def _drain(m: DocMember) -> list:
    out = []
    while not m.queue.empty():
        out.append(m.queue.get_nowait())
    return out


def _updates(m: DocMember) -> list:
    """The update payloads queued for `m` (seed/presence messages skipped)."""
    return [msg.update.update for msg in _drain(m) if msg.WhichOneof("msg") == "update"]


def _seeded_room(h: Hub):
    """alice joins the cold room (seeder + leader) and seeds it; bob joins warm."""
    a, b = _member("alice"), _member("bob")
    assert h.doc_join(DOC, a)
    h.doc_update(DOC, a, b"SEED")                # the seeder's first update = baseline
    assert h.doc_join(DOC, b)
    _drain(a)
    _drain(b)
    return a, b


def test_leader_compaction_trims_log_and_persists(tmp_path):
    root = _projects(tmp_path)
    h = Hub(projects_dir=root, doc_log_grace_s=0.0)
    a, b = _seeded_room(h)
    h.doc_update(DOC, b, b"U1")
    h.doc_update(DOC, a, b"U2")
    assert h._rooms[DOC].log == [b"U1", b"U2"]

    h.doc_update(DOC, a, b"C", compaction=True)  # the leader's checkpoint
    room = h._rooms[DOC]
    assert room.log == [] and room.log_meta == []
    assert room.baseline == b"C"
    with open(os.path.join(root, "proj1", "docs", "README.md.ycrdt"), "rb") as fh:
        assert fh.read() == b"C"
    assert _updates(b) == [b"U2", b"C"]          # the checkpoint still fans out

    h2 = Hub(projects_dir=root)                  # a restart over the same folder
    d = _member("dave")
    assert h2.doc_join(DOC, d)
    msgs = _drain(d)
    assert not msgs[0].seed.should_seed
    assert [m.update.update for m in msgs if m.WhichOneof("msg") == "update"] == [b"C"]


def test_compaction_keeps_recent_peer_updates_within_grace(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(hub_core.time, "monotonic", lambda: clock[0])
    h = Hub(projects_dir=_projects(tmp_path), doc_log_grace_s=10.0)
    a, b = _seeded_room(h)
    h.doc_update(DOC, b, b"OLD")                 # t=100: 20 s old at the checkpoint
    clock[0] = 119.0
    h.doc_update(DOC, a, b"MINE")                # the leader's own: in its full state
    h.doc_update(DOC, b, b"RECENT")              # 1 s old: maybe not folded in yet
    clock[0] = 120.0

    h.doc_update(DOC, a, b"C", compaction=True)
    room = h._rooms[DOC]
    assert room.log == [b"RECENT"]
    assert [(t, m.actor) for t, m in room.log_meta] == [(119.0, "bob")]

    c = _member("carol")
    assert h.doc_join(DOC, c)
    assert _updates(c) == [b"C", b"RECENT"]


def test_non_leader_compaction_is_ignored(tmp_path):
    h = Hub(projects_dir=_projects(tmp_path))
    a, b = _seeded_room(h)
    c = _member("carol")
    assert h.doc_join(DOC, c)
    _drain(c)
    h.doc_update(DOC, b, b"U1")
    _drain(a)
    _drain(c)

    h.doc_update(DOC, b, b"BOB-FULL", compaction=True)   # bob is neither leader nor seeder
    assert _updates(a) == [] and _updates(c) == [], "a non-leader compaction fanned out"
    room = h._rooms[DOC]
    assert room.baseline == b"SEED"
    assert room.log == [b"U1"] and len(room.log_meta) == 1


def test_empty_compacted_room_is_evicted(tmp_path):
    h = Hub(projects_dir=_projects(tmp_path))
    a, _b = _seeded_room(h)
    h.doc_leave(DOC, _b)
    h.doc_update(DOC, a, b"U1")
    h.doc_update(DOC, a, b"C", compaction=True)  # own update → the log empties
    assert h._rooms[DOC].log == []
    h.doc_leave(DOC, a)
    assert DOC not in h._rooms, "an idle room with nothing outside its baseline stayed"

    d = _member("dave")
    assert h.doc_join(DOC, d)                    # rebuilt from the persisted .ycrdt
    msgs = _drain(d)
    assert not msgs[0].seed.should_seed
    assert [m.update.update for m in msgs if m.WhichOneof("msg") == "update"] == [b"C"]
    h.doc_update(DOC, d, b"U2")                  # an unpersisted incremental ...
    h.doc_leave(DOC, d)
    assert DOC in h._rooms, "a room holding unpersisted updates was evicted"
