"""The rows of the window "Changes to decide" (``core/decisions.py``): what a person reads of
every kind of question, whose it is, and what else is waiting."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest
from sharedstate_files import LAYOUTS

from ferrodac.core import decisions as D
from ferrodac.core.decisions import BACK, COPY, DELETE, KEEP, USE, Cache, Here, look
from ferrodac.core.decisionwords import when
from ferrodac.core.sharedstate import CONFLICTS, Side, classify, dump, merge_file, open_conflicts
from ferrodac.core.sharedstate.text import read

MAIN, PROCEDURES = "layouts/Bakeout.json", "procedures/instances.json"
ION, RGA = "a0000000000040008000000000000001", "a0000000000040008000000000000002"
CHANNELS = {f"{ION}/ch1": "CH1 · Ion gauge", f"{ION}/ch2": "CH2 · Ion gauge",
            f"{RGA}/spectrum": "Spectrum · RGA"}
NOW = time.mktime((2026, 12, 31, 15, 0, 0, 0, 0, -1))
#: words of the inside, that nobody at a bench has to know
INSIDE = re.compile(r"\b(conflicts?|merged?|commits?|bases?|records?|sync\w*)\b", re.IGNORECASE)


def side(name, at=NOW - 3600):
    return Side(at=at, ref=name.lower(), by=name, bench=f"{name.upper()}-PC", version="1.5.0")


def asked(rel, base, anna, ben):
    """The file both have after both edits; None is no file."""
    kind = classify(rel)
    return merge_file(rel, *(None if d is None else dump(kind, d) for d in (base, anna, ben)),
                      (side("Anna"), side("Ben", NOW - 600))).data


def changed(doc, *edits):
    doc = json.loads(json.dumps(doc))
    for edit in edits:
        edit(doc)
    return doc


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "project" / "layouts").mkdir(parents=True)
    return tmp_path / "project"


def put(folder, rel, data):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return path


def here(folder, name="Anna", **more):
    return Here(**{"folder": str(folder), "me": dataclasses.replace(side(name), at=None), "pid": "p1",
                   "name": "Coating run 12", "channels": CHANNELS, **more})


def lists(folder, name="Anna", **more):
    return look(here(folder, name, **more), now=NOW)


def questions(folder, *a, **k):
    got = lists(folder, *a, **k)
    return [*got.mine, *got.others]


def one(folder, rel, base, anna, ben, **k):
    """The one question that comes of these two edits."""
    put(folder, rel, asked(rel, base, anna, ben))
    [q] = questions(folder, **k)
    return q


def texts(q):
    return [c.text for c in q.choices]


# --- a layout to ask about ----------------------------------------------------------------

def rich():
    return json.loads(Path(LAYOUTS, "1.4.6-base.json").read_bytes())


def item(doc, item_id):
    return next(i for what in ("panels", "detectors", "processors") for i in doc["layout"][what]
                if i["id"] == item_id)


def sets(item_id, _in=None, **what):
    def edit(doc):
        at = item(doc, item_id)
        (at if _in is None else at[_in]).update(what)
    return edit


def state(item_id, **what):
    return sets(item_id, "state", **what)


def shows(sink, source):
    def edit(doc):
        routes = doc["layout"]["routes"]
        for sinks in routes.values():
            if sink in sinks:
                sinks.remove(sink)
        routes.setdefault(source, []).append(sink)
    return edit


def without(item_id):
    def edit(doc):
        layout = doc["layout"]
        for what in ("panels", "detectors", "processors"):
            layout[what] = [i for i in layout[what] if i["id"] != item_id]
        layout["routes"] = {k: [s for s in v if s != item_id] for k, v in layout["routes"].items()}
    return edit


def in_layout(folder, anna, ben, **k):
    doc = rich()
    return one(folder, MAIN, doc, changed(doc, anna), changed(doc, ben), **k)


# --- as in the pictures the owner has said yes to ------------------------------------------

def test_a_title(folder):
    q = in_layout(folder, sets("chart-1", title="Main chamber"),
                  sets("chart-1", title="Chamber pressure"))
    assert (q.title, q.where, q.mine, q.item) == (
        "Chart “Chamber pressure” › title", "Layout “Bakeout” · “Pressure” before", True, "")
    assert [(c.text, c.who, c.in_use, c.possible, c.does, c.n) for c in q.choices] == [
        ("“Chamber pressure”", "Ben · BEN-PC", True, True, USE, 1),
        ("“Main chamber”", "You, on this PC", False, True, USE, 0)]
    assert [when(c.at, datetime.fromtimestamp(NOW)) for c in q.choices] == [
        "today 14:50", "today 14:00"]


def test_keep_or_delete(folder):
    q = in_layout(folder, without("gauge-8"), state("gauge-8", max=10.0))
    assert (q.title, q.where, q.item) == (
        "Gauge “Chamber”", "Layout “Bakeout” · deleted on one PC, changed on another",
        "the gauge “Chamber”")
    assert [(c.text, c.does, c.in_use) for c in q.choices] == [
        ("Keep the gauge, with the range 0 to 10", KEEP, True), ("Delete the gauge", DELETE, False)]


def procedures(*more, **entry):
    return {"version": 1, "instances": [{
        "id": "pr1", "name": "Pump-down", "template": "pumpdown", "file": "", "params": {},
        "watch": "campaign", "heading": "", "doc": "", "bindings": {}, **entry}, *more]}


def test_the_settings_of_a_procedure(folder):
    def limit(value, hold):
        return procedures(params={"limit": value, "hold_min": hold, "name": "x"})
    q = one(folder, PROCEDURES, limit(1e-6, 10), limit(5e-7, 10), limit(1e-7, 20))
    assert (q.title, q.where) == (
        "Procedure “Pump-down” › settings",
        "Procedures of the project · hold_min: 10, limit: 1e-06 before")
    assert texts(q) == ["hold_min: 20\nlimit: 1e-07", "hold_min: 10\nlimit: 5e-07"]
    [q] = questions(folder, settings={"pr1": {"limit": "Pressure limit"}})
    assert texts(q)[0] == "Pressure limit: 1e-07\nhold_min: 20", "what its own dialog calls it"


def test_the_channel_of_a_gauge(folder):
    q = in_layout(folder, shows("gauge-8", "cur/cur1"), shows("gauge-8", f"{ION}/ch2"), name="Cleo")
    assert (q.title, q.where, q.mine) == (
        "Gauge “Chamber” › channel", "Layout “Bakeout” · CH1 · Ion gauge before", False)
    assert [(c.text, c.who) for c in q.choices] == [
        ("CH2 · Ion gauge", "Ben · BEN-PC"), ("Trend cursor “Water”", "Anna · ANNA-PC")]
    doc = read((folder / MAIN).read_bytes())[0]
    put(folder, MAIN, changed(doc, lambda d: d["layout"].update(processors=[])))
    [q] = questions(folder, name="Cleo")
    assert [(c.text, c.possible) for c in q.choices] == [
        ("CH2 · Ion gauge", True), ("Trend cursor “cur1”", False)], "it is not there any more"


# --- every kind of question there is ---------------------------------------------------------

def every_question():
    """Questions about everything in a layout with all 15 kinds of panels and in the other
    files: each value is changed twice, or cleared and changed, each thing deleted and
    changed."""
    docs = {
        MAIN: rich(),
        "project.json": {"id": "p1", "name": "Coating", "description": "", "favorites": {
            "windows": [{"name": "Run 1", "t0": 1.7e9, "t1": 1.7e9 + 100}]},
            "span": {"t0": 1.7e9, "t1": None}},
        "sources.json": {"sources": [{"key": f"{ION}/ch1"}, {"key": f"{ION}/ch2"}]},
        "source_names.json": {"names": {f"{ION}/ch1": "Main chamber"}},
        PROCEDURES: procedures(params={"limit": 1e-6}, bindings={"p": f"{ION}/ch1"}, watch={
            "t0": 1.7e9, "t1": None})}
    for rel, base in docs.items():
        for path, value in places(base):
            one_way, other = two_others(value)
            ways = [(at(base, path, one_way), at(base, path, other)), (at(base, path, None), at(base, path, other))]
            if isinstance(value, dict) and value.keys() & {"id", "key", "name"}:
                name = next((k for k in ("title", "name") if k in value), None)
                ways += [(at(base, path, None), at(base, (*path, name), value[name] + " B"))] \
                    if name else [(at(base, path, None), at(base, (*path, "later"), 1))]
            for anna, ben in ways:
                raw = asked(rel, base, anna, ben)
                doc = read(raw)[0] if raw else None
                for e in open_conflicts(classify(rel).schema, doc) if doc else ():
                    yield rel, doc, e


def places(value, path=()):
    for k, v in value.items() if isinstance(value, dict) else enumerate(value):
        yield (*path, k), v
        if isinstance(v, (dict, list)):
            yield from places(v, (*path, k))


def at(doc, path, new):
    doc = json.loads(json.dumps(doc))
    within = doc
    for k in path[:-1]:
        within = within[k]
    if new is None:
        del within[path[-1]]
    else:
        within[path[-1]] = new
    return doc


def two_others(v):
    if isinstance(v, bool):
        return not v, "neither"
    if isinstance(v, (int, float)):
        return v + 1, v + 2
    if isinstance(v, str):
        return f"{v} A", f"{v} B"
    return ([*v, "x"], [*v, "y"]) if isinstance(v, list) else (1, 2)


def test_everything_that_can_be_asked_can_be_read(folder):
    """No question without a title and two values that differ, and none in the words of the
    inside. A later version or a plugin can write anything: then it is at least said."""
    seen, kinds = set(), set()
    for rel, doc, e in every_question():
        q = D._question(here(folder), D._words(here(folder), None)(rel, doc), e, {})
        said = [q.title, q.where, q.item, *texts(q)]
        assert len(q.choices) >= 2 and len({*texts(q)}) == len(q.choices), (e["field"], said)
        assert all(s and s == s.strip() for s in (q.title, q.where, *texts(q))), (e["field"], said)
        assert all(c.possible for c in q.choices) or "B" in str(said), (e["field"], said)
        for s in said:
            s = re.sub(r" \([\[{\"].*", "", s)     # (what tells two odd values apart)
            assert not INSIDE.search(s), (e["field"], s)
            assert not re.search(r"MISSING|None|True|False|[_\"{}]", s), (e["field"], s)
        if q.item:
            assert q.item.startswith("the ") and {c.does for c in q.choices} == {KEEP, DELETE}
            kinds.add(q.item.partition(" “")[0])
        seen.add((rel, e["field"]))
    assert len(seen) > 100
    assert kinds >= {f"the {w}" for w in (
        "chart", "7-seg display", "spectrum", "waterfall", "spectrum + waterfall", "bars", "gauge",
        "gas composition", "camera view", "slider", "button", "toggle", "document", "photo tile",
        "group box", "text detection", "procedure")}


WORDS_OF_A_LAYOUT = {
    "the range": (state("gauge-8", min=1), state("gauge-8", max=10), "Gauge “Chamber” › range",
                  ["0 to 10", "1 to 1000"], "0 to 1000 before"),
    "a slider's": (state("slider-11", max=5), state("slider-11", unit="kV"),
                   "Slider “Voltage setpoint” › range, step and unit",
                   ["0 to 30 kV, step 0.5", "0 to 5 V, step 0.5"], "0 to 30 V, step 0.5 before"),
    "no marker": (state("gauge-8", marker=None), state("gauge-8", marker=5.5),
                  "Gauge “Chamber” › limit marker", ["5.5", "no limit marker"], "750 before"),
    "the band": (state("chart-1", show_sigma=False), state("chart-1", sigma_k=1.0),
                 "Chart “Pressure” › uncertainty band", ["on, 1σ", "off"], "on, 2σ (95%) before"),
    "ticks": (state("gauge-8", step=0), state("gauge-8", step=100.0), "Gauge “Chamber” › scale",
              ["Major ticks: every 100", "Major ticks: automatic"], "Major ticks: every 250 before"),
    "a group box": (lambda d: item(d, "gauge-8").pop("group"), sets("gauge-8", group="group-9"),
                    "Gauge “Chamber” › group box", ["Group box “group-9”", "no group box"],
                    "Group box “Turbo” before"),
    "the mass": (state("cur1", mz=28), state("cur1", mode="area"),
                 "Trend cursor “Water” › mass, width and mode",
                 ["Mass: 18\nExtract: Area", "Mass: 28\nExtract: Peak"],
                 "Mass: 18, Extract: Peak before"),
    "the gases": (state("gas1", gases=["H2", "He"]), state("gas1", mc=16),
                  "Gas analysis of Spectrum · RGA › settings",
                  ["Gases: H2, H2O, N2, O2, Ar, CO, CO2, CH4, He, Ne\nMonte-Carlo: 16",
                   "Gases: H2, He\nMonte-Carlo: 64"], None),
    "a region": (sets("det1", roi=[1, 2, 30, 40]), sets("det1", roi=[1, 2, 30, 44]),
                 "Text detection “Display” › region",
                 ["30 × 44 pixels at 1, 2", "30 × 40 pixels at 1, 2"], "120 × 40 pixels at 10, 20 before"),
    "limits": (sets("det1", vmin=None, vmax=None), sets("det1", vmax=None),
               "Text detection “Display” › limits", ["from 0", "any value"], "0 to 5 before"),
    "export": (lambda d: item(d, "chart-1")["export_spec"].update(theme="dark"),
               lambda d: item(d, "chart-1").pop("export_spec"),
               "Chart “Pressure” › plot export settings", None, None),
    "what an output is controlled by": (
        shows(f"{RGA}#x", "ui/slider-11"), shows(f"{RGA}#x", "ui/toggle-13"),
        "Output “x” › controlled by", ["Toggle “Enable”", "Slider “Voltage setpoint”"],
        "no channel before"),
}


@pytest.mark.parametrize("what", WORDS_OF_A_LAYOUT)
def test_the_words_for_a_value(folder, what):
    anna, ben, title, said, before = WORDS_OF_A_LAYOUT[what]
    q = in_layout(folder, anna, ben)
    assert q.title == title and said in (None, texts(q)), texts(q)
    assert before is None or q.where == f"Layout “Bakeout” · {before}", q.where


def at_time(*t):
    return time.mktime((*t, *[0] * (6 - len(t)), 0, 0, -1))


def test_the_words_for_the_other_files(folder):
    def project(**more):
        return {"id": "p1", "name": "Coating", "description": "", "favorites": {"windows": [
            {"name": "Run 1", "t0": at_time(2026, 3, 3, 9, 12), "t1": at_time(2026, 3, 3, 17, 40)}]},
            "span": {"t0": at_time(2026, 3, 3), "t1": None}, **more}
    start = at_time(2026, 3, 4, 8)
    q = one(folder, "project.json", project(), project(span={"t0": start, "t1": None}),
            project(span={"t0": start, "t1": at_time(2026, 6, 19)}))
    assert (q.title, q.where) == ("Campaign start and end", "Project settings · since 3 Mar 2026 before")
    assert texts(q) == ["4 Mar – 19 Jun 2026", "since 4 Mar 2026"]
    q = one(folder, "project.json", project(), project(span={"t0": start, "t1": None}),
            project(span={"t0": start + 5, "t1": None}))
    assert texts(q) == ["2026-03-04 08:00:05", "2026-03-04 08:00:00"], "the same day, and not the same"
    bookmark = project()["favorites"]["windows"][0]
    q = one(folder, "project.json", project(), project(favorites={"windows": []}), project(
        favorites={"windows": [{**bookmark, "t1": at_time(2026, 3, 3, 18)}]}))
    assert (q.title, q.item, texts(q)) == (
        "Bookmark “Run 1”", "the bookmark “Run 1”",
        ["Keep the bookmark, with the start and end 3 Mar 2026, 09:12–18:00", "Delete the bookmark"])
    q = one(folder, "project.json", project(), project(description="Two words"), project(description="One"))
    assert (q.title, q.where) == ("Project description", "Project settings · no description before")
    (folder / "project.json").unlink()

    def names(**said):
        return {"names": {f"{ION}/{k}": v for k, v in said.items()}}
    q = one(folder, "source_names.json", names(ch1="Chamber", ch2="x"), names(ch2="x"),
            names(ch1="Main", ch2="x"))
    assert (q.title, q.where, texts(q)) == (
        "Name of channel “CH1 · Ion gauge”", "Channel names · “Chamber” before",
        ["“Main”", "no name of its own"])
    (folder / "source_names.json").unlink()

    def sources(*keys):
        return {"sources": [{"key": k} for k in keys]}
    q = one(folder, "sources.json", sources(f"{ION}/ch1"), sources(), sources(f"{ION}/ch1", f"{RGA}/spectrum"))
    assert (q.title, q.where, q.item) == (
        "Channels of the project", "Channels of the project · CH1 · Ion gauge before", "")
    assert texts(q) == ["CH1 · Ion gauge\nSpectrum · RGA", "All channels"]


def test_a_procedure_that_was_deleted_and_changed(folder):
    other = procedures()["instances"][0] | {"id": "pr2", "name": "Vent"}
    q = one(folder, PROCEDURES, procedures(other), {"version": 1, "instances": [other]},
            procedures(other, params={"limit": 5e-7}))
    assert (q.title, q.item) == ("Procedure “Pump-down”", "the procedure “Pump-down”")
    assert [(c.text, c.does, c.in_use) for c in q.choices] == [
        ("Delete the procedure", DELETE, True),
        ("Keep the procedure, with the settings limit: 5e-07. It comes back switched off.", KEEP, False)]
    q = one(folder, PROCEDURES, procedures(other), procedures(other, file="a.py"), procedures(other, file="b.py"))
    assert texts(q) == ["Procedure file: “b.py”", "Procedure file: “a.py”"]
    q = one(folder, PROCEDURES, procedures(), procedures(watch="live"), procedures(
        watch={"t0": at_time(2026, 3, 3), "t1": None}))
    assert texts(q) == ["since 3 Mar 2026", "Live (from switching it on)"]
    assert q.where == "Procedures of the project · Campaign span before"


def test_a_whole_layout(folder):
    doc = rich()
    q = one(folder, MAIN, doc, None, changed(doc, sets("chart-1", title="B")))
    assert (q.title, q.where, q.item) == (
        "Layout “Bakeout”", "deleted on one PC, changed on another", "the layout “Bakeout”")
    assert [(c.text, c.does) for c in q.choices] == [
        ("Keep the layout, with 16 panels", KEEP), ("Delete the layout", DELETE)]


def test_a_channel_that_nobody_here_knows(folder):
    """By the name the project gives it, the instrument as the layout has it, or what the key
    says."""
    doc = rich()
    doc["devices"] = [{"uuid": ION, "friendly": "Ion gauge"}]
    sides = changed(doc, shows("gauge-8", f"{ION}/ch2")), changed(doc, shows("gauge-8", f"{RGA}/mass"))
    q = one(folder, MAIN, doc, *sides, channels={})
    assert texts(q) == ["mass · unknown instrument", "ch2 · Ion gauge"]
    put(folder, "source_names.json", {"names": {f"{RGA}/mass": "Residual gas", "x": 5}})
    assert texts(*questions(folder, channels={})) == ["Residual gas", "ch2 · Ion gauge"]


def test_a_question_that_only_a_later_version_understands(folder):
    doc = rich()
    doc[CONFLICTS] = [{
        "field": "layout/panels[chart-1]/title/zoom", "label": 'Chart "Pressure" > zoom', "in_force": {"a": 1},
        "values": [{"value": {"a": n}, "by": "Dora", "at": f"2027-03-01T10:00:0{n}Z"} for n in (0, 1)]}]
    put(folder, MAIN, doc)
    [q] = questions(folder)
    assert (q.title, q.where) == ("Chart “Pressure” › zoom", "Layout “Bakeout”")
    assert [(c.text, c.possible, c.in_use) for c in q.choices] == [("a: 1", False, True), ("a: 0", False, False)]


def test_what_a_rule_has_found_in_several_files_is_passed_over(folder):
    """A later version may write such entries (sharedstate/tree.py): they have no values."""
    put(folder, "project.json", {"name": "P", CONFLICTS: [{
        "field": "name", "label": "Project > name", "rule": "names are unique", "in_force": "P",
        "files": ["campaigns/1/campaign.json"]}]})
    in_layout(folder, sets("chart-1", title="A"), sets("chart-1", title="B"))
    assert [q.title for q in questions(folder)] == ["Chart “B” › title"]


def test_a_damaged_file_stops_nothing(folder):
    put(folder, "layouts/Broken.json", b'{"_conflicts": [{"field": ')
    put(folder, "layouts/Odd.json", {"layout": 5, CONFLICTS: [
        7, {"field": "layout", "values": [{"value": 5}, {"value": None}]}, {"field": 3}, {"rule": "x"}]})
    put(folder, PROCEDURES, {"instances": {"a": 1}, CONFLICTS: [
        {"field": "instances[pr1]", "values": [{"deleted": True}, {"value": 3}]}]})
    in_layout(folder / ".." / "other", sets("chart-1", title="A"), sets("chart-1", title="B"))
    put(folder, MAIN, (folder / ".." / "other" / MAIN).read_bytes())
    assert "Chart “B” › title" in [q.title for q in questions(folder)]


# --- whose it is --------------------------------------------------------------------------------

def nameless(raw, *who):
    """As a hub record brings it: nobody knows who it was."""
    doc = read(raw)[0]
    for e in doc[CONFLICTS]:
        for v in e["values"]:
            if v["by"] in who:
                v.update(by="", bench="")
    return doc


def test_whose_value_it_is(folder):
    base = rich()
    raw = asked(MAIN, base, changed(base, sets("chart-1", title="A")), changed(base, sets("chart-1", title="B")))
    put(folder, MAIN, raw)
    assert [lists(folder, n).count for n in ("Anna", "Ben", "Cleo")] == [1, 1, 0]
    assert len(lists(folder, "Cleo").others) == 1
    put(folder, MAIN, nameless(raw, "Anna"))
    [q] = lists(folder).others
    assert [c.who for c in q.choices] == ["Ben · BEN-PC", "another PC"]
    Path(f"{folder}.asked").write_text(json.dumps([[MAIN, q.entry["field"], '"A"']]))
    [q] = lists(folder).mine
    assert [c.who for c in q.choices] == ["Ben · BEN-PC", "You, on this PC"], "it was typed here"
    Path(f"{folder}.asked").write_text("[[3")
    assert lists(folder).count == 0


@pytest.mark.parametrize("by, bench, said", [
    ("Ben", "CRYO-PC", "Ben · CRYO-PC"), ("Ben", "", "Ben"), ("", "CRYO-PC", "CRYO-PC"),
    ("CRYO-PC", "CRYO-PC", "CRYO-PC"), ("", "", "another PC"), ("Anna", "OFFICE-3", "Anna · OFFICE-3"),
    ("", "ANNA-PC", "You, on this PC")])
def test_who(folder, by, bench, said):
    base = rich()
    doc = read(asked(MAIN, base, changed(base, sets("chart-1", title="A")),
                     changed(base, sets("chart-1", title="B"))))[0]
    doc[CONFLICTS][0]["values"][1].update(by=by, bench=bench)
    put(folder, MAIN, doc)
    assert questions(folder)[0].choices[0].who == said


def test_the_open_layout_comes_first(folder):
    base = rich()
    raw = asked(MAIN, base, changed(base, sets("chart-1", title="A"), sets("bars-7", title="A")),
                changed(base, sets("chart-1", title="B"), sets("bars-7", title="B")))
    for name in ("b", "A", "c"):
        put(folder, f"layouts/{name}.json", raw)
    put(folder, PROCEDURES, asked(PROCEDURES, procedures(), procedures(name="x"), procedures(name="y")))
    got = [q.rel for q in lists(folder, open_layout="layouts/c.json").mine]
    assert got == ["layouts/c.json"] * 2 + ["layouts/A.json"] * 2 + ["layouts/b.json"] * 2 + [PROCEDURES]


def test_the_id_is_of_exactly_this_question(folder):
    base = rich()
    raw = asked(MAIN, base, changed(base, sets("chart-1", title="A")), changed(base, sets("chart-1", title="B")))
    put(folder, MAIN, raw)
    put(folder, "layouts/Copy.json", raw)
    first, second = questions(folder)
    assert first.id != second.id and re.fullmatch("[0-9a-f]{12}", first.id)
    assert [q.id for q in questions(folder)] == [first.id, second.id]
    assert first.id not in [q.id for q in questions(folder, pid="p2")], "another project"
    doc = read(raw)[0]
    put(folder, MAIN, changed(doc, sets("bars-7", title="other")))
    assert questions(folder)[0].id == first.id, "nothing in it is different"
    newer = changed(doc, lambda d: d[CONFLICTS][0]["values"][0].update(at="2026-12-31T20:00:00Z"))
    put(folder, MAIN, newer)
    assert questions(folder)[0].id != first.id
    got = lists(folder)
    assert got.question(got.mine[0].id) is got.mine[0] and got.question("x") is None


# --- gone again ---------------------------------------------------------------------------------

def note_gone(folder, *rows, mine=()):
    Path(f"{folder}.gone").write_text(json.dumps(rows))
    Path(f"{folder}.mine").write_text(json.dumps(mine))


def undone(path, ours, now, at=NOW - 60, rel=MAIN):
    return [rel, {"field": list(path), "here": None if ours is None else json.dumps(ours),
                  "now": None if now is None else json.dumps(now)}, at]


def rows_of(folder, **k):
    return [(r.title, r.sub) for r in lists(folder, **k).gone]


TITLE = ("layout", "panels", "0 chart-1", "title")


def test_a_value_of_mine_that_is_gone_again(folder):
    put(folder, MAIN, rich())
    note_gone(folder, undone(TITLE, "Chamber", "Pressure"))
    [row] = lists(folder).gone
    assert (row.kind, row.rel, row.title) == (D.GONE, MAIN, "Chart “Pressure” › title")
    assert row.sub == "Layout “Bakeout” · yours was “Chamber”, now it is “Pressure” · today 14:59"
    assert lists(folder).count == 0 and not lists(folder).look
    # it goes away by itself
    for change in (sets("chart-1", title="Chamber"), without("chart-1")):
        put(folder, MAIN, changed(rich(), change))
        assert rows_of(folder) == []
    put(folder, MAIN, rich())
    assert look(here(folder), now=NOW + 15 * 86400).gone == ()
    note_gone(folder, undone(TITLE, "Chamber", "Pressure"), mine=[[MAIN, TITLE, '"x"', [], NOW]])
    assert rows_of(folder) == [], "changed here since"
    note_gone(folder, undone(TITLE, "Chamber", "Pressure"))
    os.remove(folder / MAIN)
    assert rows_of(folder) == []


def test_what_belongs_together_is_one_line(folder):
    gauge = ("layout", "panels", "0 gauge-8", "state")
    put(folder, MAIN, rich())
    note_gone(folder, undone((*gauge, "min"), 5.0, None), undone((*gauge, "max"), 10.0, 1000.0),
              undone(("layout", "processors", "0 gas1", "state", "mc"), 128, 64),
              undone(("layout", "routes", f"{ION}/ch2"), ['"chart-1"', '"bars-7"'], ['"chart-1"']))
    assert rows_of(folder) == [
        ("Gauge “Chamber” › range",
         "Layout “Bakeout” · yours was 5 to 10, now it is 0 to 1000 · today 14:59"),
        ("Gas analysis of Spectrum · RGA › settings",
         "Layout “Bakeout” · yours was Monte-Carlo: 128, now it is Monte-Carlo: 64 · today 14:59"),
        ("Connections of “CH2 · Ion gauge”", "Layout “Bakeout” · yours was Chart “Pressure”, "
         "Bars “Gas bars”, now it is Chart “Pressure” · today 14:59")]


def test_the_channel_of_a_gauge_that_is_gone_again(folder):
    """It is a line of the gauge, as the question would be. What else the channel goes into is a
    line of the channel, and a gauge that is not there has none."""
    ch1, ch2 = (("layout", "routes", f"{ION}/ch{n}") for n in (1, 2))
    doc = rich()
    doc["layout"]["routes"] = {f"{ION}/ch1": ["chart-1", "gauge-8"], f"{ION}/ch2": ["chart-1"]}
    put(folder, MAIN, doc)
    note_gone(folder, undone(ch1, ['"chart-1"'], ['"chart-1"', '"gauge-8"', '"gauge-99"']),
              undone(ch2, ['"chart-1"', '"gauge-8"'], ['"chart-1"']))
    assert rows_of(folder) == [
        ("Gauge “Chamber” › channel", "Layout “Bakeout” · yours was CH2 · Ion gauge, now it is "
         "CH1 · Ion gauge · today 14:59")]
    note_gone(folder, undone(ch2, ['"gauge-8"'], ['"chart-1"']))
    assert [title for title, _ in rows_of(folder)] == [
        "Connections of “CH2 · Ion gauge”", "Gauge “Chamber” › channel"]


def test_things_that_are_gone_again(folder):
    put(folder, MAIN, rich())
    put(folder, "sources.json", {"sources": []})
    note_gone(folder, undone(("layout", "panels", "0 chart-20"), "Load lock", None),
              undone(("layout", "panels", "0 gauge-8"), None, "Chamber"),
              undone(("sources", f"0 {ION}/ch1"), f"{ION}/ch1", None, rel="sources.json"),
              [MAIN, {"field": ["layout", "processors", "0 cur7"], "here": "cur7", "now": None}, NOW - 60],
              undone((), "there", None, rel="layouts/New.json"))
    assert rows_of(folder) == [
        ("Chart “Load lock” is not there any more", "Layout “Bakeout” · today 14:59"),
        ("Gauge “Chamber” is there again", "Layout “Bakeout” · you had deleted it · today 14:59"),
        ("Trend cursor “cur7” is not there any more", "Layout “Bakeout” · today 14:59"),
        ("Channel “CH1 · Ion gauge” is not there any more", "Channels of the project · today 14:59"),
        ("Layout “New” is not there any more", "today 14:59")]
    put(folder, "layouts/New.json", rich())
    put(folder, MAIN, changed(rich(), without("gauge-8")))
    assert len(rows_of(folder)) == 3


def test_what_is_asked_about_is_not_gone(folder):
    """One row for one thing: the question has the same two sides."""
    note_gone(folder, undone(("layout", "panels", "0 gauge-8"), None, "Chamber"),
              undone(("layout", "panels", "0 gauge-8", "title"), "Mine", "Chamber"))
    put(folder, MAIN, rich())
    assert len(rows_of(folder)) == 2
    doc = rich()
    doc[CONFLICTS] = [{"field": "layout/panels[gauge-8]", "values": [
        {"deleted": True, "at": "2026-12-31T10:00:00Z"}, {"kept": True, "at": "2026-12-31T11:00:00Z"}]}]
    put(folder, MAIN, doc)
    assert rows_of(folder) == [] and len(questions(folder)) == 1


def test_a_whole_old_layout_is_not_a_hundred_lines(folder):
    put(folder, MAIN, rich())
    put(folder, "layouts/Two.json", rich())
    ids = [p["id"] for p in rich()["layout"]["panels"]]
    many = [undone(("layout", "panels", f"0 {i}", "title"), "mine", "x", NOW - 90 + n / 10)
            for n, i in enumerate(ids)]
    note_gone(folder, *many, undone(TITLE, "mine", "x", rel="layouts/Two.json"),
              undone(TITLE, "older", "x", at=NOW - 86400))
    got = rows_of(folder)
    assert len(got) == 1 + 6 and got[0][1].startswith("Layout “Two”")
    assert got[-1] == (f"and {len(ids) - 5} more", "Layout “Bakeout” · today 14:58")
    assert len({r.id for r in lists(folder).gone}) == 7


def test_a_question_that_was_closed_without_a_choice(folder):
    """An older ferroDAC has dropped it from the file (``recordmerge.unanswered``)."""
    base = rich()
    doc = read(asked(MAIN, base, changed(base, sets("chart-1", title="A")),
                     changed(base, sets("chart-1", title="B"))))[0]
    [entry] = doc.pop(CONFLICTS)
    note_gone(folder, [MAIN, entry, NOW - 60])
    put(folder, MAIN, doc)
    assert rows_of(folder) == [("Chart “B” › title",
                                "Layout “Bakeout” · yours was “A”, now it is “B” · today 14:59")]
    assert rows_of(folder, name="Cleo")[0][1].startswith("Layout “Bakeout” · the other value was “A”")
    put(folder, MAIN, {**doc, CONFLICTS: [entry]})
    assert rows_of(folder) == [] and lists(folder).count == 1, "it is asked again"
    for title in ("A", "something else"):
        put(folder, MAIN, changed(doc, sets("chart-1", title=title)))
        assert rows_of(folder) == [], "somebody has set it since"
    doc = read(asked(MAIN, base, changed(base, without("gauge-8")),
                     changed(base, state("gauge-8", max=10.0))))[0]
    note_gone(folder, [MAIN, *doc.pop(CONFLICTS), NOW - 60])
    put(folder, MAIN, doc)
    assert rows_of(folder) == [("Gauge “Chamber”",
                                "Layout “Bakeout” · you had deleted it, it stays · today 14:59")]


# --- copies, files that are back, files that wait, PCs ---------------------------------------------

def test_kept_copies(folder):
    (folder / ".git").mkdir()
    for name in ("docs/Bakeout log (CRYO-PC 2026-12-30 3dcbad9c).md", "Holder (ANNA-PC 2025-12-29 00112233).pdf",
                 "docs/a/Bakeout log (merged 2026-12-28 3dcbad9c).md~", "mine.txt"):
        put(folder, f"conflicts/{name}", b"x")
    put(folder, "docs/Bakeout log.md", b"y")
    got = lists(folder)
    assert [(r.kind, r.title, r.sub, r.rel, r.of, r.new) for r in got.copies] == [
        (COPY, "docs/Bakeout log.md", "The version from CRYO-PC, 30 Dec",
         "conflicts/docs/Bakeout log (CRYO-PC 2026-12-30 3dcbad9c).md", "docs/Bakeout log.md", True),
        (COPY, "docs/a/Bakeout log.md", "The version that came from the other PCs, 28 Dec",
         "conflicts/docs/a/Bakeout log (merged 2026-12-28 3dcbad9c).md~", "", True),
        (COPY, "Holder.pdf", "This PC's version, 29 Dec 2025",
         "conflicts/Holder (ANNA-PC 2025-12-29 00112233).pdf", "", True)]
    assert got.look and got.count == 0
    D.looked(str(folder), got)                      # the window was open
    again = lists(folder)
    assert [r.new for r in again.copies] == [False] * 3 and not again.look
    put(folder, "conflicts/docs/Plan (CRYO-PC 2026-12-31 11112222).md", b"x")
    assert [r.new for r in lists(folder).copies] == [True, False, False, False]


def test_a_folder_without_git_gets_none(folder):
    put(folder, "conflicts/a (CRYO-PC 2026-12-31 11112222).md", b"x")
    D.looked(str(folder), lists(folder))
    assert not (folder / ".git").exists()


def test_files_that_are_back_and_files_that_wait(folder):
    got = lists(folder, back=("docs/Plan.md", "docs/Parts.md", "reports/a.md"))
    [row] = got.back
    assert (row.kind, row.title, row.sub) == (BACK, "3 files", "docs/Plan.md, docs/Parts.md, reports/a.md")
    assert got.look and lists(folder, back=("a",)).back[0].title == "1 file"
    assert lists(folder, back=("a",)).back[0].id != lists(folder, back=("b",)).back[0].id
    note = {"kind": "held", "why": "another program", "has": ["100644", "ab"]}
    put(folder, ".git/ferrodac/behind.json", {
        "docs/Parts list.xlsx": note, "x.md": {**note, "kind": "name"}})
    [row] = lists(folder).waiting
    assert (row.title, row.rel, row.sub) == (
        "Parts list.xlsx", "docs/Parts list.xlsx", "A newer version waits since 15:00")
    cache = Cache()
    look(here(folder), cache, NOW)
    put(folder, ".git/ferrodac/behind.json", {"docs/Parts list.xlsx": note, "docs/b.xlsx": note})
    assert [r.sub[-5:] for r in look(here(folder), cache, NOW + 600).waiting] == ["15:00", "15:10"]


def test_the_pcs_and_who_is_too_old(folder):
    got = lists(folder, agents={"OFFICE-3": "1.4.6", "CRYO-PC": "1.5.0+1.4.6-77-gabc", "X": ""})
    assert got.pcs == (("ANNA-PC", "1.5.0", False), ("CRYO-PC", "1.5.0", False), ("OFFICE-3", "1.4.6", True))
    assert got.old == (("OFFICE-3", "1.4.6", True),)


# --- with git alone -----------------------------------------------------------------------------

def test_with_git_alone_the_two_that_disagree_have_the_question(tmp_path, monkeypatch):
    """Three clones of one repository, no hub: what git brings carries the names of both, and
    the one that puts them together is always named. At the other two it is "N more"."""
    from ferrodac.core import projectgit
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repos = {}

    def sync(name):
        monkeypatch.setattr(projectgit, "bench_label", lambda: f"{name.upper()}-PC", raising=False)
        res = repos[name].sync(author=(name, f"{name}@example.com"))
        assert res.ok, res
    for name in ("Anna", "Ben", "Cleo"):
        at = tmp_path / name
        if name == "Anna":
            put(at, "project.json", {"id": "p1", "name": "Coating"})
            put(at, MAIN, dump(classify(MAIN), rich()))
            repos[name] = projectgit.ProjectRepo(str(at))
            assert repos[name].commit("init")
            repos[name].set_remote(str(bare))
        else:
            projectgit.ProjectRepo.clone(str(bare), str(at), allow_local=True)
            repos[name] = projectgit.ProjectRepo(str(at))
        sync(name)
    for name in ("Anna", "Ben"):
        put(tmp_path / name, MAIN, dump(classify(MAIN), changed(rich(), sets("chart-1", title=name))))
    for name in ("Anna", "Ben", "Anna", "Cleo"):
        sync(name)
    raws = {name: (tmp_path / name / MAIN).read_bytes() for name in repos}
    assert len({*raws.values()}) == 1 and b"_conflicts" in raws["Cleo"]
    cache = Cache()
    benches = {v["by"]: v["bench"] for v in json.loads(raws["Anna"])[CONFLICTS][0]["values"]}
    for name in repos:
        me = Side(by=name, bench=benches.get(name, "CLEO-PC"))
        got = look(here(tmp_path / name, me=me), cache, NOW)
        assert (got.count, len(got.others)) == ((0, 1) if name == "Cleo" else (1, 0)), name
        assert [p[1:] for p in got.pcs] and got.pcs[0][0] == me.bench
    # who has the version that waits
    note = {"kind": "held", "why": "", "has": None}
    put(tmp_path / "Cleo", ".git/ferrodac/behind.json", {MAIN: note})
    [row] = lists(tmp_path / "Cleo").waiting
    assert row.sub.startswith("A newer version from ") and row.sub.endswith(" waits since 15:00")


# --- the cost of a look --------------------------------------------------------------------------

def test_a_second_look_reads_nothing(folder, monkeypatch):
    base = rich()
    raw = asked(MAIN, base, changed(base, sets("chart-1", title="A")), changed(base, sets("chart-1", title="B")))
    for n in range(50):
        path = put(folder, f"layouts/L{n}.json", raw if n == 3 else dump(classify(MAIN), base))
        os.utime(path, (NOW - 100, NOW - 100))
    note_gone(folder, undone(TITLE, "Chamber", "Pressure", rel="layouts/L4.json"))
    cache = Cache()
    first = look(here(folder), cache, NOW)
    assert first.count == 1 and len(first.gone) == 1
    for path in Path(f"{folder}.gone"), Path(f"{folder}.mine"):
        os.utime(path, (NOW - 100, NOW - 100))
    look(here(folder), cache, NOW)
    monkeypatch.setattr(D, "open", lambda path, *a, **k: pytest.fail(f"{path} was read again")
                        if ".git" not in str(path) else open(path, *a, **k), raising=False)
    monkeypatch.setattr(D.merging, "open_in", lambda *_: pytest.fail("parsed again"))
    t = time.perf_counter()
    for _ in range(20):
        assert look(here(folder), cache, NOW + 5) is first
    assert time.perf_counter() - t < 1.0
    monkeypatch.undo()
    assert look(here(folder), cache, NOW + 86400) is not first, "yesterday is another word"
    assert look(here(folder, pid="p2"), cache, NOW).mine[0].id != first.mine[0].id
    os.remove(folder / "layouts" / "L3.json")
    assert look(here(folder), cache, NOW).count == 0


def test_a_file_that_was_just_written_is_not_mistaken_for_the_one_before(folder):
    """Two writes within one tick of the disk's clock, of the same size."""
    base = rich()
    both = [asked(MAIN, base, changed(base, sets("chart-1", title="A")), changed(base, sets("chart-1", title=t)))
            for t in "BC"]
    cache, path = Cache(), folder / MAIN
    for raw, title in zip(both * 2, "BCBC", strict=True):
        stamp = path.stat().st_mtime_ns if path.exists() else time.time_ns()
        path.write_bytes(raw)                       # (in place: the same inode as well)
        os.utime(path, ns=(stamp, stamp))
        [q] = look(here(folder), cache, NOW).mine
        assert q.title == f"Chart “{title}” › title"


