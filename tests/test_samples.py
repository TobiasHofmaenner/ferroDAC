"""core.samples: the sample catalog and the current-sample spans (DESIGN §18.2)."""

from __future__ import annotations

import glob
import json
import os

import pytest

from ferrodac.core.samples import (DELETED_NAME, UNKNOWN_NAME, Sample, SampleStore,
                                   close_current, current_sample_at, open_current,
                                   sample_from_dict, sample_spans, sample_to_dict,
                                   samples_path)
from ferrodac.core.tag import Marker


def _store(**kw):
    events = []
    st = SampleStore(**kw)
    st.add_listener(lambda s, local: events.append((s.id, s.version, s.deleted, local)))
    return st, events


# -- records -------------------------------------------------------------------------
def test_dict_round_trip_and_bad_shapes():
    s = Sample("a", "wafer", "d", ["p"], {"k": "v"}, "c", "m", "me", 3, True)
    assert sample_from_dict(sample_to_dict(s)) == s
    assert sample_from_dict({"name": "no id"}) is None
    legacy = sample_from_dict({"id": "x"})
    assert legacy == Sample("x")
    with pytest.raises(ValueError):
        sample_from_dict({"id": "x", "parents": "p"})
    with pytest.raises(ValueError):
        sample_from_dict({"id": 5})


# (cur version, cur deleted, new version, new deleted) -> accepted, like tags
TABLE = [
    (None, False, 1, False, True), (2, False, 1, False, False),
    (2, False, 2, False, False), (2, False, 2, True, True),
    (2, True, 2, False, True), (2, False, 3, False, True), (2, True, 1, False, False),
]


@pytest.mark.parametrize("cv,cd,nv,nd,ok", TABLE)
def test_upsert_follows_the_record_rule(cv, cd, nv, nd, ok):
    st, events = _store()
    if cv is not None:
        assert st.upsert(Sample("a", "cur", version=cv, deleted=cd))
    events.clear()
    assert st.upsert(Sample("a", "new", version=nv, deleted=nd)) is ok
    raw = st.raw("a")
    assert raw is not None and raw.name == ("new" if ok else "cur")
    assert raw.version == (nv if ok else cv)          # a peer's version is kept
    assert events == ([("a", nv, nd, False)] if ok else [])


def test_local_writes_bump_and_notify_locally():
    st, events = _store(origin_id="me@host")
    s = st.create("wafer 7", "sapphire", fields={"batch": "B1"})
    assert s.version == 1 and s.created and s.modified and s.origin_id == "me@host"
    assert events == [(s.id, 1, False, True)]
    st.update(s.id, name="wafer 7b", fields={"batch": 2})
    cur = st.get(s.id)
    assert cur.name == "wafer 7b" and cur.fields == {"batch": "2"} and cur.version == 2
    with pytest.raises(ValueError):
        st.update(s.id, version=9)
    assert st.update("nope", name="x") is None
    # upsert_local: the same acceptance rule, then +1
    assert not st.upsert_local(Sample(s.id, "stale", version=1))
    assert st.upsert_local(Sample(s.id, "pushed", version=5))
    assert st.get(s.id).version == 6
    with pytest.raises(ValueError):
        st.create("dup", sid=s.id)


def test_remove_tombstones_and_name_of():
    st, events = _store()
    s = st.create("die 3")
    assert st.name_of(s.id) == "die 3"
    events.clear()
    assert st.remove(s.id)
    assert events == [(s.id, 2, True, True)]
    assert st.get(s.id) is None and st.raw(s.id).deleted
    assert st.name_of(s.id) == DELETED_NAME
    assert st.name_of("never-seen") == UNKNOWN_NAME
    assert not st.remove(s.id)                         # already gone
    assert st.all() == [] and st.visible() == []
    assert [x.id for x in st.snapshot()] == [s.id]     # the tombstone is published


def test_all_and_visible_order():
    st, _ = _store()
    b = st.create("beta")
    a = st.create("Alpha")
    assert [x.id for x in st.visible()] == [a.id, b.id]
    assert {x.id for x in st.all()} == {a.id, b.id}


def test_a_bad_listener_never_breaks_the_store():
    st = SampleStore()
    st.add_listener(lambda s, local: 1 / 0)
    s = st.create("x")
    assert st.get(s.id) is not None


