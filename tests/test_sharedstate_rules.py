"""``core/sharedstate``: what the merge of a shared file promises, one rule at a time.

The file type is made up (sharedstate_screen.py). ``merged`` does every merge both ways
round, so each case here also shows that it does not matter which side is called ours.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from sharedstate_screen import (
    ANNA,
    BOB,
    CAROL,
    KIND,
    SCREEN,
    asked,
    chart,
    copy_of,
    gauge,
    merged,
    panel,
    screen,
    titles,
)

from ferrodac.core.sharedstate import Change, Side, dump, merge3, open_conflicts
from ferrodac.core.sharedstate.conflicts import entry_step, field_step, fields, split
from ferrodac.core.sharedstate.ids import Counted, follow, is_unique, ref, unique_id
from ferrodac.core.sharedstate.types import (
    ByKind,
    Keyed,
    Map,
    Record,
    Set,
    Silent,
    Value,
    newer_wins,
)


def by(side, version):
    return dataclasses.replace(side, version=version)


# --- the simple cases --------------------------------------------------------------------

def test_a_side_that_changed_nothing_has_no_say():
    base = screen(chart(1, "Pressure"))
    theirs = screen(chart(1, "Pressure"), chart(2, "Water"), note="x")
    assert merged(base, base, theirs) == theirs
    assert merged(base, theirs, theirs) == theirs
    assert merged(base, None, base) is None
    assert merged(None, None, theirs) == theirs


def test_the_changes_of_both_sides_are_in_the_result():
    base = screen(chart(1, "Pressure"), chart(2, "Water"), gauge(3, "Main"),
                  names={"a/1": "Ion gauge"})
    ours = screen(chart(1, "Chamber pressure"), chart(2, "Water"), gauge(3, "Main"),
                  names={"a/1": "Ion gauge", "a/2": "Pirani"})
    theirs = screen(chart(1, "Pressure"), gauge(3, "Main"), gauge(4, "Foreline"),
                    routes={"a/2": ["gauge-4"]}, names={"a/1": "Penning"})
    got = merged(base, ours, theirs)
    assert titles(got) == ["Chamber pressure", "Main", "Foreline"]
    assert got["routes"] == {"a/2": ["gauge-4"]}
    assert got["names"] == {"a/1": "Penning", "a/2": "Pirani"}
    assert "_conflicts" not in got


def test_two_values_for_one_field_are_a_question_and_the_newer_one_counts_meanwhile():
    """The entry as other programs find it in the file (conflicts.py)."""
    got = merged(screen(chart(3, "Pressure")), screen(chart(3, "Chamber pressure")),
                 screen(chart(3, "P main")))
    assert titles(got) == ["P main"]
    assert got["_conflicts"] == [{
        "field": "panels[chart-3]/title",
        "label": 'Chart "Pressure" > title',
        "base": "Pressure",
        "in_force": "P main",
        "values": [
            {"value": "Chamber pressure", "by": "Anna", "bench": "Durga",
             "at": "2025-12-15T09:52:03Z", "commit": "ab12"},
            {"value": "P main", "by": "Bob", "bench": "Apparatnix",
             "at": "2025-12-15T09:54:40Z", "commit": "9f8e"}]}]


def test_at_the_same_second_the_commit_id_decides():
    late = dataclasses.replace(ANNA, at=BOB.at)
    got = merged(screen(note="a"), screen(note="b"), screen(note="c"), (late, BOB))
    assert got["note"] == "b", "ab12 sorts after 9f8e"


def test_a_number_that_was_only_rewritten_is_not_an_edit():
    base = screen(chart(1, "P", state={"y_min": 0, "y_max": 18}))
    ours = screen(chart(1, "P", state={"y_min": 0.0, "y_max": 18.0}))
    theirs = screen(chart(1, "P", state={"y_min": 0, "y_max": 20}))
    got = merged(base, ours, theirs)
    assert panel(got, "chart-1")["state"]["y_max"] == 20 and not asked(got)
    got = merged(base, ours, screen(chart(1, "P", state={"y_min": 0, "y_max": 18}), note="x"))
    assert json.dumps(panel(got, "chart-1")["state"]) == '{"y_min": 0.0, "y_max": 18.0}'
    assert asked(merged(screen(note=1), screen(note=True), screen(note=2))), \
        "but true is not 1"


# --- what is missing ------------------------------------------------------------------------

def test_a_field_an_older_version_does_not_know_stays():
    base = screen(unit="mbar")
    ours, theirs = screen(chart(1, "New")), screen(unit="Pa")
    for old in ("1.4.6", None, "?"):
        assert merged(base, ours, theirs, (by(ANNA, old), by(BOB, "1.5.1")))["unit"] == "Pa"
        assert merged(base, ours, screen(note="x", unit="mbar"),
                      (by(ANNA, old), by(BOB, "1.5.1")))["unit"] == "mbar"


def test_a_field_the_writer_knows_and_leaves_out_is_cleared():
    base, ours = screen(unit="mbar"), screen(chart(1, "New"))
    knows = (by(ANNA, "1.5.1"), by(BOB, "1.6.0"))
    assert "unit" not in merged(base, ours, screen(unit="mbar", note="x"), knows)
    got = merged(base, ours, screen(unit="Pa"), knows)
    assert got["unit"] == "Pa" and asked(got) == {"unit": ["deleted", "Pa"]}


def test_a_key_no_schema_knows_never_goes_by_being_left_out():
    """1.4.x drops what it does not know, at several places."""
    base = screen(chart(1, "P", later="x"), later={"b": 1})
    ours = screen(chart(1, "Pressure"))
    theirs = screen(chart(1, "P", later="y"), chart(2, "Q"), later={"b": 1})
    got = merged(base, ours, theirs)
    assert got["later"] == {"b": 1} and not asked(got)
    assert panel(got, "chart-1") == chart(1, "Pressure", later="y")


def test_a_field_that_is_always_written_never_goes_by_being_left_out():
    base = screen(chart(1, "P"))
    ours = screen({"id": "chart-1", "kind": "chart"}, note="x")
    assert titles(merged(base, ours, screen(chart(1, "P"), chart(2, "Q")))) == ["P", "Q"]


def test_an_entry_that_is_left_out_is_deleted():
    base = screen(chart(1, "P"), chart(2, "Q"), names={"a": "1", "b": "2"},
                  routes={"a": ["chart-1", "chart-2"]})
    ours = screen(chart(1, "P"), names={"b": "2"}, routes={"a": ["chart-1"]})
    theirs = copy_of(base) | {"notes": "x"}
    old = (by(ANNA, "1.4.0"), BOB)
    assert merged(base, ours, theirs, old) == ours | {"notes": "x"}


def test_a_hub_record_does_not_clear_what_it_cannot_carry():
    base = screen(notes="read me", unit="mbar")
    ours, theirs = screen(chart(1, "New")), screen(unit="mbar", notes="read me", names={"a": "b"})
    knows = by(ANNA, "1.5.1")
    assert "notes" not in merged(base, ours, theirs, (knows, BOB))
    got = merged(base, ours, theirs, (dataclasses.replace(knows, record=True), BOB))
    assert got["notes"] == "read me" and "unit" not in got


# --- what nobody did on purpose ----------------------------------------------------------------

def test_what_a_hub_record_cannot_carry_is_no_edit_against_it():
    """The base is a record, too. That it lacks a field does not mean the file got it since."""
    schema = Record({"marks": Keyed("id", Record({
        "id": Value(), "t": Value(), "colour": Value(in_record=False)}))})
    base = {"marks": [{"id": "a", "t": 1}, {"id": "b", "t": 1}]}
    file = {"marks": [{"id": "a", "t": 1, "colour": "red"}, {"id": "b", "t": 2, "colour": "red"}]}
    bob = dataclasses.replace(BOB, record=True)
    got = both_ways(schema, base, file, {"marks": []}, (ANNA, bob))
    assert got["marks"] == file["marks"][1:], "a goes; b was moved here, and asks"
    assert len(got["_conflicts"]) == 1
    got = both_ways(schema, base, file, {"marks": [{"id": "a", "t": 5}, {"id": "b", "t": 1}]},
                    (ANNA, bob))
    assert got == {"marks": [{"id": "a", "t": 5, "colour": "red"}, file["marks"][1]]}


def test_what_the_app_rewrites_by_itself_never_conflicts():
    base = screen(chart(1, "P"), {"id": "box-2", "kind": "box", "title": "Box"}, modified="1")
    ours = screen(chart(1, "P", state={"log": False}), modified="3", format=2,
                  **{"names": {}}) | {"panels": [
                      {"id": "box-2", "kind": "box", "title": "Box", "state": {"dock": "AAA"}},
                      chart(1, "P", state={"log": False})]}
    theirs = screen(chart(1, "P", state={"log": True}),
                    {"id": "box-2", "kind": "box", "title": "Box", "state": {"dock": "BBB"}},
                    modified="2")
    got = merged(base, ours, theirs)
    assert not asked(got)
    assert got["modified"] == "2" and got["format"] == 2
    assert panel(got, "chart-1")["state"] == {"log": True}, "Anna's app filled in the default"
    assert panel(got, "box-2")["state"] == {"dock": "BBB"}


@pytest.mark.parametrize("churn", [
    {"state": {"dock": "BBB"}}, {"state": {"dock": "BBB"}, "title": "Box"}])
def test_a_deletion_stands_against_churn(churn):
    base = screen({"id": "box-2", "kind": "box", "title": "Box"}, chart(1, "P"))
    ours = screen(chart(1, "P"))
    theirs = screen(chart(1, "P"), {"id": "box-2", "kind": "box", "title": "Box", **churn})
    assert merged(base, ours, theirs) == ours


def test_a_file_that_was_deleted_stays_deleted_against_churn_only():
    base = screen(chart(1, "P"), chart(2, "Q"), modified="1")
    churn = screen(chart(2, "Q"), chart(1, "P", state={"log": False}), modified="2")
    assert merged(base, None, churn) is None
    got = merged(base, None, screen(chart(1, "P"), chart(2, "Water"), modified="2"))
    assert titles(got) == ["P", "Water"]
    assert asked(got) == {'Screen "main"': ["deleted", "kept"]}


def test_an_edited_panel_stays_against_a_deletion_with_keep_or_delete():
    base = screen(chart(1, "P"), chart(2, "Q"))
    got = merged(base, screen(chart(1, "P")), screen(chart(1, "P"), chart(2, "Water")))
    assert titles(got) == ["P", "Water"]
    assert asked(got) == {'Chart "Q"': ["deleted", "kept"]}
    entry, = got["_conflicts"]
    assert entry["field"] == "panels[chart-2]" and entry["in_force"] == chart(2, "Water")


def test_a_panel_that_is_kept_keeps_its_channels():
    """What is routed into a panel stands elsewhere in the file, and went with it."""
    base = screen(chart(1, "P"), chart(2, "Q"), routes={"a": ["chart-1", "chart-2"],
                                                        "b": ["chart-2"]})
    ours = screen(chart(1, "P"), routes={"a": ["chart-1"]})
    theirs = screen(chart(1, "P"), chart(2, "Water"), routes=base["routes"])
    got = merged(base, ours, theirs)
    assert got["routes"] == base["routes"] and list(asked(got)) == ['Chart "Q"']
    # a channel routed into it is an edit of the panel, too
    theirs = screen(chart(1, "P"), chart(2, "Q"), routes={**base["routes"], "c": ["chart-2"]})
    got = merged(base, ours, theirs)
    assert got["routes"] == theirs["routes"] and list(asked(got)) == ['Chart "Q"']
    # but one that is taken away from it says no more than the deletion
    theirs = screen(chart(1, "P"), chart(2, "Q"), routes={"a": ["chart-1", "chart-2"]})
    assert merged(base, ours, theirs) == ours


# --- the same id on two benches -------------------------------------------------------------------

def two_charts(ours, theirs, routes_a=None, routes_b=None):
    base = screen(chart(1, "P"))
    return merged(base, screen(chart(1, "P"), ours, routes=routes_a),
                  screen(chart(1, "P"), theirs, routes=routes_b, note="x"))


def test_two_new_charts_with_one_id_both_stay_and_everything_follows():
    base = screen(chart(1, "P"))
    ours = screen(chart(1, "P"), chart(3, "Water"), routes={"a": ["chart-3"]})
    theirs = screen(chart(1, "P", group="chart-3"), chart(3, "Oil"),
                    routes={"b": ["chart-1", "chart-3"], "ui/chart-3": ["chart-1"]},
                    tree={"tabs": ["chart-1", "chart-3"], "shared_at": "2"})
    got = merged(base, ours, theirs)
    new = next(p["id"] for p in got["panels"] if p["title"] == "Oil")
    assert is_unique(new) and new.startswith("chart-u")
    assert panel(got, "chart-3")["title"] == "Water", "the older side's keeps the id"
    assert got["routes"] == {"a": ["chart-3"], "b": ["chart-1", new], f"ui/{new}": ["chart-1"]}
    assert panel(got, "chart-1")["group"] == new
    assert got["tree"]["tabs"] == ["chart-1", new]
    assert not asked(got)


def test_the_new_id_comes_from_the_content_alone():
    """Every bench that merges must make the same one, also when it meets the outcome of
    another bench's merge."""
    got = two_charts(chart(3, "Water"), chart(3, "Oil"), {"a": ["chart-3"]}, {"b": ["chart-3"]})
    same = two_charts(chart(3, "Water", group="chart-1"), chart(3, "Oil", state={"log": False}),
                      {"a": ["chart-3"]}, {"b": ["chart-3"]})
    assert got["panels"][2]["id"] == same["panels"][2]["id"]
    base = screen(chart(1, "P"))
    theirs = screen(chart(1, "P"), chart(3, "Oil"), routes={"b": ["chart-3"]})
    assert merged(base, got, theirs, (CAROL, BOB)) == got


