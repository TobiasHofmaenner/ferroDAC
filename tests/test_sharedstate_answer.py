"""An open question is decided (``core/sharedstate/answer.py``): what stands in the file
then, and what the other benches make of it.
"""

from __future__ import annotations

import dataclasses
import json
import random
from pathlib import Path

import pytest
from sharedstate_files import LAYOUTS
from sharedstate_random import Writer, kind_of, random_spec

from ferrodac.core.sharedstate import (
    CONFLICTS,
    Side,
    classify,
    dump,
    merge3,
    merge_file,
    open_conflicts,
)
from ferrodac.core.sharedstate import answer as A
from ferrodac.core.sharedstate.conflicts import KEPT, above, entries
from ferrodac.core.sharedstate.ids import follow, gone_items
from ferrodac.core.sharedstate.text import read
from ferrodac.core.sharedstate.types import MISSING

T0 = 1_798_700_000.0
U1, U2 = (f"{c}0000000-0000-4000-8000-00000000000{c}" for c in "ab")
LAYOUT = "layouts/Main.json"


def side(name, at=T0, **more):
    return Side(at=at, ref=name.lower(), by=name, bench=f"{name}-PC", version="1.5.0", **more)


def who_decides(name="Cleo", at=T0 + 600):
    return dataclasses.replace(side(name, at).claim(None), commit="")


def body(doc):
    return {k: v for k, v in doc.items() if k != CONFLICTS}


def questions(rel, doc):
    return {e["field"]: e for e in open_conflicts(classify(rel).schema, doc) if "field" in e}


def asked(rel, base, anna, ben):
    """What both benches have after both edits; None is a file that is not there."""
    kind = classify(rel)
    got = merge_file(rel, *(None if d is None else dump(kind, d) for d in (base, anna, ben)),
                     (side("Anna"), side("Ben", T0 + 60)))
    return read(got.data)[0]


def changed(doc, *edits):
    doc = json.loads(json.dumps(doc))           # as from a file: nothing in it twice
    for edit in edits:
        edit(doc)
    return doc


def nth(rel, doc, field, wanted):
    """The entry of ``field``, and which of its alternatives is the ``wanted`` one."""
    entry = questions(rel, doc)[field]
    for n, (claim, _can) in enumerate(A.possible(classify(rel).schema, doc, entry)):
        if claim.value is wanted or wanted not in (KEPT, MISSING) and claim.value == wanted:
            return entry, n
    raise AssertionError(f"{wanted} is no alternative of {entry}")


def decide(rel, doc, field, wanted, by=None):
    return A.answer(classify(rel).schema, doc, *nth(rel, doc, field, wanted), by or who_decides())


# --- a layout ----------------------------------------------------------------------------

def chart(n, title, **more):
    return {"id": f"chart-{n}", "kind": "chart", "title": title,
            "state": {"ylabel": "", "show_sigma": False, "sigma_k": 1.0}, **more}


GAUGE = {"id": "gauge-1", "kind": "gauge", "title": "Chamber", "state": {
    "min": 0.0, "max": 100.0, "step": 0.0, "decimals": 1, "zones": "", "marker": None}}
CURSOR = {"kind": "cursor", "id": "cur1", "input": f"{U1}/ch1",
          "state": {"mz": 28.0, "name": "N2", "mode": "peak", "width": 1.0}}
VIEW = {"id": "image-1", "kind": "image", "title": "Display", "state": {}}
READING = {"id": "det1", "name": "Pressure", "sink": "image-1", "roi": [0, 0, 1, 1], "vmin": None}
BOX = {"id": "group-1", "kind": "group", "title": "Vacuum", "state": {}}


def layout(**more):
    return {"version": 1, "devices": [], "layout": {
        "panels": [chart(1, "Pressure"), chart(2, "RGA"), GAUGE, VIEW, BOX],
        "detectors": [READING], "processors": [CURSOR],
        "routes": {f"{U1}/ch1": ["chart-1", "gauge-1", "procin/cur1"], f"{U1}/ch2": ["chart-1"],
                   "cur/cur1": ["chart-2"], "cv/det1": ["chart-2"]},
        "default_sink": "chart-1", **more}, "panel_order": {"chart-1": [f"{U1}/ch2", f"{U1}/ch1"]}}


def panel(doc, pid):
    return next((p for p in doc["layout"]["panels"] if p["id"] == pid), None)


