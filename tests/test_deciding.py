"""A click in the window "Changes to decide" (``choose``, ``choose_again`` and ``keep_all`` of
``core/decisions.py``): what it writes into each kind of file, and when it writes nothing."""

from __future__ import annotations

import errno
import json
import os
import threading
import time
from pathlib import Path

import pytest
from test_decisions import (
    ION,
    MAIN,
    NOW,
    PROCEDURES,
    asked,
    changed,
    here,
    item,
    lists,
    procedures,
    put,
    questions,
    rich,
    sets,
    shows,
    state,
    texts,
    without,
)

from ferrodac.core import decisions as D
from ferrodac.core import gitnotes, layoutsave, projects
from ferrodac.core.projectlock import LockTimeout, project_lock
from ferrodac.core.projects import Project
from ferrodac.core.sharedstate import CONFLICTS, classify, dump
from ferrodac.core.sharedstate.text import read

PROJECT = {"ferrodac_project": 1, "id": "p1", "name": "Coating", "description": "", "version": 7,
           "favorites": {"sources": [], "windows": []}, "created": "2026"}


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    (folder / "layouts").mkdir(parents=True)
    (folder / ".git").mkdir()
    put(folder, "project.json", PROJECT)
    return Project(str(folder))


def ask(project, rel, base, anna, ben):
    put(Path(project.path), rel, asked(rel, base, anna, ben))
    project._load()


def two(project, *edits, rel=MAIN, base=None):
    """Two edits of each of these; the questions."""
    base = base or rich()
    ask(project, rel, base, changed(base, *(a for a, _ in edits)), changed(base, *(b for _, b in edits)))
    return questions(project.path)


def doc(project, rel=MAIN):
    return read((Path(project.path) / rel).read_bytes())[0]


def pick(q, text):
    return next(c.n for c in q.choices if text in c.text)


def choose(project, q, n, name="Anna", **k):
    return D.choose(project, here(project.path, name), q, n, now=NOW, **k)


TITLES = sets("chart-1", title="Main chamber"), sets("chart-1", title="Chamber pressure")


# --- one choice --------------------------------------------------------------------------------

def test_a_value_is_chosen(project):
    [q] = two(project, TITLES)
    d = choose(project, q, pick(q, "Main"))
    assert (d.ok, d.text, d.question, d.chosen, d.again, d.off) == (
        True, "“Main chamber” is in use. It goes to every PC.", None, 0, True, ())
    assert item(doc(project), "chart-1")["title"] == "Main chamber" and questions(project.path) == []
    [trace] = doc(project)[CONFLICTS]
    assert trace["values"] == [{"value": "Main chamber", "by": "Anna", "bench": "ANNA-PC",
                                "at": "2026-12-31T14:00:00Z".replace("14", time.strftime(
                                    "%H", time.gmtime(NOW))), "commit": ""}]
    d = choose(project, q, 1, online=False)
    assert not d.ok and d.question is None and d.text == D.AGAIN, "it is not asked any more"


def test_what_is_in_use_is_confirmed(project):
    [q] = two(project, TITLES)
    was = doc(project)
    d = choose(project, q, q.choices[0].n, online=False)
    assert d.text == "“Chamber pressure” is in use. It goes to every PC when the hub is there again."
    assert {k: v for k, v in doc(project).items() if k != CONFLICTS} == {
        k: v for k, v in was.items() if k != CONFLICTS}


@pytest.mark.parametrize("edits, said", [
    ((state("gauge-8", max=10), state("gauge-8", min=5)), "0 to 10 is in use."),
    ((state("chart-1", logy=False), state("chart-1", logy=None)), "“off” is in use."),
    ((state("slider-11", label="On"), state("slider-11", label="x")), "“On” is in use."),
    ((lambda d: item(d, "gauge-8").pop("group"), sets("gauge-8", group="group-9")),
     "“no group box” is in use."),
    ((shows("gauge-8", f"{ION}/ch2"), shows("gauge-8", "cur/cur1")), "CH2 · Ion gauge is in use."),
    ((state("gas1", mc=128), state("gas1", mc=16)), "Monte-Carlo: 128 is in use.")])
