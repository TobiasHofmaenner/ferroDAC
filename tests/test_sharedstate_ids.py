"""What becomes of an item whose id two benches made (``core/sharedstate/ids.py``), once
the first merge is over: the benches go on, each with the ids it has, and merge again.

test_sharedstate_schemas.py has the first merge. The layouts here are real ones, and
``merged`` does every merge both ways round.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from sharedstate_files import (
    ANNA,
    BOB,
    GAUGE,
    PATH,
    RGA,
    asked,
    bytes_of,
    cursor,
    items,
    layout,
    merged,
    panel,
)

from ferrodac.core import sharedstate
from ferrodac.core.sharedstate import Change, Side, merge_file

CH1, CH2, CH3, CH4 = (f"{GAUGE}/ch{n}" for n in (1, 2, 3, 4))
SPECTRUM = RGA + "/spectrum"
LAYOUT = sharedstate.classify(PATH).schema
NOON = 1_765_800_000


def commit(minute, who, before, after):
    return Change(NOON + 60 * minute, f"c{minute:03}", who, f"{who}-pc",
                  before=before, after=after)


def side(*changes, told=True):
    """What the changes make a side; ``told`` False: without saying so."""
    last = max(changes, key=lambda c: c.at)
    return Side(last.at, last.ref, last.by, last.bench, "1.5.0",
                changes=changes if told else ())


def edited(doc, change):
    doc = json.loads(json.dumps(doc))
    change(doc["layout"])
    return doc


def titled(doc, what="panels"):
    """{title: id}"""
    return {p.get("title", p.get("name")): p["id"] for p in doc["layout"][what]}


def fed(doc, item_id):
    return {source for source, sinks in doc["layout"]["routes"].items() if item_id in sinks}


FIRST = panel("chart", 1, "Pressure", {"ylabel": "p"})
START = layout(FIRST, routes={CH1: ["chart-1"]})
BOBS = layout(FIRST, panel("chart", 2, "Water", {"ylabel": ""}),
              routes={CH1: ["chart-1"], CH2: ["chart-2"]})
ANNAS = layout(FIRST, panel("chart", 2, "Chart", {"ylabel": ""}),
               routes={CH1: ["chart-1"], CH3: ["chart-2"]})
BOB_1, ANNA_1 = commit(1, "Bob", START, BOBS), commit(2, "Anna", START, ANNAS)


# --- whoever made it goes on calling it chart-2 ---------------------------------------------------

def retitle(at):
    at["panels"][1]["title"] = "Nitrogen"


def relabel(at):
    at["panels"][1]["state"]["ylabel"] = "N2 / mbar"


def add_a_channel(at):
    at["routes"][CH4] = ["chart-2"]


@pytest.mark.parametrize("told", [True, False], ids=["with changes", "without"])
@pytest.mark.parametrize("change", [retitle, relabel, add_a_channel])
def test_what_somebody_does_to_the_own_chart_stays_with_it(change, told):
    """Bob was first, so his merge gave Anna's chart another id. She has not seen that,
    and works on, with a chart-2 that is not the one in his file."""
    first = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    hers = titled(first)["Chart"]
    assert titled(first)["Water"] == "chart-2" != hers
    now = edited(ANNAS, change)
    got = merged(ANNAS, now, first,
                 (side(commit(9, "Anna", ANNAS, now), told=told), side(BOB_1, told=told)))
    assert items(got)["chart-2"] == items(BOBS)["chart-2"] and fed(got, "chart-2") == {CH2}
    assert items(got)[hers] == items(now)["chart-2"] | {"id": hers}
    assert fed(got, hers) == fed(now, "chart-2")
    assert len(got["layout"]["panels"]) == 3 and not asked(got)


def test_whoever_removes_the_own_chart_does_not_remove_the_other():
    first = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    got = merged(ANNAS, START, first, (side(commit(9, "Anna", ANNAS, START)), side(BOB_1)))
    assert titled(got) == {"Pressure": "chart-1", "Water": "chart-2"} and not asked(got)


def test_the_own_chart_is_found_when_somebody_else_had_changed_it():
    """The new id is made from what a chart says. Carol had Anna's and named it before
    Bob's merge, so it is not made from what Anna has."""
    carols = edited(ANNAS, retitle)
    carol = commit(3, "Carol", ANNAS, carols)
    first = merged(START, BOBS, carols, (side(BOB_1), side(ANNA_1, carol)))
    hers = titled(first)["Nitrogen"]
    now = edited(ANNAS, relabel)
    got = merged(ANNAS, now, first, (side(commit(9, "Anna", ANNAS, now)), side(carol, BOB_1)))
    assert titled(got) == {"Pressure": "chart-1", "Water": "chart-2", "Nitrogen": hers}
    assert items(got)[hers]["state"] == {"ylabel": "N2 / mbar"}