def test_a_box_and_the_chart_in_it_that_were_both_made_twice():
    """Whether two boxes are one must not depend on the ids of the charts in them, which
    a merge may have changed already."""
    def both(t):
        return screen(chart(3, f"{t} chart", group="box-2"),
                      {"id": "box-2", "kind": "box", "title": f"{t} box"},
                      routes={t: ["chart-3"]})
    got = merged(screen(), both("Water"), both("Oil"))
    assert sorted(titles(got)) == ["Oil box", "Oil chart", "Water box", "Water chart"]
    box, inside = (next(p for p in got["panels"] if p["title"] == t)
                   for t in ("Oil box", "Oil chart"))
    assert inside["group"] == box["id"] != "box-2"
    for side in ("Water", "Oil"):
        assert merged(screen(), got, both(side), (CAROL, BOB)) == got
    # one that both sides made alike is one, whatever happened to the chart in it
    ours, theirs = both("Water"), both("Oil")
    theirs["panels"][1]["title"] = "Water box"
    got = merged(screen(), ours, theirs)
    assert sorted(titles(got)) == ["Oil chart", "Water box", "Water chart"]
    assert merged(screen(), got, theirs, (CAROL, BOB)) == got


@pytest.mark.parametrize("made", [
    ("both", "both", "both"), ("box", "chart", "both"), ("both", "chart", "both")])