def test_what_is_said_about_it(project, edits, said):
    [q] = two(project, edits)
    assert choose(project, q, 0).text == f"{said} It goes to every PC."


def test_keep_and_delete(project):
    edits = without("gauge-8"), state("gauge-8", max=10.0)
    [q] = two(project, edits)
    d = choose(project, q, pick(q, "Keep"))
    assert (d.ok, d.text, d.again) == (
        True, "The gauge “Chamber” stays. It goes to every PC.", True)
    keep, delete = pick(q, "Keep"), pick(q, "Delete")
    d = D.choose_again(project, here(project.path), q, delete, keep, now=NOW + 60)
    assert (d.ok, d.text, d.again) == (
        True, "The gauge “Chamber” is deleted. It goes to every PC.", False)
    layout = doc(project)["layout"]
    assert "gauge-8" not in json.dumps([layout["panels"], layout["routes"]])
    d = D.choose_again(project, here(project.path), q, keep, delete, now=NOW + 99)
    assert not d.ok and not d.again, "the file no longer has it"


def test_choosing_again(project):
    [q] = two(project, TITLES)
    assert choose(project, q, 0).ok
    d = D.choose_again(project, here(project.path), q, 1, 0, now=NOW)
    assert d.ok and d.again and d.chosen == 1 and "“Chamber pressure”" in d.text
    assert item(doc(project), "chart-1")["title"] == "Chamber pressure"
    put(Path(project.path), MAIN, changed(doc(project), sets("chart-1", title="Third")))
    d = D.choose_again(project, here(project.path), q, 0, 1, now=NOW)
    assert not d.ok and item(doc(project), "chart-1")["title"] == "Third"


def test_choosing_again_when_somebody_else_has_chosen_since(project):
    """Three titles. Ours was chosen here, and then somebody has set his again. That is one of the
    values the card knows, but not the one it says is in use."""
    base, three = rich(), ("of A", "of B", "of C")
    a, b, c = (changed(base, sets("chart-1", title=t)) for t in three)
    put(Path(project.path), MAIN, asked(MAIN, base, read(asked(MAIN, base, a, b))[0], c))
    [q] = questions(project.path)
    of = {t: pick(q, t) for t in three}
    assert choose(project, q, of["of A"]).ok
    again = lambda n, was: D.choose_again(project, here(project.path), q, n, was, now=NOW + 5)  # noqa: E731
    path = Path(project.path) / MAIN
    put(Path(project.path), MAIN, changed(doc(project), sets("chart-1", title="of C")))
    raw = path.read_bytes()
    d = again(of["of B"], of["of A"])
    assert (d.ok, d.text, d.question, d.again) == (
        False, "This was changed after your choice. It stays as it is now.", None, False)
    assert path.read_bytes() == raw
    # what could not be written can be tried again, and it is asked anew when two disagree
    put(Path(project.path), MAIN, changed(doc(project), sets("chart-1", title="of A")))
    with pytest.MonkeyPatch.context() as held:
        held.setattr(layoutsave, "put_file", _refuses(PermissionError(errno.EACCES, "in use")))
        d = again(of["of B"], of["of A"])
    assert (d.ok, d.question, d.again) == (False, None, True) and "another program" in d.text
    assert again(of["of B"], of["of A"]).ok
    put(Path(project.path), MAIN, asked(MAIN, base, b, changed(base, sets("chart-1", title="D"))))
    d = again(of["of A"], of["of B"])
    assert not d.ok and d.question == questions(project.path)[0]


def test_a_choice_that_is_not_possible(project):
    [q] = two(project, (shows("gauge-8", "cur/cur1"), shows("gauge-8", f"{ION}/ch2")))
    put(Path(project.path), MAIN, changed(doc(project), lambda d: d["layout"].update(processors=[])))
    [q] = questions(project.path)
    raw = (Path(project.path) / MAIN).read_bytes()
    assert not choose(project, q, pick(q, "cur1")).ok and not choose(project, q, 7).ok
    assert (Path(project.path) / MAIN).read_bytes() == raw


