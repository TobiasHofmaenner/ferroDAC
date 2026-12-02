"""Typed membership refs on tags + the Sample filter axis (DESIGN §18.2)."""

from __future__ import annotations

import pytest

from ferrodac.core.tag import (GROUP_AXES, ORIGIN_PROCEDURE, REF_DIMS, Marker,
                               full_refs, group_keys, is_movable, marker_from_dict,
                               marker_to_dict, parse_ref, ref_ids, split_refs)


def test_parse_ref_splits_at_the_first_colon():
    assert parse_ref("sample:abc") == ("sample", "abc")
    assert parse_ref("procedure:inst:1") == ("procedure", "inst:1")
    assert parse_ref("bare") == ("bare", "")
    assert REF_DIMS == ("project", "sample", "procedure")


def test_split_and_full_refs():
    assert split_refs(["project:p1", "sample:s1", "project:p2", "sample:s1",
                       "procedure:x"]) == (["p1", "p2"], ["sample:s1", "procedure:x"])
    assert split_refs(None) == ([], [])
    m = Marker("a", 1.0, projects=["p1"], refs=["sample:s1", "project:stray"])
    assert full_refs(m) == ["project:p1", "sample:s1"]   # project: only from projects
    assert ref_ids(m, "sample") == ["s1"] and ref_ids(m, "project") == ["p1"]


def test_refs_is_the_last_field_so_positional_construction_holds():
    m = Marker("a", 1.0, "tag", "L", "", "#fff", None, None, "user", "", "global",
               "info", {}, ["p"], 3, False, None)
    assert m.refs == [] and m.version == 3 and m.immutable is None


def test_dict_round_trip_writes_the_full_list_and_splits_it():
    m = Marker("a", 1.0, projects=["p1", "p2"], refs=["sample:s1"])
    d = marker_to_dict(m)
    assert d["refs"] == ["project:p1", "project:p2", "sample:s1"]
    assert d["projects"] == ["p1", "p2"]
    back = marker_from_dict(d)
    assert back.projects == ["p1", "p2"] and back.refs == ["sample:s1"]
    assert back == m


def test_legacy_dict_without_refs():
    back = marker_from_dict({"id": "a", "t": 1.0, "projects": ["p1"]})
    assert back.projects == ["p1"] and back.refs == []


def test_projects_key_is_authoritative_and_refs_only_dict_works():
    # an edit by an old peer: projects changed, the refs list still says p1
    d = {"id": "a", "t": 1.0, "projects": ["p2"], "refs": ["project:p1", "sample:s"]}
    back = marker_from_dict(d)
    assert back.projects == ["p2"] and back.refs == ["sample:s"]
    # a dict with refs only takes the project: subset
    back2 = marker_from_dict({"id": "b", "t": 1.0, "refs": ["project:p9"]})
    assert back2.projects == ["p9"] and back2.refs == []


def test_bad_refs_make_the_entry_unreadable():
    with pytest.raises(ValueError):
        marker_from_dict({"id": "a", "t": 1.0, "refs": "sample:s"})


def test_procedure_origin_is_not_movable():
    assert not is_movable(Marker("a", 1.0, origin_kind=ORIGIN_PROCEDURE))


def test_group_keys_sample_axis():
    assert ("sample", "Sample") in GROUP_AXES
    none = group_keys(Marker("a", 1.0))
    assert "sample:(none)" in none
    two = group_keys(Marker("b", 1.0, refs=["sample:s1", "procedure:x", "sample:s2"]))
    assert "sample:s1" in two and "sample:s2" in two and "sample:(none)" not in two
    assert not any(k.startswith("procedure") for k in two)


# -- the wire (net/convert) ------------------------------------------------------
def _pb():
    return pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")


def test_wire_round_trip_with_refs():
    pb = _pb()
    from ferrodac.net import convert
    m = Marker("a", 1.0, projects=["p1"], refs=["sample:s1", "procedure:i1"],
               origin_kind=ORIGIN_PROCEDURE, origin_id="i1", version=4)
    t = convert.tag_to_proto(m)
    assert list(t.projects) == ["p1"]
    assert list(t.refs) == ["project:p1", "sample:s1", "procedure:i1"]
    assert t.origin_kind == pb.TAG_ORIGIN_PROCEDURE
    back = convert.tag_from_proto(t)
    assert back == m