# -- lineage ---------------------------------------------------------------------
def test_parents_cycle_check_and_traversal():
    st, _ = _store()
    wafer = st.create("wafer")
    die = st.create("die", parents=[wafer.id])
    chip = st.create("chip", parents=[die.id])
    other = st.create("other")
    assert st.ancestors(chip.id) == [die.id, wafer.id]
    assert st.descendants(wafer.id) == [die.id, chip.id]
    assert st.would_cycle(wafer.id, [chip.id])
    assert st.would_cycle(wafer.id, [wafer.id])
    assert not st.would_cycle(chip.id, [other.id])
    with pytest.raises(ValueError):
        st.set_parents(wafer.id, [chip.id])            # circular
    with pytest.raises(ValueError):
        st.set_parents(wafer.id, ["missing"])
    with pytest.raises(ValueError):
        st.set_parents("missing", [])
    st.update(chip.id, parents=[die.id, other.id, die.id])
    assert st.get(chip.id).parents == [die.id, other.id]   # deduplicated


def test_traversal_survives_a_cycle_made_by_peers():
    st, _ = _store()
    st.upsert(Sample("a", "a", parents=["b"], version=1))
    st.upsert(Sample("b", "b", parents=["a"], version=1))
    assert st.ancestors("a") == ["b"]
    assert st.descendants("a") == ["b"]


# -- persistence -------------------------------------------------------------------
def test_save_and_load_keep_tombstones_and_unreadable_entries(tmp_path):
    path = samples_path(str(tmp_path))
    assert path == os.path.join(str(tmp_path), "samples.json")
    st = SampleStore(path)
    assert st.load().state == "missing"
    a = st.create("a")
    b = st.create("b", parents=[a.id])
    st.remove(a.id)
    assert st.save()
    st2 = SampleStore(path)
    status = st2.load()
    assert status.state == "clean"
    assert st2.raw(a.id).deleted and st2.get(b.id).parents == [a.id]
    # an entry this version cannot read is kept verbatim for the next save
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data.append({"id": "x", "parents": "not a list"})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    st3 = SampleStore(path)
    st3_status = st3.load()
    assert st3_status.state == "partial" and glob.glob(path + ".partial-*")
    st3.save()
    with open(path, encoding="utf-8") as fh:
        assert {"id": "x", "parents": "not a list"} in json.load(fh)


