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