def test_three_benches_that_made_a_chart_3_in_a_box_2(made):
    """Whoever merges first, the same one keeps the id, given who added what when. (In
    the second case Carol's box may have a new id already when her chart gets one.)"""
    docs = []
    for t, what in zip(("Water", "Oil", "Gas"), made, strict=True):
        doc = screen(chart(3, f"{t} chart", group="box-2"),
                     {"id": "box-2", "kind": "box", "title": f"{t} box"},
                     routes={t: ["chart-3"]})
        if what == "chart":
            doc["panels"] = [chart(3, f"{t} chart")]
        if what == "box":
            doc["panels"], doc["routes"] = doc["panels"][1:], {}
        docs.append(doc)
    sides = [dataclasses.replace(s, changes=(
        Change(s.at, s.ref, s.by, s.bench, before=None, after=d),))
        for s, d in zip((ANNA, BOB, CAROL), docs, strict=True)]
    ends = []
    for i, j, k in ((0, 1, 2), (0, 2, 1), (1, 2, 0)):
        first = merged(screen(), docs[i], docs[j], (sides[i], sides[j]))
        both = dataclasses.replace(max(sides[i], sides[j], key=lambda s: s.at),
                                   changes=sides[i].changes + sides[j].changes)
        end = merged(screen(), docs[k], first, (sides[k], both))
        ends.append(sorted((p["title"], p["id"], p.get("group")) for p in end["panels"]))
    assert ends[0] == ends[1] == ends[2]
    assert len(ends[0]) == sum(len(d["panels"]) for d in docs)


@pytest.mark.parametrize(("ours", "theirs", "routes_a", "routes_b"), [
    (chart(3, "Water"), chart(3, "Water"), {"a": ["chart-3"]}, {"a": ["chart-3"]}),
    (chart(3, "Water"), chart(3, "Oil"), {"a": ["chart-3"]}, {"a": ["chart-3"], "b": ["chart-3"]}),
    (chart(3, "Water"), chart(3, "Water"), {"a": ["chart-3"]}, {}),
    ({"id": "chart-3", "kind": "chart"}, {"id": "chart-3", "kind": "chart"}, {}, {}),
], ids=["equal", "a channel in common", "same title, one has no channel", "equal, no title"])
def test_the_same_chart_made_twice_is_one(ours, theirs, routes_a, routes_b):
    got = two_charts(ours, theirs, routes_a, routes_b)
    assert [p["id"] for p in got["panels"]] == ["chart-1", "chart-3"]
    assert got["routes"] == {**routes_a, **routes_b}


@pytest.mark.parametrize(("ours", "theirs", "routes_a", "routes_b"), [
    (chart(3, "Chart"), chart(3, "Chart"), {"a": ["chart-3"]}, {"b": ["chart-3"]}),
    (chart(3, "Water"), chart(3, "Oil"), {}, {}),
    ({**chart(3, "x"), "kind": "table"}, chart(3, "x"), {"a": ["chart-3"]}, {"a": ["chart-3"]}),
    ({"id": "chart-3", "kind": "chart"}, {"id": "chart-3", "kind": "chart", "group": "g"}, {}, {}),
], ids=["same title, other channels", "other titles", "other kinds", "no titles"])
def test_different_charts_with_one_id_are_two(ours, theirs, routes_a, routes_b):
    got = two_charts(ours, theirs, routes_a, routes_b)
    assert len(got["panels"]) == 3 and not asked(got)


def test_a_unique_id_is_always_the_same_panel():
    new = {**chart(3, "Water"), "id": unique_id("chart-", "seed")}
    got = two_charts(new, new | {"title": "Oil"})
    assert len(got["panels"]) == 2 and asked(got) == {'Chart "Water" > title': ["Water", "Oil"]}
    assert not is_unique("chart-17") and not is_unique("chart-1234567890")


# --- inside an item --------------------------------------------------------------------------------

def test_the_state_of_a_panel_merges_key_by_key():
    base = screen(chart(1, "P", state={"log": False, "traces": {"a": "A"}}))
    ours = screen(chart(1, "P", state={"log": True, "traces": {"a": "A"}}))
    theirs = screen(chart(1, "P", state={"log": False, "traces": {"a": "Ion", "b": "B"}}))
    got = merged(base, ours, theirs)
    assert panel(got, "chart-1")["state"] == {"log": True, "traces": {"a": "Ion", "b": "B"}}
    assert not asked(got)