def test_the_own_chart_is_found_after_a_push_that_was_refused():
    """Bob merges with what Anna pushed. Carol, who names Anna's chart, is faster, so he
    has to merge once more, and in his file it has its id from before that."""
    carols = edited(ANNAS, retitle)
    carol = commit(3, "Carol", ANNAS, carols)
    refused = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    hers = titled(refused)["Chart"]
    second = merged(ANNAS, refused, carols, (side(BOB_1), side(carol)))
    assert titled(second) == {"Pressure": "chart-1", "Water": "chart-2", "Nitrogen": hers}
    # and Anna, who had Carol's
    now = edited(carols, relabel)
    got = merged(carols, now, second, (side(commit(9, "Anna", carols, now)), side(BOB_1)))
    assert titled(got) == titled(second)
    assert items(got)[hers]["state"] == {"ylabel": "N2 / mbar"}
    assert items(got)["chart-2"]["state"] == {"ylabel": ""}


def test_a_question_about_the_own_chart_names_who_changed_it():
    """The changes of Anna's side say chart-2, the question is about the new id."""
    first = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    hers = titled(first)["Chart"]
    carols = edited(first, lambda at: next(p for p in at["panels"] if p["id"] == hers).update(
        title="N2"))
    named = edited(ANNAS, retitle)
    now = edited(named, lambda at: at["panels"][0].update(title="Chamber"))
    got = merged(ANNAS, now, carols, (
        side(commit(7, "Anna", ANNAS, named), commit(9, "Dora", named, now)),
        side(BOB_1, commit(8, "Carol", first, carols))))
    entry, = got["_conflicts"]
    assert entry["field"] == f"layout/panels[{hers}]/title"
    assert [(v["value"], v["by"]) for v in entry["values"]] == [("Nitrogen", "Anna"),
                                                                 ("N2", "Carol")]
    assert titled(got) == {"Chamber": "chart-1", "Water": "chart-2", "N2": hers}


def test_a_number_that_was_free_again_is_not_the_chart_that_had_it():
    """Anna removes chart-2, and after a restart the next new one is a chart-2 again."""
    removed = START
    new = edited(START, lambda at: (at["panels"].append(panel("chart", 2, "Oil", {"ylabel": ""})),
                                    at["routes"].update({CH4: ["chart-2"]})))
    anna = side(commit(5, "Anna", BOBS, removed), commit(6, "Anna", removed, new))
    # Bob did not touch his chart: it goes, and only hers is there
    got = merged(BOBS, new, edited(BOBS, lambda at: at.update(note=1)),
                 (anna, side(commit(7, "Bob", BOBS, edited(BOBS, lambda at: at.update(note=1))))))
    assert titled(got) == {"Pressure": "chart-1", "Oil": "chart-2"} and not asked(got)
    assert fed(got, "chart-2") == {CH4}
    # he named it: then it stays, asking, beside hers
    named = edited(BOBS, retitle)
    got = merged(BOBS, new, named, (anna, side(commit(7, "Bob", BOBS, named))))
    his = titled(got)["Nitrogen"]
    assert titled(got)["Oil"] == "chart-2" != his
    assert fed(got, "chart-2") == {CH4} and fed(got, his) == {CH2}
    assert asked(got) == {'Chart "Water"': ["deleted", "kept"]}