def test_another_folder_with_the_same_cache(folder, tmp_path):
    cache = Cache()
    in_layout(folder, sets("chart-1", title="A"), sets("chart-1", title="B"))
    assert look(here(folder), cache, NOW).count == 1
    (tmp_path / "other" / "layouts").mkdir(parents=True)
    assert look(here(tmp_path / "other"), cache, NOW).count == 0
    assert look(here(tmp_path / "not there"), cache, NOW) == D.Lists(
        "p1", "Coating run 12", pcs=(("ANNA-PC", "1.5.0", False),))


@pytest.mark.parametrize("at, said", [
    ((2026, 12, 31, 9, 4), "today 09:04"), ((2026, 12, 30, 17, 40), "yesterday 17:40"),
    ((2026, 3, 3, 15, 21), "3 Mar 15:21"), ((2025, 12, 31, 15, 21), "31 Dec 2025 15:21")])
def test_when(at, said):
    assert when(at_time(*at), datetime.fromtimestamp(NOW)) == said
    assert when("nonsense") == when(None) == when("") == when(1e300) == ""


# --- what the app asks before it writes -----------------------------------------------------------------

def test_a_row_belongs_to_one_project(folder):
    """The same folder name and the same question in another project: its row does nothing."""
    q = one(folder, MAIN, rich(), changed(rich(), sets("chart-1", title="a")),
            changed(rich(), sets("chart-1", title="b")))
    assert D.belongs(here(folder), q) and not D.belongs(here(folder, pid="p2"), q)
    assert D.belongs(here(folder, name="Ben"), q)