def sets(pid, **what):
    def edit(doc):
        p = panel(doc, pid)
        p.update({k: v for k, v in what.items() if k in ("title", "group")})
        p["state"].update({k: v for k, v in what.items() if k not in ("title", "group")})
    return edit


def shows(pid, source):
    """The gauge ``pid`` gets another channel."""
    def edit(doc):
        routes = doc["layout"]["routes"]
        for k in list(routes):
            routes[k] = [s for s in routes[k] if s != pid]
        routes.setdefault(source, []).append(pid)
        doc["layout"]["routes"] = {k: v for k, v in routes.items() if v}
    return edit


def without(pid):
    """A person deletes an item, as the app does it."""
    def edit(doc):
        lay = doc["layout"]
        for what in ("panels", "detectors", "processors"):
            lay[what] = [i for i in lay[what] if i["id"] != pid and i.get("sink") != pid]
        lay["routes"] = {k: left for k, v in lay["routes"].items()
                         if (left := [s for s in v if s not in (pid, f"procin/{pid}")])
                         and k.partition("/")[2] != pid}
    return edit


def source_of(doc, sink):
    return [k for k, v in doc["layout"]["routes"].items() if sink in v]


TITLE = "layout/panels[chart-1]/title"


def two_titles():
    return asked(LAYOUT, layout(), changed(layout(), sets("chart-1", title="Chamber")),
                 changed(layout(), sets("chart-1", title="P main")))


@pytest.mark.parametrize("wanted", ["Chamber", "P main"])
def test_the_chosen_value_counts_and_the_question_is_closed(wanted):
    before = two_titles()
    after = decide(LAYOUT, before, TITLE, wanted)
    assert panel(after, "chart-1")["title"] == wanted and not questions(LAYOUT, after)
    assert panel(before, "chart-1")["title"] == "P main" and questions(LAYOUT, before), \
        "nothing that was given is changed"
    # the trace: one value, and who decided
    assert after[CONFLICTS] == [{
        "field": TITLE, "label": 'Chart "Pressure" > title', "base": "Pressure",
        "in_force": wanted, "values": [{"value": wanted, "by": "Cleo", "bench": "Cleo-PC",
                                        "at": "2026-12-31T07:03:20Z", "commit": ""}]}]
    kind = classify(LAYOUT)
    was, now = dump(kind, before), dump(kind, after)
    got = merge_file(LAYOUT, was, was, now, (side("Ben"), side("Cleo", T0 + 600)))
    assert got.data == now


def test_an_answer_counts_as_later_than_what_it_was_decided_on():
    """The clock of the bench that decides is an hour slow."""
    after = decide(LAYOUT, two_titles(), TITLE, "Chamber", who_decides(at=T0 - 3600))
    assert after[CONFLICTS][0]["values"][0]["at"] == "2026-12-31T06:54:21Z"


@pytest.mark.parametrize("anna, ben", [("Chamber", "P main"), ("P main", "Chamber")])
def test_two_people_who_choose_differently_are_asked_about_it(anna, ben):
    """And nobody's answer is lost, whichever of them is there first."""
    before, kind = two_titles(), classify(LAYOUT)
    a = decide(LAYOUT, before, TITLE, anna, who_decides("Anna", T0 + 600))
    b = decide(LAYOUT, before, TITLE, ben, who_decides("Ben", T0 + 640))
    sides = side("Anna", T0 + 600), side("Ben", T0 + 640)
    got = [merge3(kind.schema, before, *docs, by).value
           for docs, by in (((a, b), sides), ((b, a), sides[::-1]))]
    assert dump(kind, got[0]) == dump(kind, got[1])
    found = questions(LAYOUT, got[0])[TITLE]
    assert [(v["value"], v["by"]) for v in found["values"]] == [(anna, "Anna"), (ben, "Ben")]
    assert panel(got[0], "chart-1")["title"] == ben, "the later answer"
    same = decide(LAYOUT, before, TITLE, anna, who_decides("Ben", T0 + 640))
    assert not questions(LAYOUT, merge3(kind.schema, before, a, same, sides).value)