def test_a_chart_that_stays_after_all_is_not_taken_for_another():
    """On Bob's other side somebody made a chart-2 as well (it got a new id), somebody
    deleted his, and somebody else had used it: so it stays, asking. That looks much like
    a number that was used again, but the chart-2 in that file is his."""
    first = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    hers = titled(first)["Chart"]
    carol = commit(3, "Carol", BOBS, START)
    without = merged(BOBS, START, first, (side(carol), side(ANNA_1)))
    assert titled(without) == {"Pressure": "chart-1", "Chart": hers}
    used, twice = (edited(d, lambda at: at["routes"].update({CH4: ["chart-2"]}))
                   for d in (first, edited(first, lambda at: at["panels"][1].update(
                       state={"ylabel": "sccm"}))))
    named = edited(BOBS, retitle)
    bob = side(commit(6, "Bob", BOBS, named))
    # once as the last one left it, once as it is after two edits that met
    for now, more in ((used, ()), (twice, (commit(5, "Dora", first, edited(
            first, lambda at: at["panels"][1].update(state={"ylabel": "sccm"}))),))):
        anna = commit(4, "Anna", first, used)
        pushed = merged(first, now, without, (side(anna, *more), side(carol)))
        assert asked(pushed) == {'Chart "Water"': ["deleted", "kept"]}
        got = merged(BOBS, named, pushed, (bob, side(ANNA_1, carol, anna, *more)))
        assert titled(got) == {"Pressure": "chart-1", "Nitrogen": "chart-2", "Chart": hers}
        assert fed(got, "chart-2") == {CH2, CH4}


# --- a third bench had deleted it ------------------------------------------------------------------

def gauge_on(channel):
    return layout(panel("gauge", 2, "Chamber"), routes={channel: ["gauge-2"]})


def water(mz, name):
    return layout(processors=[cursor(1, mz, name)], routes={SPECTRUM: ["procin/cur1"]})


@pytest.mark.parametrize("told", [True, False], ids=["with changes", "without"])
@pytest.mark.parametrize("base, annas, bobs, what, questions", [
    (gauge_on(CH1), gauge_on(CH2), gauge_on(CH3), "panels", 2),
    # (the mass, too: the base does not have it, so nothing says that only Anna changed it)
    (water(18.0, "Water"), water(17.0, "Water"), water(18.0, "H2O"), "processors", 3)],
    ids=["a gauge", "a trend cursor"])
def test_one_that_a_third_deleted_and_two_edited_is_still_one(base, annas, bobs, what,
                                                              questions, told):
    """Carol's deletion is pushed. Anna and Bob each merge with it, and Bob's push is
    refused: so he merges with Anna's merge, on a base that has no such item."""
    gone = layout()
    carol = side(commit(1, "Carol", base, gone), told=told)
    anna = side(commit(2, "Anna", base, annas), told=told)
    bob = side(commit(3, "Bob", base, bobs), told=told)
    pushed, refused = (merged(base, d, gone, (s, carol)) for d, s in ((annas, anna), (bobs, bob)))
    got = merged(gone, refused, pushed, (bob, anna))
    assert list(items(got, what)) == list(items(base, what))
    assert ["deleted", "kept"] in asked(got).values() and len(asked(got)) == questions
    # Anna said Keep before Bob came
    if told:
        keep = {k: v for k, v in pushed.items() if k != "_conflicts"}
        anna = dataclasses.replace(anna, changes=(
            *anna.changes, commit(4, "Anna", pushed, keep)))
        assert list(items(merged(gone, refused, keep, (bob, anna)), what)) == \
            list(items(base, what))


@pytest.mark.parametrize("told", [True, False], ids=["with changes", "without"])
def test_a_setting_put_back_to_its_default_is_not_lost_to_an_older_one(told):
    """As above. Nobody but Anna touched the axis: she made it logarithmic again, which is
    how the app makes it. The base that Bob merges on cannot say that it was not. So his
    file has the older value, and it must not win unasked."""
    base = layout(panel("spectrum", 1, "RGA", {"logy": False}))
    annas = layout(panel("spectrum", 1, "RGA", {"logy": True}))
    bobs = layout(panel("spectrum", 1, "Residual gas", {"logy": False}))
    carol, anna, bob = (side(commit(n, who, base, doc), told=told) for n, (who, doc) in
                        enumerate((("Carol", layout()), ("Anna", annas), ("Bob", bobs))))
    pushed, refused = (merged(base, d, layout(), (s, carol)) for d, s in ((annas, anna), (bobs, bob)))
    got = merged(layout(), refused, pushed, (bob, anna))
    assert asked(got) == {'Spectrum "RGA"': ["deleted", "kept"],
                          'Spectrum "RGA" > title': ["RGA", "Residual gas"],
                          'Spectrum "RGA" > logarithmic Y': [True, False]}