# --- every kind of file -------------------------------------------------------------------------

@pytest.mark.parametrize("rel, base, anna, ben, where", [
    ("project.json", PROJECT, {"name": "Anna's"}, {"name": "Ben's"}, lambda d: d["name"]),
    ("project.json", PROJECT, {"span": {"t0": 1.7e9, "t1": None}}, {"span": {"t0": 1.6e9, "t1": 1.7e9}},
     lambda d: d["span"]),
    ("sources.json", {"sources": [{"key": "x/1"}]}, {"sources": []},
     {"sources": [{"key": "x/1"}, {"key": "x/2"}]}, lambda d: d["sources"]),
    ("source_names.json", {"names": {"x/1": "P"}}, {"names": {}}, {"names": {"x/1": "Q"}},
     lambda d: d["names"])])
@pytest.mark.parametrize("n", [0, 1])
def test_every_kind_of_file(project, rel, base, anna, ben, where, n):
    sides = [{**base, **s} for s in (anna, ben)]
    ask(project, rel, base, *sides)
    [q] = questions(project.path)
    assert choose(project, q, n).ok
    after = doc(project, rel)
    assert where(after) == where(sides[n]) and questions(project.path) == []
    assert where(after) == where(json.loads((Path(project.path) / rel).read_bytes().decode()))
    if rel == "project.json":
        assert project.name == after["name"] and after["version"] == 7, "in memory as well"


def test_line_ends_stay_as_they_are(project):
    for rel, base, edits in ((MAIN, rich(), TITLES), (
            "source_names.json", {"names": {}}, [lambda d, n=n: d["names"].update(x=n) for n in "AB"])):
        path = Path(project.path) / rel
        for ends in (b"\n", b"\r\n"):
            two(project, edits, rel=rel, base=base)
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", ends))
            q = next(q for q in questions(project.path) if q.rel == rel)
            assert choose(project, q, 0).ok
            raw = path.read_bytes()
            assert raw.count(b"\r\n") == (raw.count(b"\n") if ends == b"\r\n" else 0) and raw.count(b"\n") > 3
        path.unlink()


# --- procedures: the one click that could move hardware -------------------------------------------

class Runner:
    """Which procedures are switched on on this PC (``ProcedureRunner.switched_on``)."""

    def __init__(self, path, *on):
        self.path, self.on, self.calls = path, set(on), []

    def switch_off(self, ids):
        self.calls.append((ids, self.path.read_bytes()))
        was = [i for i in ids if i in self.on]
        self.on -= set(ids)
        return was


OTHER = procedures()["instances"][0] | {"id": "pr2", "name": "Vent"}


@pytest.mark.parametrize("anna, ben, wanted, again, off", [
    # the other script is what runs with its settings: not because of this click
    (procedures(OTHER, file="a.py"), procedures(OTHER, file="b.py"), 0, 1, ["Pump-down"]),
    (procedures(OTHER, template="a"), procedures(OTHER, template="b"), 0, 1, ["Pump-down"]),
    (procedures(OTHER, file="a.py"), procedures(OTHER, file="b.py"), 1, 0, []),
    # it was deleted, and comes back
    ({"version": 1, "instances": [OTHER]}, procedures(OTHER, params={"limit": 1}), 1, 0, ["Pump-down"]),
    ({"version": 1, "instances": [OTHER]}, procedures(OTHER, params={"limit": 1}), 0, 1, []),
    (procedures(OTHER, params={"limit": 2}), {"version": 1, "instances": [OTHER]}, 0, 1, ["Pump-down"]),
    # the same script, with other numbers or channels: as the exchange with the hub does it
    (procedures(OTHER, params={"limit": 1}), procedures(OTHER, params={"limit": 2}), 0, 1, []),
    (procedures(OTHER, name="A"), procedures(OTHER, name="B"), 0, 1, []),
    (procedures(OTHER, bindings={"p": "x/1"}), procedures(OTHER, bindings={"p": "x/2"}), 0, 1, []),
    (procedures(OTHER, watch="live"), procedures(OTHER, watch={"t0": 1.7e9, "t1": None}), 0, 1, [])])