def test_an_answered_question_is_none_for_whoever_goes_on_from_there():
    """A record with the answer in it is the base of a PC, and the next record does not have
    the answer any more. Nobody has decided anything with that: what is typed now is an edit
    of the value that counts, and no second answer."""
    kind, before = classify(LAYOUT), two_titles()
    answered = decide(LAYOUT, before, TITLE, "Chamber")
    plain = {k: v for k, v in answered.items() if k != CONFLICTS}
    typed = changed(plain, sets("chart-1", title="Mine"))
    sides = side("Anna", T0 + 900), side("Ben", T0 + 1000)
    for docs in ((typed, plain), (plain, typed), (typed, answered)):
        got = merge3(kind.schema, answered, *docs, sides).value
        assert panel(got, "chart-1")["title"] == "Mine" and not questions(LAYOUT, got)
    # the same with a deletion that was decided
    kept = decide(LAYOUT, asked(LAYOUT, layout(), changed(layout(), without("chart-1")),
                                changed(layout(), sets("chart-1", title="P main"))),
                  "layout/panels[chart-1]", KEPT)
    plain = {k: v for k, v in kept.items() if k != CONFLICTS}
    gone = changed(plain, without("chart-1"))
    got = merge3(kind.schema, kept, plain, gone, sides).value
    assert not questions(LAYOUT, got) and "chart-1" not in {
        p["id"] for p in got["layout"]["panels"]}


@pytest.mark.parametrize("trace", [True, False], ids=["just now", "a while ago"])
@pytest.mark.parametrize("answers", ["Anna", "Ben"])
def test_a_gauge_that_was_kept_is_not_taken_for_another_of_its_number(answers, trace):
    """Somebody deletes a gauge. One PC had changed it and has answered that it stays; the
    other goes on changing it and is asked about it only now. The record does not have it,
    but that makes it no new gauge on either of them, and never two. Not either when the trace of
    the answer has gone with the next save, and when the other's is a record, whose writer
    nobody knows."""
    kind, gone = classify(LAYOUT), changed(layout(), without("gauge-1"))
    edits = {"Anna": [sets("gauge-1", title="Load lock"), shows("gauge-1", f"{U1}/ch2")],
             "Ben": [sets("gauge-1", title="Door")]}
    docs = {who: asked(LAYOUT, layout(), gone, changed(layout(), *what))
            for who, what in edits.items()}
    docs[answers] = decide(LAYOUT, docs[answers], "layout/panels[gauge-1]", KEPT)
    by = {"Anna": side("Anna", T0 + 900), "Ben": side("Ben", T0 + 1000)}
    if not trace:
        del docs[answers][CONFLICTS]
        other = "Ben" if answers == "Anna" else "Anna"
        by[other] = dataclasses.replace(by[other], version=None, record=True)
    for first, then in (("Anna", "Ben"), ("Ben", "Anna")):
        got = merge3(kind.schema, gone, docs[first], docs[then], (by[first], by[then])).value
        assert {p["id"] for p in got["layout"]["panels"]} == {
            p["id"] for p in layout()["layout"]["panels"]}
        assert len(source_of(got, "gauge-1")) == 1


def test_only_the_question_that_was_seen_is_answered():
    before = two_titles()
    entry, n = nth(LAYOUT, before, TITLE, "Chamber")
    schema = classify(LAYOUT).schema
    for doc in (decide(LAYOUT, before, TITLE, "Chamber"),               # decided
                changed(before, sets("chart-1", title="Mine")),         # edited
                changed(before, without("chart-1")),                    # not there any more
                changed(before, lambda d: d[CONFLICTS][0]["values"].append(     # a value more
                    {"value": "P 3", "by": "Dora", "bench": "", "at": "", "commit": ""}))):
        with pytest.raises(A.NotHere):
            A.answer(schema, doc, entry, n, who_decides())
    for odd in (-1, 2):
        with pytest.raises(A.NotHere):
            A.answer(schema, before, entry, odd, who_decides())