def test_wire_old_shaped_tag_without_refs():
    pb = _pb()
    from ferrodac.net import convert
    back = convert.tag_from_proto(pb.Tag(id="a", t=1.0, projects=["p1"], version=2))
    assert back.projects == ["p1"] and back.refs == []


def test_wire_projects_field_wins_over_stale_project_refs():
    pb = _pb()
    from ferrodac.net import convert
    # an old peer moved the tag to p2 (it only knows `projects`), refs still say p1
    t = pb.Tag(id="a", t=1.0, projects=["p2"], refs=["project:p1", "sample:s"])
    back = convert.tag_from_proto(t)
    assert back.projects == ["p2"] and back.refs == ["sample:s"]


def test_wire_unknown_origin_falls_back_to_user():
    pb = _pb()
    from ferrodac.net import convert
    assert convert.tag_from_proto(pb.Tag(id="a", t=1.0, origin_kind=99)).origin_kind \
        == "user"
    assert convert.tag_to_proto(Marker("a", 1.0, origin_kind="martian")).origin_kind \
        == pb.TAG_ORIGIN_USER


def test_legacy_dict_through_the_wire():
    from ferrodac.net import convert
    m = marker_from_dict({"id": "a", "t": 1.0, "label": "old", "projects": ["p"]})
    assert convert.tag_from_proto(convert.tag_to_proto(m)) == m


# -- MarkerModel: refs on add, the one stamping rule, the sample axis ----------
def _model():
    pytest.importorskip("qtpy")
    from ferrodac.core.markers import MarkerModel
    return MarkerModel()


def test_add_takes_refs_and_files_project_refs_under_projects(qapp):
    m = _model()
    m.default_projects = ["p0"]
    t = m.get(m.add(1.0, "x", refs=["sample:s1", "project:p1", "procedure:i"]))
    assert t.projects == ["p0", "p1"] and t.refs == ["sample:s1", "procedure:i"]


def test_add_and_device_tags_are_stamped_with_the_covering_sample(qapp):
    m = _model()
    m.default_projects = ["p0"]
    m.set_sample_resolver(lambda t: "s1" if 10 <= t < 20 else None)
    inside = m.get(m.add(15.0, "in"))
    outside = m.get(m.add(25.0, "out"))
    assert inside.refs == ["sample:s1"] and outside.refs == []
    own = m.get(m.add(15.0, "own", refs=["sample:s9"]))
    assert own.refs == ["sample:s9"]                 # an explicit sample ref wins
    dev = Marker("d1", 12.0, origin_kind="device", origin_id="lsc")
    assert m.upsert_local(dev)
    d = m.get("d1")
    assert d.refs == ["sample:s1"] and d.projects == []   # device filing unchanged
    # a peer's tag is never stamped (it is theirs as sent)
    assert m.upsert(Marker("r1", 12.0, version=1))
    assert m.get("r1").refs == []
    m.set_sample_resolver(None)
    assert m.get(m.add(15.0, "off")).refs == []


def test_any_hidden_sample_hides_the_tag(qapp):
    m = _model()
    both = m.add(1.0, "both", refs=["sample:a", "sample:b"])
    only_a = m.add(2.0, "a", refs=["sample:a"])
    none = m.add(3.0, "none")
    assert m.sample_ids() == ["a", "b"]
    m.set_group_hidden("sample:b")
    assert m.hidden_reason(m.get(both)) == "sample:b"
    assert m.hidden_reason(m.get(only_a)) is None
    m.set_group_hidden("sample:(none)")
    assert m.hidden_reason(m.get(none)) == "sample:(none)"
    assert m.group_counts("sample") == {"a": 2, "b": 1, "(none)": 1}


def test_legacy_tags_json_loads_and_saves_with_refs(qapp, tmp_path):
    """A tags.json written before refs (no "refs" keys) loads with refs=[] and the
    next save writes the full list."""
    import json

    from ferrodac.core.recordkind import DurableJson
    path = str(tmp_path / "tags.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump([{"id": "a", "t": 1.0, "label": "old", "projects": ["p1"],
                    "version": 2}], fh)
    m = _model()
    f = DurableJson(path, label="Tag catalog", noun="tag")
    _v, status = f.load(lambda raw: (None, *m.from_list(raw)))
    assert status.state == "clean"
    assert m.get("a").projects == ["p1"] and m.get("a").refs == []
    assert f.save(m.to_list())
    with open(path, encoding="utf-8") as fh:
        (d,) = json.load(fh)
    assert d["refs"] == ["project:p1"] and d["projects"] == ["p1"]