def test_keys_that_belong_together_are_one_value():
    base = screen(chart(1, "P", state={"y_min": 0, "y_max": 10}))
    ours = screen(chart(1, "P", state={"y_min": 5, "y_max": 10}))
    theirs = screen(chart(1, "P", state={"y_min": 0, "y_max": 3}))
    got = merged(base, ours, theirs)
    assert panel(got, "chart-1")["state"] == {"y_min": 0, "y_max": 3}, "never 5 to 3"
    assert got["_conflicts"][0]["field"] == "panels[chart-1]/state/y_min+y_max"
    assert asked(got) == {'Chart "P" > y range': [{"y_min": 5, "y_max": 10},
                                                  {"y_min": 0, "y_max": 3}]}


def test_the_state_of_an_unknown_kind_is_one_value():
    def plugin(**state):
        return screen({"id": "p-1", "kind": "plugin", "title": "X", "state": state})
    got = merged(plugin(a=1, b=1), plugin(a=2, b=1), plugin(a=1, b=2))
    assert got["panels"][0]["state"] == {"a": 1, "b": 2}
    assert asked(got) == {'Plugin "X" > settings': [{"a": 2, "b": 1}, {"a": 1, "b": 2}]}


def test_an_input_with_room_for_one_channel():
    """Taking both would only make the app drop one, without a word."""
    base = screen(gauge(1, "G"), chart(2, "P"), routes={"a": ["gauge-1"]})
    ours = screen(gauge(1, "G"), chart(2, "P"), routes={"b": ["chart-2", "gauge-1"]})
    theirs = screen(gauge(1, "G"), chart(2, "P"), routes={"a": ["chart-2"], "c": ["gauge-1"]})
    got = merged(base, ours, theirs)
    assert got["routes"] == {"a": ["chart-2"], "b": ["chart-2"], "c": ["gauge-1"]}
    assert asked(got) == {'Input of "gauge-1"': ["b", "c"]}
    assert got["_conflicts"][0]["field"] == "routes[~>gauge-1]"
    assert merged(base, base, ours) == ours
    same = screen(gauge(1, "G"), chart(2, "P"), routes={"a": ["chart-2"], "b": ["gauge-1"]})
    assert not asked(merged(base, ours, same)), "both routed b into it"


def test_a_silent_entry_is_deleted_without_a_question():
    colours = Record({"colours": Map(Silent(newer_wins, why="the app picks most of them"))})
    base, ours, theirs = ({"colours": c} for c in (
        {"a": "red", "b": "red"}, {"b": "blue", "c": "red"}, {"a": "green", "b": "green"}))
    for docs, sides in (((ours, theirs), (ANNA, BOB)), ((theirs, ours), (BOB, ANNA))):
        assert merge3(colours, base, *docs, sides).value == {"colours": {"b": "green", "c": "red"}}


def test_the_later_share_wins_and_nobody_is_asked():
    base = screen(tree={"shared_at": "2026-12-01T00:00:00Z", "tabs": ["x"]})
    ours = screen(tree={"shared_at": "2026-12-09T00:00:00Z", "tabs": ["y"]})
    theirs = screen(tree={"shared_at": "2026-12-05T00:00:00Z", "tabs": ["z"]}, note="1")
    assert merged(base, ours, theirs) == screen(tree=ours["tree"], note="1")


def test_the_order_of_a_list_merges_and_never_conflicts():
    a, b, c, d, e = (chart(n, t) for n, t in enumerate("abcde"))
    assert titles(merged(screen(a, b, c), screen(c, a, b), screen(a, d, b, c))) == list("cadb")
    assert titles(merged(screen(a, b), screen(a, d, b), screen(a, e, b))) == list("adeb")
    assert titles(merged(screen(a, b, c), screen(b, a, c), screen(c, b, a))) == list("cba")


# --- open questions -------------------------------------------------------------------------------

def question():
    """A base, and the merge of two edits of one title: (base, merged)."""
    base = screen(chart(1, "P"), chart(2, "Q"))
    got = merged(base, screen(chart(1, "Anna's"), chart(2, "Q")),
                 screen(chart(1, "Bob's"), chart(2, "Q")))
    assert asked(got) == {'Chart "P" > title': ["Anna's", "Bob's"]}
    return base, got


def retitled(doc, title, n=0):
    doc = copy_of(doc)
    doc["panels"][n]["title"] = title
    return doc


def without_marks(doc):
    return {k: v for k, v in doc.items() if k != "_conflicts"}


@pytest.mark.parametrize("title", ["Anna's", "Bob's (new)", "P"])
@pytest.mark.parametrize("drops", [True, False], ids=["drops the entry", "carries the entry"])
def test_an_edit_of_the_field_closes_the_question(title, drops):
    """Also one by a version that knows nothing of it, and also when it is merged in."""
    _, marked = question()
    edited = retitled(marked, title)
    edited = without_marks(edited) if drops else edited
    assert open_conflicts(SCREEN, marked) and not open_conflicts(SCREEN, edited)
    other = retitled(marked, "Water", n=1)
    got = merged(marked, edited, other, (CAROL, BOB))
    assert titles(got) == [title, "Water"] and not asked(got)


def test_an_open_question_stays_and_stays_once():
    base, marked = question()
    a, b = retitled(marked, "Water", n=1), marked | {"note": "x"}
    got = merged(marked, a, b, (CAROL, BOB))
    assert got["_conflicts"] == marked["_conflicts"]
    # two benches merged the same two edits, and only then see each other
    got = merged(base, a, b, (CAROL, BOB))
    assert got["_conflicts"] == marked["_conflicts"] and got["note"] == "x"


def test_a_version_without_marks_drops_the_entry_and_so_closes_it():
    _, marked = question()
    ours = without_marks(marked) | {"note": "x"}
    got = merged(marked, ours, retitled(marked, "Water", n=1), (by(CAROL, "1.4.6"), BOB))
    assert titles(got) == ["Bob's", "Water"] and not asked(got)


def test_a_third_answer_joins_the_question():
    base, marked = question()
    got = merged(base, marked, screen(chart(1, "Carol's"), chart(2, "Q")), (BOB, CAROL))
    assert titles(got) == ["Carol's", "Q"]
    assert list(asked(got).values()) == [["Anna's", "Bob's", "Carol's"]]


def test_somebody_who_edited_the_field_after_the_question_has_answered_it():
    _, marked = question()
    got = merged(marked, retitled(marked, "Carol's"), retitled(marked, "Dora's"), (CAROL, BOB))
    assert list(asked(got).values()) == [["Dora's", "Carol's"]], "a new question, of theirs"


