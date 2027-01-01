"""Hub records between benches, case by case: small fleets (tests/fleet) in which each step is
known, with ``core/recordstate`` on the real disk. What a random fleet finds is in
test_record_fleet.py."""

from __future__ import annotations

import json

import pytest

from ferrodac.core import recordmerge as R
from ferrodac.core import recordstate as S
from ferrodac.core.sharedstate import conflicts
from tests.fleet.contents import (
    charts,
    first_record,
    iso,
    marks,
    open_marks,
    panel,
    tokens_of,
)
from tests.fleet.sim import PowerCut, World

MAIN = "layouts/Main.json"


@pytest.fixture
def fleet(tmp_path):
    """``fleet(n, **options)``: n benches on one hub, connected and quiet."""
    worlds = []

    def make(n=3, seed=3, **o):
        w = World(seed, ["1.5"] * n, **{
            "gap": 1, "crash": 0, "midedit": 0, "disk": tmp_path, **o})
        worlds.append(w)
        return w, *w.benches
    yield make
    for w in reversed(worlds):              # (each has patched the disk over the one before)
        w.close()


def change(b, fn, rel=MAIN, tell=True):
    files = dict(b.get())
    doc = json.loads(files[rel])
    fn(doc["layout"]["panels"], doc)
    files[rel] = json.dumps(doc, indent=2).encode()
    b.put(files)
    if tell:
        b.edited()


def title(b, i, text, **k):
    change(b, lambda ps, _d: ps[i].update(title=text), **k)


def add(b, birth, text, **k):
    change(b, lambda ps, _d: ps.append(panel("chart-9", birth, text)), **k)


def rename(b, text):
    b.api("name", text)
    b.edited()


def titles(w):
    """{chart: its title} at the hub, by the text each was born with."""
    out = {}
    for p in charts(json.loads(R.documents(w.hub.rec)[MAIN])):
        assert p["state"]["ylabel"] not in out, "a chart is there twice"
        out[p["state"]["ylabel"]] = p["title"]
    return out


def same(w):
    """Everybody has what the hub has, and there is nothing left to do."""
    return not any(R.news(b.get(), w.hub.rec, True) or b.records.busy or b.records.sent
                   or b.records.own for b in w.benches)


def questions(w):
    return {(rel, m["field"], *sorted(tokens_of(m)))
            for b in w.benches for rel, m in open_marks(b.get())}


BEFORE = {f"bMain{i}": f"tMain{i}" for i in range(1, 5)}


def test_what_a_colleague_takes_back_stays_so(fleet):
    """Deleting a chart that somebody else has just made, or putting an old title back, is an
    edit like any other."""
    w, a, b, _c = fleet()
    add(a, "bNew", "new")
    title(a, 1, "by a")
    w.sim.wait(60)

    def back(panels, _doc):
        panels.pop()
        panels[0]["title"], panels[1]["title"] = "by b", "tMain2"
    change(b, back)
    w.sim.wait(600)
    assert titles(w) == {**BEFORE, "bMain1": "by b"} and same(w)


# --- a question, and its answers ---------------------------------------------------------------------

@pytest.fixture
def asked(fleet):
    """a has renamed a chart that b has deleted. ``late``: c has edited another chart before
    that, and it only gets there after the question."""
    def make(late=False):
        w, a, b, c = fleet()
        a.link.drop()
        title(a, 0, "from a")
        change(b, lambda ps, _d: ps.pop(0))
        if late:
            c.link.drop()
            title(c, 2, "from c, before")
        w.sim.wait(30)
        a.link.connect()
        w.sim.wait(60)
        if late:
            c.link.connect()
            w.sim.wait(60)
            assert titles(w)["bMain3"] == "from c, before"
        assert len(questions(w)) == 1 and same(w) and titles(w)["bMain1"] == "from a"
        assert all(open_marks(x.get()) for x in w.benches)
        return w, a, b, c
    return make


@pytest.mark.parametrize("late", [False, True])
def test_whoever_edits_the_chart_after_the_question_has_answered_it(asked, late):
    w, _a, _b, c = asked(late)
    title(c, 0, "decided")
    w.sim.wait(60)
    assert not questions(w) and titles(w)["bMain1"] == "decided" and same(w)


def test_whoever_deletes_it_too(asked):
    w, _a, b, _c = asked()
    change(b, lambda ps, _d: ps.pop(0))
    w.sim.wait(60)
    assert not questions(w) and "bMain1" not in titles(w) and same(w)