def test_what_a_choice_starts_is_switched_off_before(project, anna, ben, wanted, again, off):
    """A procedure that is switched on and comes back, or gets another script, would run at
    once. It is off before the file says so, and the card names it."""
    ask(project, PROCEDURES, procedures(OTHER), anna, ben)
    path = Path(project.path) / PROCEDURES
    [q] = questions(project.path)
    runner, before = Runner(path, "pr1", "pr2"), path.read_bytes()
    d = choose(project, q, wanted, switch_off=runner.switch_off)
    assert d.ok and [*d.off] == off and d.again
    assert runner.on == ({"pr2"} if off else {"pr1", "pr2"}), "the other one runs on"
    assert all(raw == before for _, raw in runner.calls), "first off, then the file"
    there = {i["id"]: i for i in doc(project, PROCEDURES)["instances"]}
    assert there.get("pr1") == {i["id"]: i for i in (anna, ben)[wanted]["instances"]}.get("pr1")
    # and with the other choice after it
    runner = Runner(path, "pr1", "pr2")
    before = path.read_bytes()
    d = D.choose_again(project, here(project.path), q, again, wanted, now=NOW,
                       switch_off=runner.switch_off)
    there = {i["id"]: i for i in doc(project, PROCEDURES)["instances"]}
    assert d.ok and there.get("pr1") == {i["id"]: i for i in (anna, ben)[again]["instances"]}.get("pr1")
    was, now = (json.loads(raw)["instances"] for raw in (before, path.read_bytes()))
    script = [next(((i["file"], i["template"]) for i in v if i["id"] == "pr1"), None) for v in (was, now)]
    assert ("pr1" in runner.on) == (script[1] in (None, script[0]))
    assert all(raw == before for _, raw in runner.calls) and "pr2" in runner.on


def test_what_is_said_of_a_procedure_that_comes_back(project):
    ask(project, PROCEDURES, procedures(), {"version": 1, "instances": []}, procedures(name="X"))
    [q] = questions(project.path)
    assert choose(project, q, 1).text == "The procedure “X” is there again, switched off. It goes to every PC."
    assert D.choose_again(project, here(project.path), q, 0, 1, now=NOW).text.startswith(
        "The procedure “X” stays deleted")


def test_it_stays_off_when_the_file_could_not_be_written(project, monkeypatch):
    ask(project, PROCEDURES, procedures(), procedures(file="a.py"), procedures(file="b.py"))
    [q] = questions(project.path)
    runner = Runner(Path(project.path) / PROCEDURES, "pr1")
    monkeypatch.setattr(layoutsave, "put_file", _refuses(PermissionError(errno.EACCES, "in use")))
    d = choose(project, q, 0, switch_off=runner.switch_off)
    assert (d.ok, d.text, d.question, d.off) == (
        False, "Not done: another program has “instances.json” open.", q, ("Pump-down",))


# --- what is not done -----------------------------------------------------------------------------

def _refuses(exc):
    def put_file(*_a, **_k):
        raise exc
    return put_file


@pytest.mark.parametrize("exc, said", [
    (PermissionError(errno.EACCES, "in use"), "Not done: another program has “Bakeout” open."),
    (layoutsave.StillChanging("x"), "Not done: another program has “Bakeout” open."),
    (OSError(errno.ENOSPC, "No space left on device"),
     "Not done: “Bakeout” could not be written (No space left on device).")])
def test_a_file_that_cannot_be_written(project, monkeypatch, exc, said):
    [q] = two(project, TITLES)
    raw = (Path(project.path) / MAIN).read_bytes()
    monkeypatch.setattr(layoutsave, "put_file", _refuses(exc))
    d = choose(project, q, 0)
    assert (d.ok, d.text, d.question) == (False, said, q)
    d = D.keep_all(project, here(project.path), [q], now=NOW)[q.id]
    assert (d.ok, d.text, d.question) == (False, said, q)
    assert (Path(project.path) / MAIN).read_bytes() == raw