def test_a_deletion_by_somebody_who_never_saw_the_question_does_not_answer_it():
    """The newer title counts for now, and it is that of the base: so the panel looks as
    if nobody had touched it, but the question holds what Anna made of it."""
    routes = {"a": ["chart-2"]}
    early = screen(chart(1, "P"), chart(2, "Q"), routes=routes)
    base = screen(chart(1, "P"), chart(2, "Water"), routes=routes)
    marked = merged(early, screen(chart(1, "P"), chart(2, "Anna's"), routes=routes), base)
    assert titles(marked) == ["P", "Water"]
    got = merged(base, marked, screen(chart(1, "P")), (BOB, CAROL))
    assert titles(got) == ["P", "Water"] and got["routes"] == routes
    assert list(asked(got).values()) == [["kept", "deleted"], ["Anna's", "Water"]]
    got = merged(marked, marked | {"note": "x"}, screen(chart(1, "P")), (BOB, CAROL))
    assert titles(got) == ["P"] and not asked(got), "this one saw it"
    assert merged(base, None, marked, (CAROL, BOB)), "the same for the whole file"


def test_keep_or_delete_ends_with_the_next_edit_and_with_the_deletion():
    base = screen(chart(1, "P"), chart(2, "Q"))
    marked = merged(base, screen(chart(1, "P")), screen(chart(1, "P"), chart(2, "Water")))
    assert list(asked(marked).values()) == [["deleted", "kept"]]
    other = marked | {"note": "x"}
    gone = marked | {"panels": marked["panels"][:1]}
    got = merged(marked, gone, other, (CAROL, BOB))
    assert titles(got) == ["P"] and not asked(got)
    got = merged(marked, retitled(marked, "Water 2", n=1), other, (CAROL, BOB))
    assert titles(got) == ["P", "Water 2"] and not asked(got)
    assert not open_conflicts(SCREEN, retitled(marked, "Water 2", n=1))
    assert open_conflicts(SCREEN, retitled(marked, "Pressure", n=0)), "another panel"


def test_an_answer_stands_against_a_third_value():
    """Bob's was in force, and whoever dropped the entry said: that is right. Carol did
    not know, and her value is as good."""
    base, marked = question()
    answered = without_marks(marked)
    carols = merged(base, marked, screen(chart(1, "Carol's"), chart(2, "Q")), (BOB, CAROL))
    dora = Side(CAROL.at + 60, "d0", "Dora", "Lab", "1.5.0")
    got = merged(marked, answered, carols, (dora, CAROL))
    assert titles(got)[0] == "Bob's"
    assert list(asked(got).values()) == [["Carol's", "Bob's"]]
    # against an edit by somebody who saw the question, an old version that dropped the
    # entry without knowing what it is says nothing
    got = merged(marked, answered, retitled(marked, "Carol's"), (by(dora, "1.4.6"), CAROL))
    assert titles(got)[0] == "Carol's" and not asked(got)


def test_a_value_somebody_has_moved_on_from_is_no_answer_any_more():
    """Bob's title was the base's; now he has another one."""
    base, marked = question()
    bobs = screen(chart(1, "Bob's"), chart(2, "Q"))
    later = dataclasses.replace(BOB, at=CAROL.at)
    got = merged(bobs, marked, screen(chart(1, "Bob's second"), chart(2, "Q")), (BOB, later))
    assert list(asked(got).values()) == [["Anna's", "Bob's second"]]


def test_two_benches_that_merge_at_once_lose_no_value():
    """Carol's title is pushed, and Anna and Bob each merge with it. Bob's push is
    refused, so he merges with Anna's merge: Carol's is the base's now, and still one of
    the three that are asked about."""
    base, annas, bobs, carols = (screen(chart(1, t)) for t in ("P", "Anna's", "Bob's", "Carol's"))
    carol = dataclasses.replace(CAROL, at=ANNA.at - 60)
    pushed, refused = (merged(base, d, carols, (s, carol)) for d, s in ((annas, ANNA), (bobs, BOB)))
    got = merged(carols, refused, pushed, (BOB, ANNA))
    assert list(asked(got).values()) == [["Carol's", "Anna's", "Bob's"]]
    assert got == merged(base, bobs, pushed, (BOB, ANNA)), "as if he had merged only once"


@pytest.mark.parametrize("known", ["Anna's", "Bob's"], ids=["the other value", "the one in force"])
def test_an_answer_that_was_one_of_the_values_is_still_an_answer(known):
    """Dora decides for a title that is there already. Bob, before he sees that, writes
    another one: these two are asked about then, also after the next merge."""
    base, marked = question()
    dora = Side(CAROL.at + 60, "d0", "Dora", "Lab", "1.5.0")
    later = dataclasses.replace(BOB, at=CAROL.at + 120, ref="b2")
    answer = without_marks(retitled(marked, known))
    second = merged(marked, answer, without_marks(retitled(marked, "Second")), (dora, later))
    assert list(asked(second).values()) == [[known, "Second"]]
    third = without_marks(retitled(marked, "Third"))
    got = merged(marked, second, third, (later, dataclasses.replace(CAROL, at=CAROL.at + 180)))
    assert list(asked(got).values()) == [[known, "Second", "Third"]]


def test_delete_as_an_answer_is_not_forgotten_either():
    base = screen(chart(1, "P"), chart(2, "Q"))
    gone = screen(chart(1, "P"))
    marked = merged(base, gone, screen(chart(1, "P"), chart(2, "Water")))
    assert list(asked(marked).values()) == [["deleted", "kept"]]
    dora = Side(CAROL.at + 60, "d0", "Dora", "Lab", "1.5.0")
    later = dataclasses.replace(BOB, at=CAROL.at + 120, ref="b2")
    second = merged(marked, gone, without_marks(retitled(marked, "Water 2", n=1)), (dora, later))
    entry, = second["_conflicts"]
    assert [v["by"] for v in entry["values"]] == ["Dora", "Bob"], "a new question"
    got = merged(marked, second, without_marks(retitled(marked, "Water 3", n=1)),
                 (later, dataclasses.replace(CAROL, at=CAROL.at + 180)))
    assert asked(got) == {'Chart "Water"': ["deleted", "kept"],
                          'Chart "Water" > title': ["Water 2", "Water 3"]}