def test_a_chart_that_got_its_new_id_on_both_sides_is_not_an_older_one():
    """Both have the merge that gave it the id, and the changes know it as chart-2. That it
    was never added under this id does not mean that somebody deleted it."""
    first = merged(START, BOBS, ANNAS, (side(BOB_1), side(ANNA_1)))
    hers = titled(first)["Chart"]
    now = edited(first, lambda at: next(p for p in at["panels"] if p["id"] == hers)[
        "state"].update(ylabel="N2 / mbar"))
    noted = first | {"note": 1}
    got = merged(BOBS, now, noted, (side(ANNA_1, commit(9, "Anna", first, now)),
                                    side(ANNA_1, commit(10, "Bob", first, noted))))
    assert items(got)[hers]["state"]["ylabel"] == "N2 / mbar" and not asked(got)


# --- what goes, and what stays with it ----------------------------------------------------------

@pytest.mark.parametrize("item, sink, what, label", [
    (panel("gauge", 2, "Chamber"), "gauge-2", "panels", 'Gauge "Chamber"'),
    (cursor(1, 18.0, "Water"), "procin/cur1", "processors", 'Trend cursor "Water"')])
def test_an_item_whose_channel_is_asked_about_is_not_deleted_unasked(item, sink, what, label):
    """Anna and Bob gave it another channel, so the file asks which. Bob, who has not
    seen that, removes it: he does not know what he would remove."""
    def doc(channel, *those):
        return edited(layout(), lambda at: (at.update({what: [item, *those]}),
                                            at["routes"].update({channel: [sink]})))
    base, annas, bobs = doc(CH1), doc(CH2), doc(CH3)
    anna, bob = commit(1, "Anna", base, annas), commit(2, "Bob", base, bobs)
    question = merged(base, annas, bobs, (side(anna), side(bob)))
    assert list(asked(question).values()) == [[CH2, CH3]]
    got = merged(bobs, layout(), question, (side(commit(3, "Bob", bobs, layout())), side(anna)))
    assert list(items(got, what)) == [item["id"]]
    assert got["layout"]["routes"] == {CH3: [sink]}, "no route into nothing"
    assert asked(got)[label] == ["kept", "deleted"] and len(asked(got)) == 2


VIEW = panel("image", 1, "Camera")
READING = {"id": "det1", "name": "Display", "sink": "image-1", "roi": [1, 2, 3, 4]}


def camera(*sinks, detectors=(READING,), panels=(VIEW,)):
    return layout(*panels, panel("chart", 2, "P"), panel("chart", 3, "Q"), detectors=detectors,
                  routes={"cv/det1": [*sinks]} if sinks else {})


@pytest.mark.parametrize("used", [
    camera("chart-2", "chart-3"),
    camera("chart-2", detectors=[READING | {"name": "Pressure"}]),
    camera("chart-2", detectors=[READING, READING | {"id": "det2", "roi": [5, 6, 7, 8]}]),
], ids=["shown in one more chart", "renamed", "a second reading"])
def test_a_camera_view_stays_with_the_reading_on_it(used):
    """Without its view a reading stands in the file, and in the list of channels, and
    never reads again; and 1.4.x takes it along into the next layout."""
    gone = layout(panel("chart", 2, "P"), panel("chart", 3, "Q"))
    got = merged(camera("chart-2"), gone, used)
    assert asked(got) == {'Camera view "Camera"': ["deleted", "kept"]}, "one question"
    assert "image-1" in items(got) and items(got, "detectors") == items(used, "detectors")
    assert got["layout"]["routes"] == used["layout"]["routes"]
    # a reading nobody touched goes with the view
    got = merged(camera("chart-2"), gone, edited(camera("chart-2"), lambda at: at.update(note=1)))
    assert "image-1" not in items(got) and not got["layout"]["detectors"] and not asked(got)