@pytest.mark.parametrize("by", ["a person", "a 1.4.0"])
def test_a_question_that_is_closed_for_the_value_in_force(fleet, by):
    """Somebody keeps it as it is. Or a 1.4.0 that knows no questions writes the layout: then
    nobody has chosen, and the others say so."""
    w, a, b = fleet(2)
    change(a, lambda _ps, doc: doc.update(arrangement={"node": "panel"}))
    w.sim.wait(60)
    title(a, 0, "A")
    title(b, 0, "B")
    w.sim.wait(60)
    (question,) = questions(w)

    def close(_panels, doc):
        del doc["_conflicts"]
        if by == "a 1.4.0":
            del doc["arrangement"]
    change(a, close)
    if by == "a person":                    # (the merge with an edit here is what looks alike)
        title(b, 1, "beside it")
    w.sim.wait(60)
    assert not questions(w) and same(w) and not a.gone
    if by == "a person":
        assert not b.gone and "beside it" in titles(w).values()
    else:                                   # with both values, for the user to look up
        (rel, entry), = b.gone
        assert (rel, entry["field"], *sorted(tokens_of(entry))) == question


# --- whose question it is -----------------------------------------------------------------------------

def with_a_value_of_mine(w):
    """The benches that have the chip for the question in the file they all have. ("You" is the
    PC's name in an entry; or the entry has no name, and the bench has noted it.)"""
    out = []
    for b in w.benches:
        noted = b.store.note("asked") or []
        for rel, m in open_marks(b.get()):
            for c in conflicts.read({"_conflicts": [m]})[m["field"]].claims.values():
                if c.bench == b.name or [rel, m["field"], c.key] in noted:
                    assert c.bench in ("", b.name)
                    out.append(b.name)
    return sorted(out)