def test_keep_or_delete_stays_open_when_a_merge_fills_in_a_field():
    """The question holds the chart as Anna left it. Bob's base has a setting that she
    did not have: it is filled in, and that is no answer."""
    base = screen(chart(1, "P", state={"y_min": 0}))
    with_log = screen(chart(1, "P", state={"y_min": 0, "log": True}))
    annas = screen(chart(1, "P", state={"y_min": 0, "band_width": 2}))
    carol = dataclasses.replace(CAROL, at=ANNA.at - 60)
    marked = merged(base, annas, screen(), (ANNA, carol))
    assert list(asked(marked).values()) == [["deleted", "kept"]]
    got = merged(with_log, with_log | {"note": "x"}, marked, (BOB, ANNA))
    assert ["deleted", "kept"] in asked(got).values() and titles(got) == ["P"]


def test_a_question_survives_what_the_app_does_by_itself():
    base = screen(chart(1, "P", state={"y_min": 0, "y_max": 1}))
    ours, theirs = (screen(chart(1, "P", state={"y_min": 0, "y_max": n})) for n in (2, 3))
    marked = merged(base, ours, theirs)
    opened = copy_of(marked) | {"modified": "now", "format": 2}
    opened["panels"][0]["state"] |= {"log": False, "y_min": 0.0}
    assert open_conflicts(SCREEN, opened)
    assert asked(merged(marked, opened, marked | {"note": "x"}, (CAROL, BOB)))


def test_a_question_survives_a_default_that_is_filled_in():
    """Also where the default belongs to the value the question is about."""
    base, ours, theirs = (screen(chart(1, "P", state={"band_width": n})) for n in (1, 2, 3))
    marked = merged(base, ours, theirs)
    assert panel(marked, "chart-1")["state"] == {"band_width": 3}, "the default is not written"
    opened = copy_of(marked)
    opened["panels"][0]["state"]["band"] = False
    assert open_conflicts(SCREEN, opened)
    filled = copy_of(base)
    filled["panels"][0]["state"]["band"] = False
    got = merged(base, marked, filled, (BOB, CAROL))
    assert panel(got, "chart-1")["state"] == {"band": False, "band_width": 3}
    assert len(asked(got)) == 1
    # a version whose schema had no default there yet wrote the entry without it
    entry, = opened["_conflicts"]
    for value in (entry["base"], entry["in_force"], *(v["value"] for v in entry["values"])):
        del value["band"]
    assert open_conflicts(SCREEN, opened)


def test_a_question_moves_with_a_panel_that_gets_a_new_id():
    """Bob's chart-3 carries an open question when it turns out that Anna has one, too."""
    base = screen(chart(1, "P"))
    early = screen(chart(1, "P"), chart(3, "Oil"), routes={"b": ["chart-3"]})
    marked = merged(early, screen(chart(1, "P"), chart(3, "Oil 1"), routes={"b": ["chart-3"]}),
                    screen(chart(1, "P"), chart(3, "Oil 2"), routes={"b": ["chart-3"]}))
    ours = screen(chart(1, "P"), chart(3, "Water"), routes={"a": ["chart-3"]})
    got = merged(base, ours, marked)
    new = next(p["id"] for p in got["panels"] if p["title"] == "Oil 2")
    assert [c["field"] for c in got["_conflicts"]] == [f"panels[{new}]/title"]


def test_an_entry_tells_nothing_about_the_bench_that_merged():
    _, got = question()
    said = {k for v in got["_conflicts"][0]["values"] for k in v}
    assert set(got["_conflicts"][0]) == {"field", "label", "base", "in_force", "values"}
    assert said == {"value", "by", "bench", "at", "commit"}


def test_a_question_below_a_field_this_schema_does_not_look_into_is_carried():
    """A later version merges the inside of ``extra``; here it is one value."""
    later = Record({**SCREEN.fields, "extra": Map(Value("extra"))})
    base, ours, theirs = (screen(extra={"x": x}) for x in ("0", "1", "2"))
    marked = merge3(later, base, ours, theirs, (ANNA, BOB)).value
    assert marked["_conflicts"][0]["field"] == "extra[x]"
    got = merged(marked, marked | {"note": "x"}, marked | {"names": {"a": "b"}}, (CAROL, BOB))
    assert got["_conflicts"] == marked["_conflicts"]


def test_names_with_the_signs_of_a_path_in_them():
    odd = ("~a/b[1]~>", "", "~1", "~e", "~>gauge-1", "x~+1")
    base, ours, theirs = (screen(names=dict.fromkeys(odd, x), **{"a/b~": x, "~1": x, "": x})
                          for x in "xyz")
    marked = merged(base, ours, theirs)
    assert len(marked["_conflicts"]) == 9
    for key in odd:
        edited = marked | {"names": marked["names"] | {key: "w"}}
        assert len(open_conflicts(SCREEN, edited)) == 8, key
    for key in ("a/b~", "~1", ""):
        assert len(open_conflicts(SCREEN, marked | {key: "w"})) == 8, key
    for name in (*odd, "a/b~", "~0", "~3]"):
        path = "x" + field_step(name) + entry_step(name) + entry_step(name, 2) \
            + entry_step((name,))
        assert split(path) == [(False, "x", 0), (False, name, 0), (True, name, 0),
                               (True, name, 2), (True, (name,), 0)]
        assert fields(path) == [("", "x"), ("x", name)]


# --- who did it --------------------------------------------------------------------------------------

def test_the_changes_of_a_side_name_the_person_who_changed_the_field():
    """A side is often several people's work, merged long ago. Without the changes, the
    last of them would be named, and with the time of the last change."""
    base = screen(chart(1, "P"), chart(2, "Q"))
    annas = screen(chart(1, "Anna's"), chart(2, "Q"))
    carols = annas | {"note": "x"}
    bobs = screen(chart(1, "Bob's"), chart(2, "Q"))
    changes = (Change(ANNA.at, ANNA.ref, ANNA.by, ANNA.bench, before=base, after=annas),
               Change(CAROL.at, CAROL.ref, CAROL.by, CAROL.bench,
                      before=dump(KIND, annas), after=dump(KIND, carols)))
    got = merged(base, carols, bobs, (CAROL, BOB))
    assert titles(got)[0] == "Anna's", "all we know is that Carol was last there"
    got = merged(base, carols, bobs, (dataclasses.replace(CAROL, changes=changes), BOB))
    assert titles(got)[0] == "Bob's"
    assert [v["by"] for v in got["_conflicts"][0]["values"]] == ["Anna", "Bob"]
    # also when the value is not what Anna wrote to the letter: her version left out a part
    base, annas, bobs = (screen(chart(1, "P", state=s)) for s in (
        {"y_min": 0, "band": True, "band_width": 1}, {"y_min": 0, "band_width": 2},
        {"y_min": 0, "band": True, "band_width": 3}))
    schema = Record({"panels": SCREEN.fields["panels"], "note": Value()})
    changes = (Change(ANNA.at, by="Anna", before=base, after=annas),
               Change(CAROL.at, by="Carol", before=annas, after=annas | {"note": "x"}))
    got = merge3(schema, base, annas | {"note": "x"}, bobs,
                 (dataclasses.replace(CAROL, changes=changes), BOB)).value
    entry, = got["_conflicts"]
    assert [(v["by"], v["value"]) for v in entry["values"]] == [
        ("Anna", {"band": True, "band_width": 2}), ("Bob", {"band": True, "band_width": 3})]