def test_deleting_a_copy(folder):
    """It is said to git and the hub first, or the file would come back as a missing one. Only
    what stands in conflicts/, and only in this project."""
    from ferrodac.core import gitnotes
    from ferrodac.core.projects import Project
    (folder / ".git").mkdir()
    rel = "conflicts/Plan (CRYO-PC 2026-12-31 11112222).md"
    path = put(folder, rel, b"x")
    project, (row,) = Project(str(folder)), lists(folder).copies
    for other in (dataclasses.replace(row, rel="project.json"), dataclasses.replace(row, kind=BACK)):
        assert D.delete_copy(project, here(folder), other) == D.ELSEWHERE
    assert D.delete_copy(project, here(folder, pid="p2"), row) == D.ELSEWHERE and path.exists()
    assert D.delete_copy(project, here(folder), row) == "" and not path.exists()
    assert gitnotes.marks(str(folder)) == {rel}
    assert D.delete_copy(project, here(folder), row) == ""      # (somebody was faster)
    path.mkdir()                                                # cannot be deleted
    (path / "x").write_text("")
    assert D.delete_copy(project, here(folder), row).startswith("Not done:") and path.exists()


def test_the_files_of_a_row_are_those_that_are_back_now(folder):
    (row,) = lists(folder, back=("a.md", "b.md")).back
    assert D.is_back(here(folder, back=("b.md", "a.md")), row) or \
        D.is_back(here(folder, back=("a.md", "b.md")), row)
    assert not D.is_back(here(folder, back=("a.md", "b.md", "c.md")), row)
    assert not D.is_back(here(folder), row)