def test_a_slider_keeps_its_output_under_the_other_range():
    slider = {"id": "slider-1", "kind": "slider", "title": "Setpoint", "state": {
        "pos": 400, "min": 0.0, "max": 10.0, "step": 0.01, "unit": "V"}}
    base = layout(panels=[slider])
    before = asked(LAYOUT, base,
                   changed(base, sets("slider-1", max=5.0, step=0.005, pos=800)),
                   changed(base, sets("slider-1", max=20.0, step=0.02, pos=200)))
    state = panel(before, "slider-1")["state"]
    assert state["pos"] * state["step"] == 4.0
    field = "layout/panels[slider-1]/state/min+max+step+unit"
    after = decide(LAYOUT, before, field, {"min": 0.0, "max": 5.0, "step": 0.005, "unit": "V"})
    state = panel(after, "slider-1")["state"]
    assert state == {"pos": 800, "min": 0.0, "max": 5.0, "step": 0.005, "unit": "V"}
    # and where the other range does not reach so far, its end
    far = changed(before, sets("slider-1", pos=900))
    state = panel(decide(LAYOUT, far, field, {"min": 0.0, "max": 5.0, "step": 0.005, "unit": "V"}),
                  "slider-1")["state"]
    assert state["pos"] == 1000


def test_the_channel_of_a_gauge():
    before = asked(LAYOUT, layout(), changed(layout(), shows("gauge-1", f"{U1}/ch2")),
                   changed(layout(), shows("gauge-1", f"{U2}/ch9")))
    field = "layout/routes[~>gauge-1]"
    after = decide(LAYOUT, before, field, f"{U1}/ch2")
    assert source_of(after, "gauge-1") == [f"{U1}/ch2"] and not questions(LAYOUT, after)
    assert after["layout"]["routes"][f"{U1}/ch1"] == before["layout"]["routes"][f"{U1}/ch1"]
    assert f"{U2}/ch9" not in after["layout"]["routes"], "an empty entry"


def test_a_channel_that_is_not_there_any_more_cannot_be_chosen():
    """The trend cursor that the gauge showed on one bench was deleted since."""
    before = asked(LAYOUT, layout(), changed(layout(), shows("gauge-1", "cur/cur1")),
                   changed(layout(), shows("gauge-1", f"{U2}/ch9")))
    field, schema = "layout/routes[~>gauge-1]", classify(LAYOUT).schema
    entry, n = nth(LAYOUT, before, field, "cur/cur1")
    assert [can for _, can in A.possible(schema, before, entry)] == [True, True]
    later = changed(before, without("cur1"))
    assert [(c.value, can) for c, can in A.possible(schema, later, entry)] == [
        ("cur/cur1", False), (f"{U2}/ch9", True)]
    with pytest.raises(A.NotHere):
        A.answer(schema, later, entry, n, who_decides())


def chart_or_not():
    """One bench has deleted a chart, the other one has given it a title."""
    return asked(LAYOUT, layout(), changed(layout(), without("chart-1")),
                 changed(layout(), sets("chart-1", title="P main")))


def test_an_item_is_kept_or_deleted():
    before, place = chart_or_not(), "layout/panels[chart-1]"
    kept = decide(LAYOUT, before, place, KEPT)
    assert body(kept) == body(before) and not questions(LAYOUT, kept)
    gone = decide(LAYOUT, before, place, MISSING)
    assert panel(gone, "chart-1") is None and "chart-1" not in json.dumps(gone)
    assert gone["layout"]["default_sink"] is None and CONFLICTS not in gone
    assert gone["layout"]["routes"][f"{U1}/ch1"] == ["gauge-1", "procin/cur1"]
    assert f"{U1}/ch2" not in gone["layout"]["routes"]
    assert gone["layout"]["panels"] == [p for p in before["layout"]["panels"]
                                        if p["id"] != "chart-1"]


def test_what_cannot_be_without_the_item_goes_along():
    """A camera view has a reading, and that one is shown in a chart."""
    before = asked(LAYOUT, layout(), changed(layout(), without("image-1")),
                   changed(layout(), sets("image-1", title="Gauge head")))
    gone = decide(LAYOUT, before, "layout/panels[image-1]", MISSING)
    assert gone["layout"]["detectors"] == [] and "cv/det1" not in gone["layout"]["routes"]
    assert gone["layout"]["routes"]["cur/cur1"] == ["chart-2"]


def test_a_box_that_is_deleted_leaves_its_charts():
    base = changed(layout(), sets("chart-1", group="group-1"))
    before = asked(LAYOUT, base, changed(base, sets("group-1", title="Pumps")), changed(
        base, lambda d: d["layout"].update(panels=[
            {k: v for k, v in p.items() if k != "group"} for p in d["layout"]["panels"]
            if p["id"] != "group-1"])))
    assert panel(before, "chart-1")["group"] == "group-1"
    gone = decide(LAYOUT, before, "layout/panels[group-1]", MISSING)
    assert "group" not in panel(gone, "chart-1") and panel(gone, "group-1") is None