def test_who_deleted_the_chart_did_not_clear_its_fields():
    """Anna cleared the group, and later Carol deleted the chart. Bob's group is newer
    than what Anna did, so it counts."""
    base = screen(chart(1, "P", group="g"))
    annas = screen(chart(1, "Anna's"))
    marked = merged(base, annas, screen(), (ANNA, CAROL))
    side = dataclasses.replace(CAROL, changes=(
        Change(ANNA.at, ANNA.ref, ANNA.by, ANNA.bench, before=base, after=annas),
        Change(CAROL.at, CAROL.ref, CAROL.by, CAROL.bench, before=base, after=screen())))
    got = merged(base, marked, screen(chart(1, "P", group="h")), (side, BOB))
    entry = next(c for c in got["_conflicts"] if c["field"].endswith("/group"))
    assert [v["by"] for v in entry["values"]] == ["Anna", "Bob"] and entry["in_force"] == "h"


def test_who_deleted_the_gauge_did_not_choose_its_channel():
    """Anna chose channel b, and later Carol deleted the gauge, with its route."""
    base = screen(gauge(1, "G"), routes={"a": ["gauge-1"]})
    annas = screen(gauge(1, "G"), routes={"b": ["gauge-1"]})
    marked = merged(base, annas, screen(), (ANNA, CAROL))
    side = dataclasses.replace(CAROL, changes=(
        Change(ANNA.at, ANNA.ref, ANNA.by, ANNA.bench, before=base, after=annas),
        Change(CAROL.at, CAROL.ref, CAROL.by, CAROL.bench, before=base, after=screen())))
    got = merged(base, marked, screen(gauge(1, "G"), routes={"c": ["gauge-1"]}), (side, BOB))
    entry = next(c for c in got["_conflicts"] if c["field"].startswith("routes"))
    assert [(v["value"], v["by"]) for v in entry["values"]] == [("b", "Anna"), ("c", "Bob")]
    assert got["routes"] == {"c": ["gauge-1"]}


def test_of_two_silent_values_the_newer_is_the_one_that_was_written_later():
    base, annas = screen(modified="1"), screen(modified="2")
    side = dataclasses.replace(CAROL, changes=(
        Change(ANNA.at, ANNA.ref, ANNA.by, ANNA.bench, before=base, after=annas),
        Change(CAROL.at, CAROL.ref, CAROL.by, CAROL.bench, before=annas,
               after=annas | {"note": "x"})))
    theirs = screen(modified="3")
    assert merged(base, annas | {"note": "x"}, theirs, (CAROL, BOB))["modified"] == "2"
    assert merged(base, annas | {"note": "x"}, theirs, (side, BOB))["modified"] == "3"


def test_a_new_id_never_replaces_an_entry_that_is_there():
    """It cannot be there by accident; but if it is, nothing is lost."""
    doc = {"ui/chart-3": ["a"], "ui/chart-9": ["b"]}
    got = follow(SCREEN.fields["routes"], doc, {"panel": {"chart-3": "chart-9"}})
    assert got == doc
    assert follow(SCREEN.fields["routes"], {"ui/chart-3": ["chart-3"]},
                  {"panel": {"chart-3": "chart-9"}}) == {"ui/chart-9": ["chart-9"]}


# --- a schema that makes no sense -----------------------------------------------------------------------

def test_a_mistake_in_a_schema_is_an_error_at_once():
    with pytest.raises(TypeError):
        Record({"a": Map(Value())}, together={"x": ("a", "b")})
    with pytest.raises(TypeError):
        Map(Value(), single=bool)


def test_an_unknown_time_is_older_than_any():
    got = merged(screen(note="a"), screen(note="b"), screen(note="c"), (Side(), BOB))
    assert got["note"] == "c" and json.dumps(got["_conflicts"])
    assert Side(1e30).stamp == ""


# --- what only some files need (types.py says why) -----------------------------------------

def both_ways(schema, base, ours, theirs, sides=(ANNA, BOB)):
    got = merge3(schema, base, ours, theirs, sides)
    assert got == merge3(schema, base, theirs, ours, sides[::-1])
    return got.value


SLIDER = Record({
    "pos": Silent(newer_wins, why="where it was left", goes_with=("min", "max")),
    "min": Value(), "max": Value(default=1), "note": Value(),
}, together={"range": ("min", "max")})


def test_a_position_is_taken_from_the_side_whose_range_is_taken():
    base = {"pos": 5, "min": 0, "max": 10}
    anna, bob = {"pos": 40, "min": 0, "max": 100}, {"pos": 7, "min": 0, "max": 10}
    assert both_ways(SLIDER, base, anna, bob) == anna, "Bob moved it last, in the old range"
    assert both_ways(SLIDER, base, anna, {**anna, "pos": 8})["pos"] == 8, "one range: the newer"
    ask = both_ways(SLIDER, base, anna, {"pos": 1, "min": 0, "max": 2})
    assert (ask["pos"], ask["max"]) == (1, 2) and ask["_conflicts"], "that of the range in force"
    filled = both_ways(SLIDER, {"pos": 5, "min": 0}, {"pos": 4, "min": 0, "max": 1},
                       {"pos": 6, "min": 0, "note": "x"})
    assert filled["pos"] == 6, "a default that is filled in is no other range"


def test_goes_with_needs_fields_that_stand_for_themselves():
    with pytest.raises(TypeError):
        Record({"pos": Silent(newer_wins, why="", goes_with=("range",))})
    with pytest.raises(TypeError):
        Record({"a": Silent(newer_wins, why="", goes_with=("b",)),
                "b": Silent(newer_wins, why="", goes_with=("a",))})


ORDERS = Record({
    "panels": Keyed("id", Record({"id": Value(), "title": Value()}), ids=Counted("panel")),
    "order": Map(Silent(newer_wins, why="the order of the curves"), sticky=True,
                 follow=(ref("panel"),)),
})


