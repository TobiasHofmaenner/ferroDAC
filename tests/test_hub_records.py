"""server/hub/records.py: the hub's JSON record table (DESIGN §18.2).

The loader is rollback-safe: entries parse one by one with unknown fields ignored,
untouched records are written back exactly as read (so fields a newer hub wrote
survive), unreadable entries are kept verbatim, and a document that cannot be read
at all is set aside (never overwritten). Flushes are fsynced. The tags table keeps a one-time tags.json.pre-refs.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402
from hub.records import JsonRecordTable                      # noqa: E402


def _write(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data))


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_unknown_fields_and_unreadable_entries_survive_a_flush(tmp_path):
    path = str(tmp_path / "tags.json")
    future = {"id": "f", "t": 1.0, "version": 3, "label": "from a newer hub",
              "brand_new_field": ["x", "y"]}
    broken = {"id": "b", "t": "not a number", "version": 1}
    _write(path, [future, broken, "junk",
                  {"id": "ok", "t": 2.0, "version": 1, "label": "plain"}])
    t = JsonRecordTable("tags", pb.Tag, path)
    assert not t.partial
    assert set(t.records) == {"f", "ok"}
    assert t.records["f"].label == "from a newer hub"
    t.publish(pb.Tag(id="ok", t=2.0, version=2, label="edited"))   # flushes (no loop)
    saved = _read(path)
    assert future in saved                        # untouched: written back as read
    assert broken in saved and "junk" in saved    # unreadable: kept verbatim
    edited = [d for d in saved if isinstance(d, dict) and d.get("id") == "ok"]
    assert len(edited) == 1 and edited[0]["label"] == "edited"
    # a reload sees the same table
    again = JsonRecordTable("tags", pb.Tag, path)
    assert set(again.records) == {"f", "ok"} and again.records["ok"].version == 2


def test_a_touched_record_is_rewritten_from_the_message(tmp_path):
    path = str(tmp_path / "tags.json")
    _write(path, [{"id": "f", "t": 1.0, "version": 1, "unknown": 1}])
    t = JsonRecordTable("tags", pb.Tag, path)
    t.publish(pb.Tag(id="f", t=1.0, version=2, label="new"))
    (d,) = _read(path)
    assert "unknown" not in d and d["label"] == "new"


@pytest.mark.parametrize("content", ["{not json", '{"a": 1}', "[1, ", ""])
def test_unreadable_document_is_set_aside_and_persistence_stays_on(tmp_path, content,
                                                                   caplog):
    """A torn / empty / wrong-shape file (e.g. after a power loss) is moved to
    <path>.corrupt-<stamp>, kept byte for byte, and the table starts empty and is
    written again — the hub recovers by itself instead of running RAM-only."""
    path = str(tmp_path / "tags.json")
    _write(path, content)
    t = JsonRecordTable("tags", pb.Tag, path)
    assert not t.partial and t.records == {}
    (aside,) = glob.glob(path + ".corrupt-*")
    with open(aside, encoding="utf-8") as fh:
        assert fh.read() == content               # the unreadable bytes are kept
    assert t.publish(pb.Tag(id="x", t=1.0, version=1)) == "ADDED"   # flushes (no loop)
    assert [d["id"] for d in _read(path)] == ["x"]
    assert any("moved it aside" in r.getMessage() for r in caplog.records)
    again = JsonRecordTable("tags", pb.Tag, path)                    # a clean restart
    assert set(again.records) == {"x"} and not again.partial


def test_an_unreadable_document_that_cannot_be_moved_is_never_overwritten(
        tmp_path, monkeypatch, caplog):
    path = str(tmp_path / "tags.json")
    _write(path, "{not json")
    real_replace = os.replace

    def refuse_aside(src, dst):
        if ".corrupt-" in str(dst):
            raise PermissionError("read-only volume")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", refuse_aside)
    t = JsonRecordTable("tags", pb.Tag, path)
    assert t.partial and t.records == {}
    assert t.publish(pb.Tag(id="x", t=1.0, version=1)) == "ADDED"   # works in RAM
    assert t.flush() is False
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "{not json"           # the file is kept as it was
    assert any("NOT" in r.getMessage() for r in caplog.records)


def test_flush_fsyncs_the_file_and_the_directory(tmp_path, monkeypatch):
    path = str(tmp_path / "tags.json")
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd)))
    t = JsonRecordTable("tags", pb.Tag, path)
    t.publish(pb.Tag(id="a", t=1.0, version=1))
    assert len(synced) >= (2 if os.name == "posix" else 1)
    assert [d["id"] for d in _read(path)] == ["a"] and not os.path.exists(path + ".tmp")


def test_duplicate_ids_keep_the_newest(tmp_path):
    path = str(tmp_path / "tags.json")
    _write(path, [{"id": "a", "t": 1.0, "version": 3, "label": "new"},
                  {"id": "a", "t": 1.0, "version": 2, "label": "old"}])
    assert JsonRecordTable("tags", pb.Tag, path).records["a"].label == "new"


def test_keep_copy_once(tmp_path):
    path = str(tmp_path / "tags.json")
    t0 = JsonRecordTable("tags", pb.Tag, path)
    assert t0.keep_copy_once(".pre-refs") is None          # no file yet: nothing
    _write(path, [{"id": "a", "t": 1.0, "version": 1}])
    t = JsonRecordTable("tags", pb.Tag, path)
    assert t.keep_copy_once(".pre-refs") == path + ".pre-refs"
    t.publish(pb.Tag(id="b", t=2.0, version=1))
    assert t.keep_copy_once(".pre-refs") is None           # once: never refreshed
    assert [d["id"] for d in _read(path + ".pre-refs")] == ["a"]


def test_hub_keeps_tags_pre_refs_at_first_start(tmp_path):
    from hub.core import Hub
    path = str(tmp_path / "tags.json")
    _write(path, [{"id": "a", "t": 1.0, "version": 1, "label": "old"}])
    h = Hub(tags_path=path)
    assert _read(path + ".pre-refs") == [{"id": "a", "t": 1.0, "version": 1,
                                          "label": "old"}]
    h.publish_tag(pb.Tag(id="b", t=2.0, version=1))
    Hub(tags_path=path)                                    # a second start: kept as is
    assert [d["id"] for d in _read(path + ".pre-refs")] == ["a"]


@pytest.mark.parametrize("entry", [
    {"id": "b", "t": 2.0, "version": 1, "refs": ["sample:x"]},
    {"id": "b", "t": 2.0, "version": 1, "origin_kind": "TAG_ORIGIN_PROCEDURE"}])
def test_no_pre_refs_copy_of_a_file_that_already_holds_refs(tmp_path, caplog, entry):
    """First start of the refs-aware hub with NO tags.json (a new volume): no copy.
    It then writes refs; at the next start the file must not become .pre-refs —
    restoring that copy would truncate an older hub just the same."""
    from hub.core import Hub
    path = str(tmp_path / "tags.json")
    Hub(tags_path=path)                                    # first start: no file
    assert not os.path.exists(path + ".pre-refs")
    _write(path, [{"id": "a", "t": 1.0, "version": 1}, entry])
    Hub(tags_path=path)                                    # next start: refs present
    assert not os.path.exists(path + ".pre-refs")
    assert any("no " in r.getMessage() and ".pre-refs" in r.getMessage()
               for r in caplog.records)
    _write(path, [{"id": "a", "t": 1.0, "version": 1, "refs": []}])
    Hub(tags_path=path)                                    # empty refs: still pre-refs
    assert os.path.exists(path + ".pre-refs")


def test_flush_is_coalesced_on_a_running_loop(tmp_path):
    path = str(tmp_path / "tags.json")

    async def run():
        t = JsonRecordTable("tags", pb.Tag, path, flush_delay=0.05)
        for i in range(50):
            t.publish(pb.Tag(id=f"t{i}", t=float(i), version=1))
        assert not os.path.exists(path)           # nothing written synchronously
        await asyncio.sleep(0.15)
        return len(_read(path))

    assert asyncio.run(run()) == 50


def test_delete_carries_named_fields_and_events():
    events = []
    t = JsonRecordTable("tags", pb.Tag, None,
                        make_event=lambda et, r: (et, r.id, r.version))
    q: asyncio.Queue = asyncio.Queue(maxsize=10)
    t.add_watcher(q)
    t.publish(pb.Tag(id="a", t=5.0, label="L", comment="C", version=2))
    assert t.delete("a", 1, "me", carry=("t", "label")) == "REMOVED"
    while not q.empty():
        events.append(q.get_nowait())
    assert events == [("ADDED", "a", 2), ("REMOVED", "a", 3)]
    tomb = t.get("a")
    assert tomb.deleted and tomb.t == 5.0 and tomb.label == "L" and tomb.comment == ""
    t.remove_watcher(q)
    assert not t.watchers