@pytest.mark.parametrize("disturbed", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_with_three_pcs_the_two_that_disagree_have_the_question(fleet, seed, disturbed):
    """A hub record does not say who made it. So of the two values one is nameless, and only
    its own bench can tell."""
    w, a, b, c = fleet(seed=seed)
    title(a, 0, "A")
    title(b, 0, "B")
    if disturbed:                           # the third one publishes as well, at the same time
        title(c, 1, "C")
    w.sim.wait(60)
    assert len(questions(w)) == 1 and same(w)
    assert with_a_value_of_mine(w) == sorted((a.name, b.name))
    title(c, 2, "beside it")                # … and it stays like that with the next records
    w.sim.wait(60)
    w.restart(a)                            # … and after a start
    title(c, 3, "and after a start")
    w.sim.wait(60)
    assert len(questions(w)) == 1 and with_a_value_of_mine(w) == sorted((a.name, b.name))
    title(a, 0, "decided")
    w.sim.wait(60)
    assert not questions(w) and not any(x.store.note("asked") for x in w.benches)


# --- a file changes while a record is put in ---------------------------------------------------------

@pytest.mark.parametrize("how", ["held open", "power cut", "power cut on Windows",
                                 "during the merge"])
def test_an_edit_while_a_record_is_taken_in(fleet, how, monkeypatch):
    w, a, b = fleet(2)
    if how == "power cut on Windows":
        monkeypatch.setattr(S, "_names_on_disk", lambda folder: None)
        w.disk.ordered = True
    title(a, 0, "ours")
    w.sim.wait(30)
    a.link.drop()
    title(b, 1, "theirs")
    w.sim.wait(30)
    title(a, 3, "ours, offline")
    if how == "held open":
        a.store.held[MAIN] = w.sim.now + 25
        a.link.connect()
        w.sim.wait(3)
        title(a, 2, "ours, meanwhile")
    elif how.startswith("power cut"):
        put = a.store.put

        def cut(changes):
            if MAIN in changes:             # the journal is there, the file not yet
                a.store.put = put
                raise PowerCut
            return put(changes)
        a.store.put = cut
        a.link.connect()
        while not a.crashes:
            w.sim.step()
        # (Windows may have lost the journal too: then nothing has happened yet)
        assert a.records.busy or w.disk.ordered
        title(a, 2, "ours, meanwhile")
    else:
        put = a.store.put

        def meanwhile(changes):
            if MAIN in changes:
                a.store.put = put
                title(a, 2, "ours, meanwhile")
            return put(changes)
        a.store.put = meanwhile
        a.link.connect()
    w.sim.wait(300)
    assert titles(w) == {"bMain1": "ours", "bMain2": "theirs", "bMain3": "ours, meanwhile",
                         "bMain4": "ours, offline"}
    assert same(w) and not questions(w)


def test_an_edit_while_nothing_is_found_to_publish(fleet, monkeypatch):
    """A Share, in the moment in which the lane has read the files and finds no news. That is
    asked about once more, for the edit came after."""
    w, a, _b = fleet(2)
    real, shared = R.news, []

    def news(files, rec, own=False):
        found = real(files, rec, own)
        if own and not found and not shared:
            shared.append(1)
            change(a, lambda _ps, doc: doc.update(arrangement={
                "format": 1, "areas": {}, "shared_by": "me", "shared_at": "2026-12-25T12:00Z"}))
        return found
    monkeypatch.setattr(R, "news", news)
    a.edited()
    w.sim.wait(3600)
    assert shared and "shared_at" in w.hub.rec["layouts"]["Main"]


# --- what a record puts back ---------------------------------------------------------------------------

def test_an_old_screen_puts_a_title_back(fleet):
    """A 1.4.x saves a layout as it had it on the screen. The record does not say so: the
    value goes, nobody answers, and the bench whose edit it was has it in its list."""
    w, a, b, _c = fleet()
    old = json.loads(w.hub.rec["layouts"]["Main"])
    title(a, 0, "from a")
    w.sim.wait(60)
    old["layout"]["panels"][1]["title"] = "from an old screen"
    sent = w.count["sent"]
    w.hub.publish(b.link, {**w.hub.rec, "version": w.hub.rec["version"] + 1, "layouts": {
        **w.hub.rec["layouts"], "Main": json.dumps(old)}})
    w.sim.wait(600)
    assert titles(w) == {**BEFORE, "bMain2": "from an old screen"} and same(w)
    assert w.count["sent"] == sent and not b.undone
    (_rel, _path, ours, now), = a.undone
    assert (ours, now) == ('"from a"', '"tMain1"')
    assert [row[1]["here"] for row in a.store.note("gone")] == ['"from a"']


def test_what_is_in_the_list_and_what_not(fleet):
    w, a, b = fleet(2)
    add(a, "bNew", "new")
    w.sim.wait(60)
    change(b, lambda ps, _d: ps.pop())      # a colleague deletes what a has made: once
    w.sim.wait(60)
    assert len(a.undone) == 1 and "bNew" not in titles(w)
    for who, text in ((a, "one"), (a, "two"), (b, "three")):    # an ordinary next edit: not
        title(who, 2, text)
        w.sim.wait(60)
    assert len(a.undone) == 1 and titles(w)["bMain3"] == "three" and same(w)


# --- it ends ---------------------------------------------------------------------------------------------

def test_two_sliders_moved_at_once(fleet):
    w, a, b, _c = fleet(slide=1.0)
    sent = w.count["sent"]
    w.slide(a)
    w.slide(b)
    w.sim.wait(3600)
    assert w.count["sent"] - sent <= 4


def test_a_hub_that_takes_nothing(fleet):
    """Full, or of a version that refuses the project: it is asked again and again, more and
    more seldom, and then the edit goes up."""
    w, a, _b = fleet(2, refuse=True)
    title(a, 0, "x")
    w.sim.wait(6 * 3600)
    assert w.count["sent"] <= 90
    w.hub.refuse = False
    w.sim.wait(600)
    assert titles(w)["bMain1"] == "x" and same(w)


def test_records_that_are_sent_again(fleet):
    """The hub starts again, and stamps its records anew."""
    w, a, *_ = fleet()
    title(a, 0, "x")
    w.sim.wait(60)
    sent = w.count["sent"]
    for _ in range(5):
        w.hub.again()
        w.sim.wait(60)
    assert w.count["sent"] == sent and same(w)


def test_the_address_of_the_repository_comes_at_the_same_version(fleet):
    """The hub has made it since."""
    w, *benches = fleet(2)
    sent, new = w.count["sent"], "http://hub/git/new.git"
    w.hub.rec = {**w.hub.rec, "git_remote": new}
    for b in benches:
        b.link.send_down(w.hub.rec)
    w.sim.wait(600)
    assert w.count["sent"] == sent
    for b in benches:
        assert json.loads(b.get()["project.json"])["git_remote"] == new
        assert b.records.note["git_remote"] == new


# --- backup, creation, a lost answer ------------------------------------------------------------------------

def test_nothing_is_merged_before_there_is_a_backup(fleet):
    w, a, b = fleet(2, backup=(5, 30, 1.0))         # it cannot be made
    title(a, 0, "a1")
    w.sim.wait(60)
    assert titles(w)["bMain1"] == "a1"              # to publish needs none,
    title(b, 1, "b1")
    w.sim.wait(60)
    here = json.loads(a.get()[MAIN])["layout"]["panels"]
    assert here[1]["title"] == "b1" and not a.backups       # nor does a record on its own
    a.link.drop()
    title(a, 2, "a2")
    title(b, 3, "b2")
    w.sim.wait(60)
    a.link.connect()
    w.sim.wait(3600)
    here = json.loads(a.get()[MAIN])["layout"]["panels"]
    assert here[3]["title"] == "tMain4" and 5 < a.backups <= 13     # every 5 minutes
    assert "bMain3" in titles(w) and titles(w)["bMain3"] == "tMain3"
    title(a, 2, "a3")
    a.o["backup"] = (5, 30, 0.0)                    # now it can
    w.sim.wait(900)
    assert titles(w) == {"bMain1": "a1", "bMain2": "b1", "bMain3": "a3", "bMain4": "b2"}
    assert same(w)


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("edited, faster", [(False, False), (True, False), (True, True)])
def test_a_project_that_was_made_or_shared_here(fleet, sent, edited, faster):
    """The note is version 0 with an empty record until the hub has answered for the first
    time. (1.4.x leaves it like that without a note of what it has sent.)"""
    w, a, b = fleet(2)
    a.link.drop()
    a.store.write("applied", {"version": 0, "record": {}, **({"app": R.VERSION} if sent else {})})
    if sent:
        a.store.write("sent", w.hub.rec)
    a.start()
    if edited:
        title(a, 0, "mine")
    if faster:
        title(b, 1, "theirs")
    w.sim.wait(60)
    a.link.connect()
    w.sim.wait(60)
    assert titles(w) == {**BEFORE, **({"bMain1": "mine"} if edited else {}),
                         **({"bMain2": "theirs"} if faster else {})}
    assert same(w) and not questions(w)


def lost_answer(w, a):
    """a makes a chart. The hub takes it, and the link breaks before the answer is here."""
    add(a, "bNew", "new")
    taken = w.hub.taken
    while w.hub.taken == taken:
        w.sim.step()
    a.link.drop()
    w.sim.wait(30)


def test_a_new_chart_is_there_once_although_the_answer_was_lost(fleet):
    w, a, b = fleet(2)
    lost_answer(w, a)
    title(b, 0, "by b")
    w.sim.wait(30)
    title(a, -1, "renamed since")
    a.link.connect()
    w.sim.wait(300)
    assert titles(w) == {**BEFORE, "bMain1": "by b", "bNew": "renamed since"} and same(w)


def test_there_are_two_when_a_colleague_has_changed_it_by_then(fleet):
    """A known limit: nothing says that both are the same chart. Nothing is lost by it."""
    w, a, b = fleet(2)
    lost_answer(w, a)
    title(b, -1, "renamed by b")
    w.sim.wait(30)
    a.link.connect()
    w.sim.wait(300)
    now = [p["title"] for p in json.loads(w.hub.rec["layouts"]["Main"])["layout"]["panels"]]
    assert sorted(now[4:]) == ["new", "renamed by b"] and same(w)


def test_the_hub_has_not_taken_what_the_old_version_sent(fleet):
    """An update: 1.4.6 has published at the same moment as a colleague, who was faster."""
    w, a, b = fleet(2)
    a.link.drop()
    add(a, "bNew", "new", tell=False)
    files = a.get()
    doc = json.loads(files["project.json"])
    a.put({**files, "project.json": json.dumps(
        {**doc, "version": a.records.note["version"] + 1}).encode()})
    a.store.write("applied", {"version": 5, "record": first_record()})      # (without "app")
    a.records.link(False)
    title(b, 0, "by b")
    w.sim.wait(30)
    a.restart()
    assert a.records.sent
    a.link.connect()
    w.sim.wait(300)
    assert titles(w) == {**BEFORE, "bMain1": "by b", "bNew": "new"} and same(w)


def test_the_question_stays_a_question_after_a_restart(asked):
    """What is not in a file or a note is gone then, and nobody must take that for an answer."""
    w, a, b, c = asked()
    for x in (a, b, c):
        w.restart(x)
    w.sim.wait(300)
    assert len(questions(w)) == 1 and same(w) and not a.gone + b.gone + c.gone
    assert len(marks(a.get())) == 1 and iso(w.sim.now)