def test_a_layout_that_is_gone_or_broken(project):
    [q] = two(project, TITLES)
    path = Path(project.path) / MAIN
    path.write_bytes(b"{")
    assert choose(project, q, 0).text == "Not done: “Bakeout” cannot be read."
    path.unlink()
    d = choose(project, q, 0)
    assert (d.ok, d.text, d.question) == (False, "This layout is not there any more.", None)
    assert D.choose_again(project, here(project.path), q, 0, 1).text == d.text
    assert D.keep_all(project, here(project.path), [q])[q.id].text == d.text


def test_somebody_was_faster(project):
    """The card's entry is not open any more as the person has seen it: nothing is decided,
    and the card gets the question as it is now."""
    [q] = two(project, TITLES)
    path = Path(project.path) / MAIN
    newer = asked(MAIN, rich(), changed(rich(), TITLES[0]), changed(rich(), sets("chart-1", title="Third")))
    path.write_bytes(newer)
    d = choose(project, q, 0)
    assert (d.ok, d.text) == (False, "Somebody has just changed this. Please look again.")
    assert d.question == questions(project.path)[0] != q and "“Third”" in texts(d.question)
    assert path.read_bytes() == newer
    d = D.choose(project, here(project.path, "Ben"), q, 0)
    assert d.text == "You have changed this since. Please choose again.", "the new value is Ben's"


def test_what_was_typed_last_is_saved_first(project):
    [q] = two(project, TITLES, (sets("bars-7", title="x"), sets("bars-7", title="y")))[:1]
    path, saves = Path(project.path) / MAIN, []

    def save(edit=None, works=True):
        def saved():
            saves.append(1)
            if edit is not None:
                put(Path(project.path), MAIN, changed(doc(project), edit))
            return works
        return saved
    me = here(project.path, open_layout=MAIN)
    d = D.choose(project, me, q, 0, save=save(works=False))
    assert (d.ok, d.text, d.question) == (
        False, "Not done: your last change could not be saved. Try again.", q)
    assert not D.keep_all(project, me, [q], save=save(works=False))[q.id].ok
    assert len(questions(path.parent.parent)) == 2
    d = D.choose(project, me, q, 0, save=save(sets("gauge-8", title="Typed")))
    assert d.ok and item(doc(project), "gauge-8")["title"] == "Typed"
    [q] = questions(project.path)
    d = D.choose(project, me, q, 0, save=save(lambda d: (
        sets("bars-7", title="typed")(d), d.pop(CONFLICTS))))
    assert (d.ok, d.text, d.question) == (False, "You have changed this since. Please choose again.", None)
    n = len(saves)
    D.choose(project, here(project.path, open_layout="layouts/Other.json"), q, 0, save=save())
    assert len(saves) == n, "another layout: there is nothing typed"


# --- a whole layout ---------------------------------------------------------------------------------

def whole(project):
    ask(project, MAIN, rich(), None, changed(rich(), TITLES[1]))
    return questions(project.path)[0]


def test_a_whole_layout_is_kept_or_deleted(project):
    q = whole(project)
    d = choose(project, q, pick(q, "Keep"))
    assert (d.ok, d.text, d.again) == (True, "The layout “Bakeout” stays. It goes to every PC.", False)
    assert (Path(project.path) / MAIN).exists() and questions(project.path) == []
    q = whole(project)
    d = choose(project, q, pick(q, "Delete"))
    assert (d.ok, d.text, d.again) == (True, "The layout “Bakeout” is deleted. It goes to every PC.", False)
    assert not (Path(project.path) / MAIN).exists()
    assert gitnotes.marks(project.path) == {MAIN}, "a person has deleted it: it is for everybody"


