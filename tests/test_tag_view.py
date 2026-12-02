"""The tag view (user request 2026-12-01, "clutter is a massive issue"): hide one
tag, hide a whole group (label / device / type / severity / origin), the persisted
view state, and the hover-highlight bus. A VIEW preference on top of the catalog:
all()/to_list() never change, the hub never sees it. Qt-free apart from the model."""

from ferrodac.core.markers import MarkerModel
from ferrodac.core.tag import ORIGIN_DEVICE, RECORDING, group_key, group_keys


def _catalog():
    m = MarkerModel()
    ids = {}
    for i in range(3):
        ids[f"ln2-{i}"] = m.add(100.0 + i, label="LN2 Valve opened", kind="ln2-open",
                                origin_kind=ORIGIN_DEVICE, origin_id="lsc-1")
    ids["vent"] = m.add(200.0, label="Vent Valve closed", kind="vent-close",
                        origin_kind=ORIGIN_DEVICE, origin_id="lsc-1", severity="warn")
    ids["note"] = m.add(300.0, label="sample in")
    ids["rec"] = m.add(400.0, kind=RECORDING, label="REC", t_end=450.0)
    return m, ids


def test_group_keys_name_label_type_severity_origin_and_device():
    m, ids = _catalog()
    assert group_keys(m.get(ids["ln2-0"])) == (
        "label:LN2 Valve opened", "kind:ln2-open", "severity:info", "origin:device",
        "device:lsc-1", "sample:(none)")         # the §18.2 sample axis: no sample ref
    assert not any(k.startswith("device:") for k in group_keys(m.get(ids["note"])))
    assert group_key("label", "x") == "label:x"


def test_hiding_one_tag_leaves_the_catalog_and_the_rest_alone():
    m, ids = _catalog()
    saves = []
    m.view_changed.connect(lambda: saves.append(1))
    m.set_hidden(ids["note"])
    assert m.is_hidden(ids["note"])
    assert m.hidden_reason(m.get(ids["note"])) == "tag"
    assert ids["note"] not in {x.id for x in m.visible()}
    assert ids["note"] in {x.id for x in m.visible(include_hidden=True)}
    assert ids["note"] in {x.id for x in m.all()}            # the catalog is untouched
    assert len(m.visible()) == 5 and m.hidden_count() == 1
    assert saves == [1]
    m.set_hidden(ids["note"])                                 # idempotent: no second save
    assert saves == [1]
    m.set_hidden(ids["note"], False)
    assert m.hidden_count() == 0 and saves == [1, 1]


def test_hiding_a_group_hides_every_tag_in_it():
    m, ids = _catalog()
    m.set_group_hidden("label:LN2 Valve opened")
    shown = {x.label for x in m.visible()}
    assert "LN2 Valve opened" not in shown
    assert {"Vent Valve closed", "sample in", "REC"} <= shown
    assert m.hidden_reason(m.get(ids["ln2-1"])) == "label:LN2 Valve opened"
    assert m.hidden_count() == 3
    m.set_group_hidden("device:lsc-1")                        # the whole device
    assert {x.label for x in m.visible()} == {"sample in", "REC"}
    m.set_group_hidden("label:LN2 Valve opened", False)       # still hidden via the device
    assert m.hidden_reason(m.get(ids["ln2-1"])) == "device:lsc-1"
    assert m.hidden_groups == {"device:lsc-1"}
    m.unhide_all()
    assert m.hidden_count() == 0 and m.hidden_groups == set()
    assert len(m.visible()) == 6


def test_group_counts_per_axis_count_hidden_tags_too():
    m, ids = _catalog()
    m.set_group_hidden("kind:ln2-open")
    assert m.group_counts("label") == {"LN2 Valve opened": 3, "Vent Valve closed": 1,
                                       "sample in": 1, "REC": 1}
    assert m.group_counts("device") == {"lsc-1": 4}
    assert m.group_counts("kind") == {"ln2-open": 3, "vent-close": 1, "tag": 1,
                                      "recording": 1}
    assert m.group_counts("severity") == {"info": 5, "warn": 1}
    assert m.group_counts("origin") == {"device": 4, "user": 2}


def test_the_project_lens_and_the_hide_state_compose():
    m, ids = _catalog()
    m.add_to_project(ids["note"], "p1")
    m.add_to_project(ids["vent"], "p2")
    m.set_lens(["p1"])                                        # p1 + unfiled tags
    assert {x.id for x in m.visible()} == set(ids.values()) - {ids["vent"]}
    m.set_group_hidden("origin:device")
    assert {x.id for x in m.visible()} == {ids["note"], ids["rec"]}
    assert m.hidden_count() == 3                              # counted within the lens


def test_view_state_round_trips_and_drops_tombstones():
    m, ids = _catalog()
    m.set_hidden(ids["note"])
    m.set_hidden(ids["vent"])
    m.set_group_hidden("label:LN2 Valve opened")
    m.remove(ids["vent"])                                     # a tombstone is not persisted
    state = m.view_state()
    assert state == {"hidden": [ids["note"]],
                     "hidden_groups": ["label:LN2 Valve opened"]}
    fresh = MarkerModel()
    fresh.from_list(m.to_list())                              # same ids, same catalog
    saves = []
    fresh.view_changed.connect(lambda: saves.append(1))
    fresh.load_view_state(state)
    assert saves == []                                        # a load is not an edit
    assert fresh.is_hidden(ids["note"])
    assert fresh.is_group_hidden("label:LN2 Valve opened")
    assert {x.label for x in fresh.visible()} == {"REC"}
    fresh.load_view_state({"hidden": "nope", "hidden_groups": [1, None]})   # junk
    assert fresh.hidden_count() == 0
    fresh.load_view_state(["not", "a", "dict"])
    assert fresh.hidden_count() == 0


def test_highlight_is_a_bus_with_one_emission_per_change():
    m, ids = _catalog()
    got = []
    m.highlight_changed.connect(got.append)
    m.set_highlight(ids["note"])
    m.set_highlight(ids["note"])
    m.set_highlight(None)
    assert got == [ids["note"], ""] and m.highlight == ""