def test_a_question_about_a_part_goes_with_the_item_and_does_not_decide_about_it():
    base = layout()
    anna = changed(base, sets("chart-1", title="Chamber"), sets("gauge-1", title="G 1"))
    before = asked(LAYOUT, base, anna, changed(base, sets("chart-1", title="P main")))
    # a third bench had deleted the chart
    schema = classify(LAYOUT).schema
    third = merge3(schema, base, before, changed(base, without("chart-1")),
                   (side("Ben", T0 + 60), side("Cleo", T0 + 90))).value
    place = "layout/panels[chart-1]"
    assert set(questions(LAYOUT, third)) == {place, TITLE}
    titled = decide(LAYOUT, third, TITLE, "Chamber")
    assert panel(titled, "chart-1")["title"] == "Chamber"
    assert set(questions(LAYOUT, titled)) == {place}, "whether the chart stays is still asked"
    entry, n = nth(LAYOUT, third, place, MISSING)
    gone = A.answer(schema, titled, entry, n, who_decides())        # (asked before the title)
    assert panel(gone, "chart-1") is None
    assert CONFLICTS not in decide(LAYOUT, third, place, MISSING)
    assert set(questions(LAYOUT, decide(LAYOUT, third, place, KEPT))) == {TITLE}


def test_an_alternative_that_names_a_deleted_item_goes_with_it():
    """The gauge shows the cursor, or a channel. Then the cursor is deleted."""
    base = layout()
    before = asked(LAYOUT, base,
                   changed(base, shows("gauge-1", f"{U2}/ch9"), without("cur1")),
                   changed(base, shows("gauge-1", "cur/cur1")))
    field = "layout/routes[~>gauge-1]"
    assert set(questions(LAYOUT, before)) == {field, "layout/processors[cur1]"}
    assert source_of(before, "gauge-1") == ["cur/cur1"]
    gone = decide(LAYOUT, before, "layout/processors[cur1]", MISSING)
    assert gone["layout"]["processors"] == []
    assert source_of(gone, "gauge-1") == [f"{U2}/ch9"], "the other alternative is not lost"
    assert not questions(LAYOUT, gone)


def test_a_whole_layout():
    before = asked(LAYOUT, layout(), None, changed(layout(), sets("chart-1", title="P main")))
    kept = decide(LAYOUT, before, "", KEPT)
    assert body(kept) == body(before) and not questions(LAYOUT, kept)
    assert "in_force" not in kept[CONFLICTS][0], "that would be the file in the file"
    with pytest.raises(A.NotHere):          # a file is deleted by whoever has the folder
        decide(LAYOUT, before, "", MISSING)


def test_keep_all_as_they_are():
    base = layout()
    before = asked(LAYOUT, base,
                   changed(base, sets("chart-1", title="A 1"), sets("chart-2", title="A 2"),
                           without("gauge-1")),
                   changed(base, sets("chart-1", title="B 1"), sets("chart-2", title="B 2"),
                           sets("gauge-1", max=10.0)))
    schema, found = classify(LAYOUT).schema, [*questions(LAYOUT, before).values()]
    assert len(found) == 3
    after = A.keep(schema, before, found, who_decides())
    assert body(after) == body(before) and not questions(LAYOUT, after)
    one_by_one = before
    for e in found:
        newest = len(A.possible(schema, one_by_one, e)) - 1
        kept = nth(LAYOUT, before, e["field"], KEPT)[1] if e["field"].endswith("]") else newest
        one_by_one = A.answer(schema, one_by_one, e, kept, who_decides())
    assert after == one_by_one
    assert A.keep(schema, before, found[:1], who_decides()) != after
    with pytest.raises(A.NotHere):
        A.keep(schema, after, found[:1], who_decides())


def rich_items():
    layout = json.loads(Path(LAYOUTS, "1.4.6-base.json").read_bytes())["layout"]
    return [(what, item["id"]) for what in ("panels", "detectors", "processors")
            for item in layout[what]]