def test_a_layout_is_only_deleted_as_it_was_seen(project):
    q = whole(project)
    asked_since = doc(project)
    asked_since[CONFLICTS][0]["values"][1]["at"] = "2026-12-31T20:00:00Z"
    put(Path(project.path), MAIN, asked_since)
    d = choose(project, q, pick(q, "Delete"))
    assert not d.ok and d.question is not None and (Path(project.path) / MAIN).exists()
    names = []
    d = choose(project, d.question, pick(q, "Delete"), delete_layout=names.append)
    assert names == ["Bakeout"] and not d.ok and "another program has “Bakeout” open" in d.text
    d = D.choose_again(project, here(project.path), d.question, pick(q, "Delete"), pick(q, "Keep"))
    assert not d.ok and (Path(project.path) / MAIN).exists()


# --- all of them -------------------------------------------------------------------------------------

def test_keep_all_writes_each_file_once(project, monkeypatch):
    two(project, TITLES, (without("gauge-8"), state("gauge-8", max=10.0)), (
        sets("bars-7", title="x"), sets("bars-7", title="y")))
    ask(project, PROCEDURES, procedures(), {"version": 1, "instances": []}, procedures(name="X"))
    ask(project, "project.json", PROJECT, {**PROJECT, "name": "A"}, {**PROJECT, "name": "B"})
    every, before = questions(project.path), {r: doc(project, r) for r in (MAIN, PROCEDURES)}
    assert len(every) == 5
    strange = {"field": "layout/panels[chart-1]/title/zoom", "label": "Zoom", "values": [
        {"value": n, "at": f"2027-03-01T10:00:0{n}Z"} for n in (0, 1)], "in_force": 1}
    put(Path(project.path), MAIN, changed(before[MAIN], lambda d: d[CONFLICTS].append(strange)))
    writes, put_file = [], projects.put_file
    for module in (layoutsave, projects):
        monkeypatch.setattr(module, "put_file", lambda path, raw: (
            writes.append(os.path.basename(path)), put_file(path, raw))[1])
    every = questions(project.path)
    done = D.keep_all(project, here(project.path), every, now=NOW)
    assert sorted(writes) == ["Bakeout.json", "instances.json", "project.json"]
    assert done.keys() == {q.id for q in every}
    for q in every:
        d, used = done[q.id], q.choices[0]
        if "zoom" in q.entry["field"]:
            assert (d.ok, d.text) == (False, "This needs a newer ferroDAC.")
        else:
            assert d.ok and d.chosen == used.n and d.again, d
    left = questions(project.path)
    assert [q.entry["field"] for q in left] == [strange["field"]]
    for rel, was in before.items():
        assert {k: v for k, v in doc(project, rel).items() if k != CONFLICTS} == {
            k: v for k, v in was.items() if k != CONFLICTS}
    assert D.keep_all(project, here(project.path), left)[left[0].id].question is not None
    assert D.keep_all(project, here(project.path), []) == {} and len(writes) == 3


def test_keep_all_leaves_what_has_changed(project):
    first, second = two(project, TITLES, (sets("bars-7", title="x"), sets("bars-7", title="y")))
    put(Path(project.path), MAIN, changed(doc(project), lambda d: (
        sets("bars-7", title="typed")(d), d[CONFLICTS].pop(0))))
    done = D.keep_all(project, here(project.path), [first, second])
    assert sorted(d.ok for d in done.values()) == [False, True]
    assert item(doc(project), "bars-7")["title"] == "typed"


def test_forty_questions_in_a_large_layout_are_kept_without_a_wait(project):
    base = rich()
    base["layout"]["panels"] += [{"id": f"chart-{n}", "kind": "chart", "title": f"T{n}", "state": {
        "ylabel": "", "show_sigma": False, "sigma_k": 1.0}} for n in range(100, 200)]
    edits = [(sets(f"chart-{n}", title="A"), sets(f"chart-{n}", title="B")) for n in range(100, 140)]
    every = two(project, *edits, base=base)
    assert len(every) == 40
    t = time.perf_counter()
    done = D.keep_all(project, here(project.path), every, now=NOW)
    took = time.perf_counter() - t
    assert all(d.ok for d in done.values()) and questions(project.path) == []
    assert took < 1.0, f"{took:.2f} s on the window's thread"


# --- what has become of a question -----------------------------------------------------------------------