def test_a_chart_that_is_kept_leaves_the_box_that_goes():
    """Every version would report a damaged layout: a panel in a box that is not there."""
    box, gauge = panel("group", 1, "Box"), panel("gauge", 2, "P", group="group-1")
    other = panel("chart", 3, "Q", group="group-1")
    base = layout(box, gauge, other, routes={CH1: ["gauge-2"]})
    got = merged(base, layout(), layout(box, gauge | {"title": "Foreline"}, other,
                                        routes={CH1: ["gauge-2"]}))
    assert got["layout"]["panels"] == [panel("gauge", 2, "Foreline")]
    assert asked(got) == {'Gauge "P"': ["deleted", "kept"]}
    # somebody who put it into the box used the box: that stays as well
    got = merged(layout(box, panel("gauge", 2, "P")), layout(), layout(box, gauge))
    assert items(got)["gauge-2"]["group"] == "group-1" and "group-1" in items(got)


def test_the_question_which_box_a_panel_is_in_outlasts_the_box():
    """Carol put the gauge into her box, Anna into another, or into none. Bob deletes a box
    and has seen nothing of this: he has not answered it."""
    boxes = [panel("group", n, f"Box {n}") for n in (1, 2, 3)]

    def doc(group, *without, title="Box 1"):
        said = {} if group is None else {"group": group}
        those = [boxes[0] | {"title": title}, *boxes[1:], panel("gauge", 4, "P", **said)]
        return layout(*(p for p in those if p["id"] not in without))
    start = doc("group-1")
    carol = side(commit(1, "Carol", start, doc("group-2")))
    # Anna's box is in force, and Bob deletes both that and the gauge
    in_hers = doc("group-3")
    question = merged(start, doc("group-2"), in_hers, (carol, side(commit(2, "Anna", start, in_hers))))
    without = doc("group-3", "group-3", "gauge-4")
    got = merged(in_hers, without, question, (side(commit(3, "Bob", in_hers, without)), carol))
    assert asked(got) == {'Gauge "P"': ["kept", "deleted"],
                          'Gauge "P" > group box': ["group-2", "group-3"]}
    assert "group-3" not in items(got) and sharedstate.open_conflicts(LAYOUT, got) == got["_conflicts"]
    # Anna's "none" is in force, and the box it was in stays because Bob changed it
    alone = doc(None)
    question = merged(start, doc("group-2"), alone, (carol, side(commit(2, "Anna", start, alone))))
    question["layout"]["panels"] = [p for p in question["layout"]["panels"] if p["id"] != "group-1"]
    retitled = doc("group-1", title="Pumps")
    got = merged(start, retitled, question, (side(commit(3, "Bob", start, retitled)), carol))
    assert asked(got)['Gauge "P" > group box'] == ["group-2", "deleted"]


# --- charts that look alike because the app named them ------------------------------------------

def trend(mz, name):
    """What the app makes of "show this mass": a cursor, a chart, a readout."""
    return layout(FIRST, panel("chart", 2, "Chart"), panel("numeric", 3, "7-seg display"),
                  processors=[cursor(1, mz, name)],
                  routes={CH1: ["chart-1"], SPECTRUM: ["procin/cur1"],
                          "cur/cur1": ["chart-2", "numeric-3"]})


def test_two_charts_of_two_masses_are_two_though_the_app_called_both_chart():
    """Both are "Chart", and what goes in is new as well: so all they say about it is a
    ``cur/cur1`` that is another cursor on each bench."""
    nitrogen, carbon = trend(28.0, "N2"), trend(44.0, "CO2")
    got = merged(START, nitrogen, carbon)
    source = {p["state"]["name"]: f"cur/{p['id']}" for p in got["layout"]["processors"]}
    routes = got["layout"]["routes"]
    assert len(source) == 2 and len(got["layout"]["panels"]) == 5 and not asked(got)
    assert routes[source["N2"]] == ["chart-2", "numeric-3"]
    assert not set(routes[source["CO2"]]) & {"chart-1", "chart-2", "numeric-3"}
    assert {i.partition("-")[0] for i in routes[source["CO2"]]} == {"chart", "numeric"}
    for doc, who in ((nitrogen, ANNA), (carbon, BOB)):
        assert merged(START, got, doc, (dataclasses.replace(BOB, at=NOON), who)) == got
    # the same mass, on both: one of each
    got = merged(START, nitrogen, trend(28.0, "N2"), )
    assert got == nitrogen