def test_an_entry_of_a_sticky_map_goes_with_its_item_only():
    a, b, c = ({"id": i, "title": i} for i in ("p-1", "p-2", "p-3"))
    base = {"panels": [a, b], "order": {"p-1": ["x", "y"], "p-2": ["z", "x"], "gone": []}}
    left = {"panels": [a, b, c], "order": {"p-2": ["z", "x"]}}      # does not know p-1's
    edit = {"panels": [a, {**b, "title": "B"}], "order": base["order"]}
    assert both_ways(ORDERS, base, left, edit)["order"] == base["order"]
    assert both_ways(ORDERS, base, {"panels": [a, b, c]}, edit)["order"] == base["order"]
    gone = {"panels": [a], "order": {"p-1": ["x", "y"], "gone": []}}
    assert set(both_ways(ORDERS, base, gone, {**base, "panels": [a, b, c]})["order"]) \
        == {"p-1", "gone"}, "p-2 was deleted, and its order with it"
    kept = both_ways(ORDERS, base, gone, edit)
    assert kept["order"]["p-2"] == ["z", "x"], "edited there, so it stays, order and all"
    nothing = {"panels": [a], "order": {}}
    assert "order" not in both_ways(ORDERS, {"panels": [a, b], "order": {"p-2": []}},
                                    {"panels": [a]}, {"panels": [a, b], "order": {"p-2": []},
                                                      "x": 1}), "not an empty one either"
    assert both_ways(ORDERS, None, nothing, {"panels": [a, b], "order": {}})["order"] == {}


JOBS = Record({
    "jobs": Keyed("id", ByKind(("file", "template"), {}, other=Record({
        "id": Value(), "file": Value("script"), "template": Value(), "name": Value("name"),
        "bindings": Map(Value("input")), "seen": Silent(newer_wins, why="a time"),
    })), name=lambda job: f"Job {job.get('name')}", deletion_stands=True)})


def job(**more):
    return {"id": "j1", "file": "a.py", "template": "a", "name": "ramp",
            "bindings": {"P": "ch1"}, **more}


def jobs(*those, **more):
    return {"jobs": list(those), **more}


def test_an_item_whose_deletion_stands_is_out_of_the_list_while_it_is_asked_about():
    base, edit = jobs(job()), jobs(job(name="ramp 2"))
    got = both_ways(JOBS, base, jobs(), edit)
    assert got["jobs"] == [] and asked(got) == {"Job ramp": ["deleted", job(name="ramp 2")]}
    assert "in_force" not in got["_conflicts"][0]
    late = both_ways(JOBS, base, jobs(), edit, (BOB, ANNA))
    assert late["jobs"] == [], "also when the deletion is the older one"
    # what the app does by itself is still no edit
    assert both_ways(JOBS, base, jobs(), jobs(job(seen=9))) == jobs()

    more = both_ways(JOBS, got, {**got, "x": 1}, {**got, "y": 2}, (CAROL, CAROL))
    assert more["jobs"] == [] and asked(more) == asked(got), "nobody has answered yet"
    assert open_conflicts(JOBS, got) == got["_conflicts"]
    back = jobs(job(name="ramp 2"), _conflicts=got["_conflicts"])
    assert not open_conflicts(JOBS, back), "putting it back is the answer"
    assert both_ways(JOBS, got, back, {**got, "y": 2})["jobs"] == back["jobs"]
    assert not asked(both_ways(JOBS, got, jobs(), {**got, "y": 2})), "so is taking the mark out"


def test_of_two_edits_that_met_a_deletion_both_are_held():
    base = jobs(job())
    got = both_ways(JOBS, base, jobs(), jobs(job(name="ramp 2")))
    third = both_ways(JOBS, base, got, jobs(job(name="ramp 3")), (BOB, CAROL))
    assert third["jobs"] == [] and asked(third) == {
        "Job ramp": ["deleted", job(name="ramp 2"), job(name="ramp 3")]}


def test_another_kind_by_two_keys_is_another_item():
    base = jobs(job())
    got = both_ways(JOBS, base, jobs(job(bindings={"P": "ch2"})),
                    jobs(job(bindings={"P": "ch1", "Q": "ch3"})))
    assert got == jobs(job(bindings={"P": "ch2", "Q": "ch3"}))
    ask = both_ways(JOBS, base, jobs(job(bindings={"P": "ch2"})), jobs(job(file="b.py")))
    assert asked(ask) == {"Job ramp": [job(bindings={"P": "ch2"}), job(file="b.py")]}
    assert ask["jobs"] == [job(file="b.py")], "not the inputs of one script for the other"


CHANNELS = Record({"list": Keyed("key", Record({"key": Value()}), label="Channels",
                                 empty_is_all=True)})


def channels(*keys):
    return {"list": [{"key": k} for k in keys]}


def test_an_empty_list_that_means_all_never_comes_from_two_lists():
    base = channels("a", "b")
    assert both_ways(CHANNELS, base, channels("a"), channels("a", "b", "c")) == channels("a", "c")
    ask = both_ways(CHANNELS, base, channels("a"), channels("b"))
    assert ask["list"] == channels("b")["list"], "not all channels"
    assert asked(ask) == {"Channels": [channels("a")["list"], channels("b")["list"]]}
    ask = both_ways(CHANNELS, base, channels(), channels("a", "b", "c"))
    assert asked(ask) == {"Channels": [[], channels("a", "b", "c")["list"]]}, "all, or these"
    assert both_ways(CHANNELS, base, channels(), {**base, "x": 1})["list"] == [], "all again"
    assert not asked(both_ways(CHANNELS, channels(), channels("a"), channels("b"))), \
        "two first choices are both taken"


def test_a_map_can_say_what_its_keys_and_inputs_are_called():
    def name(key, docs):
        return f"Input {key} ({len(docs)} documents, {docs[-1]['unit']})"
    schema = Record({"unit": Value(), "names": Map(Value(), name=name),
                     "into": Map(Set(), single=lambda sink: True, name=name)})
    base = {"unit": "Pa", "names": {"k": "a"}, "into": {"ch1": ["g"]}}
    got = both_ways(schema, base, {"unit": "Pa", "names": {"k": "b"}, "into": {"ch2": ["g"]}},
                    {"unit": "Pa", "names": {"k": "c"}, "into": {"ch3": ["g"]}})
    assert asked(got) == {"Input g (3 documents, Pa)": ["ch2", "ch3"],
                          "Input k (3 documents, Pa)": ["b", "c"]}