@pytest.mark.parametrize("what, item_id", rich_items())
def test_every_item_of_a_rich_layout_can_be_deleted(what, item_id):
    """A layout with every kind of panel (tests/data/sharedstate): nothing names the item
    afterwards, and whatever else is gone had to go with it."""
    def drop(doc):
        doc["layout"][what] = [i for i in doc["layout"][what] if i["id"] != item_id]

    def edit(doc):
        next(i for i in doc["layout"][what] if i["id"] == item_id).update(new="something")
    schema, base = classify(LAYOUT).schema, json.loads(Path(LAYOUTS, "1.4.6-base.json").read_bytes())
    before = asked(LAYOUT, base, changed(base, drop), changed(base, edit))
    after = decide(LAYOUT, before, f"layout/{what}[{item_id}]", MISSING)
    assert not questions(LAYOUT, after)
    gone = gone_items(schema, before, after)
    assert sum(map(len, gone.values())) == 1 + sum(
        i["sink"] == item_id for i in base["layout"]["detectors"])
    named = follow(schema, after, {s: dict.fromkeys(ids, "GONE") for s, ids in gone.items()})
    for key in ("arrangement", "dock", "panel_order"):          # (the app passes over it)
        named.pop(key, None)
    assert "GONE" not in json.dumps(named)


# --- a place this version does not know ---------------------------------------------------

def test_a_question_of_a_later_version_is_left_to_it():
    def entry(field, **more):
        return {"field": field, "label": "Chart > zoom", "in_force": {"a": 1, "b": 1}, **more,
                "values": [{"value": {"a": n, "b": n}, "by": "Dora", "bench": "D-PC",
                            "at": f"2027-03-01T10:00:0{n}Z", "commit": ""} for n in (0, 1)]}
    schema, doc = classify(LAYOUT).schema, layout()
    for field in ("layout/panels[chart-1]/title/first", "layout/panels[chart-1]/state/a+b",
                  "layout/panels/first", "layout[x]", "layout/panels[~>chart-1]",
                  "layout/panels[~=0123456789]"):
        assert [can for _, can in A.possible(schema, doc, entry(field))] == [False, False], field
        for n in (0, 1):
            with pytest.raises(A.NotHere):
                A.answer(schema, {**doc, CONFLICTS: [entry(field)]}, entry(field), n, who_decides())
    # It stays when another one is answered.
    before = two_titles()
    before[CONFLICTS].append(entry("layout/panels[chart-2]/title/first"))
    before[CONFLICTS].append({"rule": "one-of-a-kind", "files": ["a"], "label": "?"})
    after = decide(LAYOUT, before, TITLE, "Chamber")
    assert [e.get("field") for e in after[CONFLICTS]] == [
        TITLE, "layout/panels[chart-2]/title/first", None]


# --- choosing again -------------------------------------------------------------------------

def again(rel, doc, entry, wanted, was, at=T0 + 660):
    schema = classify(rel).schema
    values = [c.value for c, _ in A.possible(schema, doc, entry)]
    n = next(i for i, v in enumerate(values) if v is wanted or wanted not in (KEPT, MISSING)
             and v == wanted)
    return A.answer_again(schema, doc, entry, n, who_decides(at=at), was)


@pytest.mark.parametrize("first, then", [("Chamber", "P main"), ("P main", "Chamber")])
def test_choosing_again_is_a_later_answer(first, then):
    before, kind = two_titles(), classify(LAYOUT)
    entry, n = nth(LAYOUT, before, TITLE, first)
    once = A.answer(kind.schema, before, entry, n, who_decides())
    beside = changed(once, sets("chart-2", title="RGA 2"))          # somebody's edit since
    twice = again(LAYOUT, beside, entry, then, n, at=T0)            # (and a clock that is slow)
    assert panel(twice, "chart-1")["title"] == then
    assert panel(twice, "chart-2")["title"] == "RGA 2"
    assert not questions(LAYOUT, twice)
    assert twice[CONFLICTS][0]["values"][0]["at"] == "2026-12-31T07:03:21Z", "after the first"
    # The others: one that has the first choice, one that only has the question, with an
    # edit of its own beside it.
    for had in (once, before):
        mine = changed(had, sets("gauge-1", title="G"))
        got = merge3(kind.schema, had, mine, twice, (side("Ben", T0 + 900), side("Cleo", T0 + 700)))
        assert panel(got.value, "chart-1")["title"] == then and not got.conflicts