# --- whoever knows of other files that name the item --------------------------------------------

def test_a_merge_tells_what_has_another_id_now():
    raw = [bytes_of(d) for d in (START, BOBS, ANNAS)]
    got = merge_file(PATH, *raw, (side(BOB_1), side(ANNA_1)))
    hers = {"panel": {"chart-2": titled(json.loads(got.data))["Chart"]}}
    assert got.renamed == ({}, {}, hers)
    turned = merge_file(PATH, raw[0], raw[2], raw[1], (side(ANNA_1), side(BOB_1)))
    assert turned.renamed == ({}, hers, {}), "in the order they were given"
    # the next merge says it of Anna's, and of the base; also when it has nothing to do
    now = bytes_of(edited(ANNAS, retitle))
    later = side(commit(9, "Anna", ANNAS, edited(ANNAS, retitle)))
    assert merge_file(PATH, raw[2], now, got.data, (later, side(BOB_1))).renamed == \
        (hers, hers, {})
    assert merge_file(PATH, raw[2], raw[2], got.data, (later, side(BOB_1))).renamed == \
        (hers, hers, {})


PROCEDURES, NAMES, COLOURS = "procedures/instances.json", "source_names.json", "source_colors.json"
FILES = (PATH, NAMES, COLOURS, "sources.json", PROCEDURES)


def tree(readings, bound="", name="", **more):
    """A project with a camera, and a procedure that takes a reading."""
    entry = {"id": "p1", "name": "Vent", "template": "", "file": "vent.py", "params": {},
             "watch": "campaign", "heading": "", "doc": "",
             "bindings": {"pressure": bound} if bound else {}}
    docs = {PATH: layout(VIEW, detectors=readings), PROCEDURES: {"version": 1,
                                                                 "instances": [entry]},
            NAMES: {"names": {bound: name} if name else {}},
            COLOURS: {"colors": {bound: "#112233"} if name else {}},
            "sources.json": {"sources": [{"key": bound}] if bound else []}, **more}
    return {p: bytes_of(d, p) for p, d in docs.items()}


def sync(base, ours, theirs, sides):
    """What a sync has to do: first the layouts, then the rest with the new ids."""
    trees, renamed, out = [dict(t) for t in (base, ours, theirs)], ({}, {}, {}), {}
    paths = sorted(set().union(*trees), key=lambda p: not p.startswith("layouts/"))
    for p in paths:
        if not p.startswith("layouts/") and any(renamed):
            for t, names in zip(trees, renamed, strict=True):
                t.update(sharedstate.follow_ids(t, names))
            renamed = ({}, {}, {})
        got = merge_file(p, *(t.get(p) for t in trees), sides)
        out[p] = got.data
        for i, names in enumerate(got.renamed):
            if names:
                renamed[i][p] = names
    return out


ANNAS_READING = READING | {"name": "Pressure", "roi": [50, 50, 9, 9]}


def test_names_and_procedures_go_with_the_reading_they_mean():
    """Bob's reading of the pump was first. Anna's procedure must not get that one."""
    base, bobs, annas = tree([]), tree([READING]), tree([ANNAS_READING], "cv/det1", "Chamber")
    got = {p: json.loads(d) for p, d in sync(base, bobs, annas, (ANNA, BOB)).items()}
    hers = "cv/" + titled(got[PATH], "detectors")["Pressure"]
    assert hers != "cv/det1" and titled(got[PATH], "detectors")["Display"] == "det1"
    assert got[PROCEDURES]["instances"][0]["bindings"] == {"pressure": hers}
    assert got[NAMES] == {"names": {hers: "Chamber"}}
    assert got[COLOURS] == {"colors": {hers: "#112233"}}
    assert got["sources.json"] == {"sources": [{"key": hers}]}
    # Bob had named his before he saw hers, and both keep their name
    named = tree([READING], "cv/det1", "Pump")
    got = json.loads(sync(base, named, annas, (ANNA, BOB))[NAMES])
    assert got == {"names": {"cv/det1": "Pump", hers: "Chamber"}}