def test_who_has_decided_it(project):
    every = two(project, TITLES, (without("gauge-8"), state("gauge-8", max=10.0)))
    me = here(project.path)
    assert D.ended(me, every) == {}
    title, gauge = sorted(every, key=lambda q: bool(q.item))
    assert choose(project, title, 0, "Cleo").ok and choose(project, gauge, pick(gauge, "Keep")).ok
    assert D.ended(me, every) == {
        title.id: "✓  Cleo · CLEO-PC has chosen “Main chamber”.",
        gauge.id: "✓  You have kept the gauge “Chamber”."}


def test_a_question_that_ended_because_the_thing_is_gone(project):
    """Nobody has to have decided that: no tick. The layout can have another name."""
    every = two(project, TITLES, (without("gauge-8"), state("gauge-8", max=10.0)))
    me = here(project.path)
    title, gauge = sorted(every, key=lambda q: bool(q.item))
    whole_file = doc(project)
    put(Path(project.path), MAIN, {k: v for k, v in changed(
        whole_file, without("gauge-8"), without("chart-1")).items() if k != CONFLICTS})
    assert D.ended(me, every) == {title.id: "This is not there any more.",
                                  gauge.id: "The gauge “Chamber” is not there any more."}
    put(Path(project.path), MAIN, {k: v for k, v in whole_file.items() if k != CONFLICTS})
    assert D.ended(me, every) == {}, "they are there, and nobody knows how it ended"
    project.rename_layout("Bakeout", "Survey")
    assert D.ended(me, every) == dict.fromkeys(
        (title.id, gauge.id), "This layout is not there any more.")


# --- Project.change_file ----------------------------------------------------------------------------------

def test_change_file(project):
    put(Path(project.path), "source_names.json", {"later": 1, "names": {}})
    assert project.change_file("source_names.json", lambda d: {**d, "names": {"x": "Oven"}}) is True
    assert doc(project, "source_names.json") == {"later": 1, "names": {"x": "Oven"}}
    assert project.source_names() == {"x": "Oven"}
    assert project.change_file("source_names.json", lambda d: None) is False
    assert project.change_file("project.json", lambda d: {**d, "name": "New"}) is True
    assert project.name == "New" and doc(project, "project.json")["modified"]
    assert project.change_file("project.json", lambda d: d.clear()) is False
    assert doc(project, "project.json")["name"] == "New", "what it did to its copy does not count"
    with pytest.raises(FileNotFoundError):
        project.change_file(MAIN, lambda d: d)
    with pytest.raises(ValueError):
        project.change_file("README.md", lambda d: d)
    put(Path(project.path), "sources.json", b"[1]")
    with pytest.raises(ValueError):
        project.change_file("sources.json", lambda d: d)


@pytest.mark.parametrize("rel", ["project.json", "sources.json", "procedures/instances.json"])
def test_change_file_keeps_everybody_else_out_of_the_project(project, rel):
    """A colleague's record goes into the folder under the lock of the project, wherever in it
    the file is."""
    path = project.file_path(rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{}")
    held = []

    def another():
        try:
            with project_lock(project.path).hold("a record", timeout=0):
                held.append(False)
        except LockTimeout:
            held.append(True)

    def change(doc):
        t = threading.Thread(target=another)
        t.start()
        t.join()
        return None
    project.change_file(rel, change)
    assert held == [True]


def test_change_file_begins_again_when_somebody_else_has_written(project):
    path = put(Path(project.path), "sources.json", dump(classify("sources.json"), {"sources": []}))
    seen = []

    def change(d):
        seen.append(d)
        if len(seen) == 1:
            path.write_text(json.dumps({"sources": [{"key": "theirs"}]}))
        return {"sources": [*d["sources"], {"key": "mine"}]}
    assert project.change_file("sources.json", change)
    assert project.sources() == [{"key": "theirs"}, {"key": "mine"}] and len(seen) == 2

    def always(d):
        path.write_text(json.dumps({"sources": [{"key": str(time.perf_counter())}]}))
        return {"sources": []}
    with pytest.raises(layoutsave.StillChanging):
        project.change_file("sources.json", always)
    assert lists(project.path).count == 0