def test_choosing_again_never_overwrites_what_somebody_did_since():
    before = two_titles()
    entry, n = nth(LAYOUT, before, TITLE, "Chamber")
    once = A.answer(classify(LAYOUT).schema, before, entry, n, who_decides())
    for now in (changed(once, sets("chart-1", title="Mine")), changed(once, without("chart-1"))):
        with pytest.raises(A.NotHere):
            again(LAYOUT, now, entry, "P main", n)
    # somebody chose differently at the same time, and it is asked again
    other = decide(LAYOUT, before, TITLE, "P main", who_decides("Ben", T0 + 640))
    asks = merge3(classify(LAYOUT).schema, before, once, other,
                  (side("Cleo", T0 + 600), side("Ben", T0 + 640))).value
    assert questions(LAYOUT, asks)
    with pytest.raises(A.NotHere):
        again(LAYOUT, asks, entry, "P main", n)
    with pytest.raises(A.NotHere):                  # it says that already
        again(LAYOUT, once, entry, "Chamber", n)
    # …also when it is another one of the values that were asked about
    with pytest.raises(A.NotHere):
        again(LAYOUT, changed(once, sets("chart-1", title="P main")), entry, "Chamber", n)


def test_after_keep_it_can_be_deleted_and_not_the_other_way_round():
    before, place = chart_or_not(), "layout/panels[chart-1]"
    entry, n = nth(LAYOUT, before, place, KEPT)
    kept = decide(LAYOUT, before, place, KEPT)
    gone = again(LAYOUT, kept, entry, MISSING, n)
    assert panel(gone, "chart-1") is None and "chart-1" not in json.dumps(gone["layout"])
    with pytest.raises(A.NotHere):
        again(LAYOUT, changed(kept, sets("chart-1", title="Edited since")), entry, MISSING, n)
    with pytest.raises(A.NotHere):
        again(LAYOUT, decide(LAYOUT, before, place, MISSING), entry, KEPT, 1 - n)


# --- the other files -----------------------------------------------------------------------

PROJECT = {"ferrodac_project": 1, "id": "p1", "name": "P", "description": "", "version": 4,
           "favorites": {"windows": [{"name": "Bake", "t0": 1.0, "t1": 2.0}]},
           "span": {"t0": 1.0, "t1": 5.0}}
NAMES = {"names": {f"{U1}/ch1": "Ion"}}
PROCEDURES = {"version": 1, "instances": [{
    "id": "i1", "name": "Pump-down", "template": "", "file": "pumpdown.py",
    "params": {"limit": 1e-6}, "watch": "campaign", "heading": "", "doc": "",
    "bindings": {"p": f"{U1}/ch1"}}]}


def limit(value):
    return changed(PROCEDURES, lambda d: d["instances"][0]["params"].update(limit=value))


@pytest.mark.parametrize("rel, base, anna, ben, field, wanted, result", [
    ("project.json", PROJECT, {**PROJECT, "name": "P 1"}, {**PROJECT, "name": "P 2"},
     "name", "P 1", lambda d: d["name"] == "P 1"),
    ("project.json", PROJECT, {**PROJECT, "span": {"t0": 1.0, "t1": 7.0}},
     {**PROJECT, "span": {"t0": 1.0, "t1": 9.0}},
     "span", {"t0": 1.0, "t1": 7.0}, lambda d: d["span"] == {"t0": 1.0, "t1": 7.0}),
    ("project.json", PROJECT, {**PROJECT, "favorites": {"windows": []}},
     {**PROJECT, "favorites": {"windows": [{"name": "Bake", "t0": 1.0, "t1": 3.0}]}},
     "favorites/windows[Bake]", MISSING, lambda d: d["favorites"]["windows"] == []),
    ("sources.json", {"sources": [{"key": f"{U1}/ch1"}, {"key": f"{U1}/ch2"}]}, {"sources": []},
     {"sources": [{"key": f"{U1}/ch{n}"} for n in (1, 2, 3)]},
     "sources", [], lambda d: d["sources"] == []),          # "all channels" against a list
    ("source_names.json", NAMES, {"names": {f"{U1}/ch1": "Ion gauge"}},
     {"names": {f"{U1}/ch1": "IG 1"}}, f"names[{U1}/ch1]", "Ion gauge",
     lambda d: d["names"] == {f"{U1}/ch1": "Ion gauge"}),
    ("source_names.json", NAMES, {"names": {}}, {"names": {f"{U1}/ch1": "IG 1"}},
     f"names[{U1}/ch1]", MISSING, lambda d: d["names"] == {}),
    ("procedures/instances.json", PROCEDURES, limit(5e-7), limit(1e-7),
     "instances[i1]/params", {"limit": 5e-7},
     lambda d: d["instances"][0]["params"] == {"limit": 5e-7}),
    ("procedures/instances.json", PROCEDURES, {"version": 1, "instances": []}, limit(1e-7),
     "instances[i1]", MISSING, lambda d: d["instances"] == []),
    ("procedures/instances.json", PROCEDURES, {"version": 1, "instances": []}, limit(1e-7),
     "instances[i1]", limit(1e-7)["instances"][0], lambda d: d == limit(1e-7)),
])
def test_every_kind_of_file(rel, base, anna, ben, field, wanted, result):
    before, kind = asked(rel, base, anna, ben), classify(rel)
    after = decide(rel, before, field, wanted)
    assert result(body(after)) and field not in questions(rel, after)
    # a bench that has the question, and has written something else since
    got = merge3(kind.schema, before, {**before, "new": 1}, after,
                 (side("Ben", T0 + 700), side("Cleo", T0 + 600))).value
    assert got.pop("new") == 1 and result(body(got)) and field not in questions(rel, got)