def test_corrupt_catalog_restores_from_bak(tmp_path):
    path = str(tmp_path / "samples.json")
    st = SampleStore(path)
    s = st.create("kept")
    st.save()
    st_b = SampleStore(path)
    st_b.load()
    st_b.save()                                        # first save after a clean load → .bak
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{broken")
    st2 = SampleStore(path)
    status = st2.load()
    assert status.state == "corrupt" and status.restored
    assert "Sample catalog" in status.message and st2.get(s.id).name == "kept"


# -- the current sample (region tags of kind "sample") ------------------------------
class _Tags:
    """A minimal MarkerModel stand-in: add / update / all."""

    def __init__(self):
        self.tags: dict = {}
        self.n = 0

    def add(self, t, label="", kind="tag", refs=None, **_kw):
        self.n += 1
        mid = f"m{self.n}"
        self.tags[mid] = Marker(mid, t, kind=kind, label=label, refs=list(refs or []))
        return mid

    def update(self, mid, **fields):
        for k, v in fields.items():
            setattr(self.tags[mid], k, v)

    def all(self):
        return sorted((m for m in self.tags.values() if not m.deleted), key=lambda m: m.t)


def test_current_sample_spans():
    tags = _Tags()
    assert current_sample_at(tags, 5.0) is None
    first = open_current(tags, "s1", 10.0, name="wafer")
    assert tags.tags[first].label == "wafer" and tags.tags[first].kind == "sample"
    assert tags.tags[first].refs == ["sample:s1"] and tags.tags[first].t_end is None
    assert current_sample_at(tags, 9.0) is None
    assert current_sample_at(tags, 10.0) == "s1"
    assert current_sample_at(tags, 1e12) == "s1"          # open end = still current
    second = open_current(tags, "s2", 20.0)
    assert tags.tags[first].t_end == 20.0                  # the previous one closed
    assert tags.tags[second].label.startswith("sample ")
    assert current_sample_at(tags, 15.0) == "s1"
    assert current_sample_at(tags, 20.0) == "s2"           # the switch instant: newest
    assert current_sample_at(tags, 25.0) == "s2"
    assert close_current(tags, 30.0) == [second]
    assert current_sample_at(tags, 31.0) is None
    assert current_sample_at(tags, 30.0) == "s2"           # closed interval
    assert close_current(tags, 40.0) == []
    # other tags of kind sample without a ref, and plain tags, are not spans
    tags.add(50.0, "note", kind="sample")
    tags.add(50.0, "x")
    assert [m.id for m in sample_spans(tags)] == [first, second]
    assert current_sample_at(list(tags.all()), 15.0) == "s1"   # any iterable works


def test_open_current_on_the_real_model_and_stamping(qapp):
    from ferrodac.core.markers import MarkerModel
    m = MarkerModel()
    m.default_projects = ["p"]
    m.set_sample_resolver(lambda t: current_sample_at(m, t))
    span = open_current(m, "s1", 100.0, name="wafer")
    assert m.get(span).refs == ["sample:s1"] and m.get(span).projects == ["p"]
    tag = m.get(m.add(150.0, "measurement"))
    assert tag.refs == ["sample:s1"]
    open_current(m, "s2", 200.0, name="die")
    assert m.get(span).t_end == 200.0
    assert m.get(m.add(150.0, "placed in the past")).refs == ["sample:s1"]
    assert m.get(m.add(250.0, "now")).refs == ["sample:s2"]
    assert m.get(m.add(50.0, "before any")).refs == []


def test_store_reports_a_failed_save(tmp_path):
    """A save that cannot write (the directory became a file) reaches
    on_save_error with the path, so the app can show it; save() returns False."""
    from ferrodac.core.samples import SampleStore
    calls = []
    path = tmp_path / "blocked" / "samples.json"
    store = SampleStore(str(path), on_save_error=calls.append)
    store.create("wafer A")
    (tmp_path / "blocked").write_text("not a directory")
    assert store.save() is False
    assert calls == [str(path)]


# -- the current sample is PER MACHINE (spans carry their machine's origin_id) --------
def _sync(*models):
    """Exchange every tag between MarkerModels the way the hub does: each record is
    copied (dict round trip) and merged LWW with ``upsert``."""
    from ferrodac.core.tag import marker_from_dict, marker_to_dict
    for src in models:
        for dst in models:
            if dst is not src:
                for m in list(src._markers.values()):
                    dst.upsert(marker_from_dict(marker_to_dict(m)))


def test_a_peers_chooser_never_unmounts_this_machines_sample(qapp):
    from ferrodac.core.markers import MarkerModel
    oa, ob = "ferrodac@a", "ferrodac@b"
    a, b = MarkerModel(), MarkerModel()
    a.set_sample_resolver(lambda t: current_sample_at(a, t, oa))
    b.set_sample_resolver(lambda t: current_sample_at(b, t, ob))
    span_x = open_current(a, "X", 100.0, name="x", origin=oa)
    assert a.get(span_x).origin_id == oa
    _sync(a, b)
    assert current_sample_at(b, 150.0, ob) is None          # A's mount is not B's
    assert current_sample_at(b, 150.0) == "X"                # …but it is lab data
    span_y = open_current(b, "Y", 200.0, name="y", origin=ob)
    _sync(a, b)
    assert a.get(span_x).t_end is None and b.get(span_x).t_end is None
    assert b.get(span_y).origin_id == ob
    assert current_sample_at(a, 300.0, oa) == "X"
    assert current_sample_at(b, 300.0, ob) == "Y"
    assert a.get(a.add(300.0, "note on A")).refs == ["sample:X"]
    assert b.get(b.add(300.0, "note on B")).refs == ["sample:Y"]
    assert close_current(b, 400.0, ob) == [span_y]            # B chooses "none"
    _sync(a, b)
    assert a.get(span_x).t_end is None and current_sample_at(a, 500.0, oa) == "X"
    assert [m.id for m in sample_spans(a, oa)] == [span_x]
    assert {m.id for m in sample_spans(a)} == {span_x, span_y}


def test_a_span_without_an_origin_counts_as_this_machines(qapp):
    """Spans made before spans carried an origin keep working: they are read,
    closed and stamped as this machine's."""
    from ferrodac.core.markers import MarkerModel
    m = MarkerModel()
    legacy = open_current(m, "old", 10.0)                    # origin_id ""
    assert m.get(legacy).origin_id == ""
    assert current_sample_at(m, 20.0, "ferrodac@here") == "old"
    assert close_current(m, 30.0, "ferrodac@here") == [legacy]
    peer = m.add(40.0, "peer span", kind="sample", refs=["sample:p"],
                 origin_id="ferrodac@peer")
    assert close_current(m, 50.0, "ferrodac@here") == []      # never a peer's span
    assert m.get(peer).t_end is None