def test_names_go_with_a_reading_that_got_its_new_id_in_an_earlier_merge():
    """Anna goes on, with a det1 that is called otherwise in what she pulls: also what
    was there before, and also when she did not touch the layout since."""
    base, bobs, annas = tree([]), tree([READING]), tree([ANNAS_READING], "cv/det1", "Chamber")
    pulled = sync(base, bobs, annas, (ANNA, BOB))
    hers = "cv/" + titled(json.loads(pulled[PATH]), "detectors")["Pressure"]
    now = tree([ANNAS_READING], "cv/det1", "Chamber wall")
    got = {p: json.loads(d) for p, d in sync(annas, now, pulled, (
        dataclasses.replace(ANNA, at=NOON), BOB)).items()}
    assert got[NAMES] == {"names": {hers: "Chamber wall"}} and not asked(got[NAMES])
    assert got[PROCEDURES]["instances"][0]["bindings"] == {"pressure": hers}


def test_the_question_about_a_name_goes_with_it():
    base, annas, bobs = ({"names": {"cv/det1": n}} for n in ("a", "b", "c"))
    question = merged(base, annas, bobs, relpath=NAMES)
    files = tree([ANNAS_READING], **{NAMES: question})
    out = sharedstate.follow_ids(files, {PATH: {"reader": {"det1": "detu0123456789"}}})
    got = json.loads(out[NAMES])
    assert got["names"] == {"cv/detu0123456789": "c"}
    entry, = got["_conflicts"]
    assert entry == question["_conflicts"][0] | {"field": "names[cv/detu0123456789]"}
    assert sharedstate.open_conflicts(sharedstate.classify(NAMES).schema, got)


def test_only_what_names_the_item_and_no_other_is_changed():
    files = tree([ANNAS_READING], "cv/det1", "Chamber")
    renamed = {PATH: {"reader": {"det1": "detu0123456789"}}}
    assert not sharedstate.follow_ids(files, {}) and not sharedstate.follow_ids(files, {PATH: {}})
    assert set(sharedstate.follow_ids(files, renamed)) == set(FILES) - {PATH}
    # Windows line ends stay, and a file that says nothing about it is not written again
    files[NAMES] = files[NAMES].replace(b"\n", b"\r\n")
    files[COLOURS] = b'{"colors":{"cv/det11":"#112233"}}'
    files["sources.json"], files["docs/log.md"] = b"cut o", b"cv/det1"
    out = sharedstate.follow_ids(files, renamed)
    assert set(out) == {NAMES, PROCEDURES}
    assert out[NAMES] == files[NAMES].replace(b"det1", b"detu0123456789")
    # another layout has a det1 as well: nothing says which of the two is meant
    files["layouts/Second.json"] = files[PATH]
    assert not sharedstate.follow_ids(files, renamed)
    again = renamed | {"layouts/Second.json": renamed[PATH]}
    assert set(sharedstate.follow_ids(files, again)) == {NAMES, PROCEDURES}, "a copy of it"
    again["layouts/Second.json"] = {"reader": {"det1": "detu9876543210"}}
    assert not sharedstate.follow_ids(files, again), "two that got two new ids"


def test_many_new_charts_are_not_looked_up_one_by_one(monkeypatch):
    """Whose chart-9 was first is asked of the changes. Once per change, not per chart: with
    361 charts and 100 changes that made a merge take seconds."""
    from ferrodac.core.sharedstate import ids
    looks = []
    first_rows = ids._first_rows
    monkeypatch.setattr(ids, "_first_rows", lambda *a: looks.append(1) or first_rows(*a))

    def looked(charts):
        lines = []
        for minute, who in enumerate(("anna", "bob")):
            now, changes = layout(), []
            for n in range(charts):
                new = layout(*[panel("chart", i, f"{who} {i}") for i in range(n + 1)])
                changes.append(commit(2 * n + minute, who, now, new))
                now = new
            lines.append((now, side(*changes)))
        (a, sa), (b, sb) = lines
        looks.clear()
        got = sharedstate.merge3(LAYOUT, layout(), a, b, (sa, sb))
        assert len(items(got.value)) == 2 * charts
        return len(looks)
    assert looked(20) < 3 * looked(10)