def test_a_procedure_whose_deletion_counts_can_be_had_back_and_deleted_again():
    rel = "procedures/instances.json"
    before = asked(rel, PROCEDURES, {"version": 1, "instances": []}, limit(1e-7))
    there = limit(1e-7)["instances"][0]
    assert before["instances"] == []
    entry, n = nth(rel, before, "instances[i1]", MISSING)
    deleted = decide(rel, before, "instances[i1]", MISSING)
    back = again(rel, deleted, entry, there, n)
    assert back["instances"] == [there] and not questions(rel, back)
    assert again(rel, back, entry, MISSING, 1 - n, at=T0 + 700)["instances"] == []


# --- any schema ------------------------------------------------------------------------------

def test_any_answer_closes_its_question_and_touches_nothing_else():
    """Random schemas, documents and edits (sharedstate_random.py)."""
    told = 0
    for seed in range(250):
        rng = random.Random(seed)
        spec = random_spec(rng)
        base = Writer(rng, "b").make(spec)
        ours, theirs = (Writer(rng, w).edited(spec, base, .4) for w in "on")
        schema = kind_of(spec).schema
        before = merge3(schema, base, ours, theirs, (side("Anna"), side("Ben", T0 + 60))).value
        found = open_conflicts(schema, before)
        text = json.dumps(before)
        for entry in found:
            field = entry["field"]
            at = A.place(schema, before, field)
            for n, (claim, can) in enumerate(A.possible(schema, before, entry)):
                assert can, (seed, field)
                after = A.answer(schema, before, entry, n, who_decides())
                told += 1
                left = [e["field"] for e in open_conflicts(schema, after)]
                assert left == [e["field"] for e in found if e["field"] != field and (
                    claim.value is KEPT or claim.key == A.in_use(A.mark_of(entry)).key
                    or field not in above(e["field"]))], (seed, field)
                now = A.place(schema, after, field).values[0]
                assert now == (at.values[0] if claim.value is KEPT else claim.value) \
                    or now is claim.value, (seed, field)
                # what somebody has who did nothing since becomes the answer, to the byte
                for docs, by in (((after, before), ("Cleo", "Ben")), ((before, after), ("Ben", "Cleo"))):
                    got = merge3(schema, before, *docs, tuple(side(w, T0 + 600) for w in by))
                    assert got.value == after
                # everything but this place is as it was
                rest = [sorted(map(str, _leaves(A._put(A.place(schema, d, field), MISSING))))
                        for d in ((before, after) if field else ())]
                assert not rest or rest[0] == rest[1], (seed, field)
        if found:
            kept = A.keep(schema, before, found, who_decides())
            assert body(kept) == body(before) and not open_conflicts(schema, kept), seed
            assert len(entries(kept)) >= 1
        assert json.dumps(before) == text, "nothing that was given is changed"
    assert told > 200, "or there was nothing to answer"


def _leaves(value, path=()):
    """Every value with where it stands; the order of things is not looked at."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, (*path, k))
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(v, (*path, v.get("id", "") if isinstance(v, dict) else ""))
    else:
        yield path, value
