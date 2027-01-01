"""core.layoutsave: what a save writes into a layout file that others change too (DESIGN
§8.5.4). Pure; the same in real windows is tests/test_layout_merging_save.py."""
import copy
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from ferrodac.core import layoutsave as ls
from ferrodac.core.layoutbase import BASE_KEY, base_note, read_base, reopen_choice, safe_canonical
from ferrodac.core.projectlock import project_lock
from ferrodac.core.projects import json_bytes
from ferrodac.core.sharedstate import CONFLICTS, Side, open_conflicts

ME = Side(by="B", bench="bench-B")
NOW = 1_800_000_000.0
PATH = os.path.join("project", "layouts", "Main.json")


def chart(n, title=None, **state):
    return {"id": f"chart-{n}", "kind": "chart", "title": title or f"t{n}",
            **({"state": state} if state else {})}


def doc(*panels, marks=(), **more):
    out = {"version": 1, "devices": [], "layout": {
        "panels": list(panels), "detectors": [], "processors": [], "routes": {},
        "default_sink": "chart-1"}, **more}
    return {**out, CONFLICTS: list(marks)} if marks else out


class Screen:
    """A dashboard that is open on ``file`` (a dict with one entry, the document)."""

    def __init__(self, file):
        self.file = file
        self.open()

    def open(self):
        self.layout = copy.deepcopy(self.file["doc"]["layout"])
        self.seen = ls.Seen.of(PATH, self.layout, ls.marks_of(self.file["doc"]))
        return self

    def panel(self, n):
        return next(p for p in self.layout["panels"] if p["id"] == f"chart-{n}")

    def delete(self, n):
        self.layout["panels"].remove(self.panel(n))

    def save(self, at=NOW, written=NOW - 60):
        was = self.file["doc"]
        got = ls.merged(PATH, was, self.seen, self.layout, ls.sides(ME, was, written, at, 7), "Main")
        self.seen = got.seen
        if got.layout is None:
            self.file["doc"] = None
        else:
            self.file["doc"] = ls.with_marks(
                {**(was or doc()), "layout": copy.deepcopy(got.layout)}, got.marks)
        return got


def titles(file):
    return {p["id"][len("chart-"):]: p["title"] for p in file["doc"]["layout"]["panels"]}


def asked(file):
    """{panel: the values} of the open questions."""
    return {m["field"].partition("[chart-")[2].partition("]")[0] or m["field"]:
            sorted(str(v.get("value", "deleted" if v.get("deleted") else "kept"))
                   for v in m["values"])
            for m in open_conflicts(ls.SCHEMA, file["doc"])}


@pytest.fixture
def file():
    return {"doc": doc(chart(1), chart(2), chart(3))}


# --- the merge ---------------------------------------------------------------------------------

def test_a_save_writes_what_was_changed_here_and_leaves_the_rest(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.layout["panels"].append(chart(4, "new by A"))
    a.save()
    for title in ("B2", "B3", "B4"):            # b is behind, and stays so
        b.panel(2)["title"] = title
        got = b.save()
        assert titles(file) == {"1": "A1", "2": title, "3": "t3", "4": "new by A"}
        assert not got.asked and not asked(file)
    assert b.panel(1)["title"] == "t1", "a save does not change the screen"
    a.save()                                    # and nobody takes the other's back later
    assert titles(file) == {"1": "A1", "2": "B4", "3": "t3", "4": "new by A"}


def test_the_same_value_changed_on_both_sides_counts_here_and_the_other_is_kept(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save()
    b.panel(1)["title"] = "Pres"                # typed in two goes, with a save in between
    got = b.save(at=NOW + 2, written=NOW)
    assert titles(file)["1"] == "Pres" and asked(file) == {"1": ["A1", "Pres"]}
    assert [m["field"] for m in got.asked] == ["layout/panels[chart-1]/title"]
    b.panel(1)["title"] = "Pressure"
    got = b.save(at=NOW + 4, written=NOW + 2)
    assert titles(file)["1"] == "Pressure" and asked(file) == {"1": ["A1", "Pressure"]}, \
        "it was raised after this screen was opened, so an edit does not answer it"
    assert not got.asked, "and it is said once"


def test_whoever_has_seen_a_question_answers_it_by_setting_the_value(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save()
    b.panel(1)["title"] = "B1"
    b.save(at=NOW + 2, written=NOW)
    a.open()
    assert a.panel(1)["title"] == "B1"
    a.panel(1)["title"] = "both agree"
    a.save(at=NOW + 4, written=NOW + 2)
    assert asked(file) == {} and titles(file)["1"] == "both agree"
    a.panel(1)["title"] = "B1"                  # the value that was in force before
    a.save(at=NOW + 6, written=NOW + 4)
    assert asked(file) == {}, "a decided question does not come back"
    b.panel(2)["title"] = "B2"                  # b still shows the value of before
    b.save(at=NOW + 8, written=NOW + 6)
    assert asked(file) == {} and titles(file) == {"1": "B1", "2": "B2", "3": "t3"}


def test_an_answer_by_somebody_who_shows_an_older_value_is_a_third_opinion(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save()
    b.panel(1)["title"] = "B1"
    b.save(at=NOW + 2, written=NOW)
    a.panel(1)["title"] = "A2"                  # a does not know of B1
    a.save(at=NOW + 4, written=NOW + 2)
    assert asked(file) == {"1": ["A2", "B1"]}, "A1 was a's own value"


def test_deleted_there_and_changed_here_comes_back_and_asks_once(file):
    a, b = Screen(file), Screen(file)
    a.delete(2)
    a.save()
    b.panel(1)["title"] = "B1"
    b.save()
    assert titles(file) == {"1": "B1", "3": "t3"}, "that b still shows it brings nothing back"
    b.panel(2)["title"] = "B2"
    assert len(b.save(at=NOW + 2, written=NOW).asked) == 1
    assert titles(file)["2"] == "B2" and asked(file) == {"2": ["deleted", "kept"]}
    b.panel(3)["title"] = "B3"
    assert not b.save(at=NOW + 4, written=NOW + 2).asked


def test_deleted_here_and_changed_there_stays_in_the_file_and_asks(file):
    a, b = Screen(file), Screen(file)
    a.panel(2)["title"] = "A2"
    a.save()
    b.delete(2)
    assert len(b.save(at=NOW + 2, written=NOW).asked) == 1
    assert titles(file)["2"] == "A2" and asked(file) == {"2": ["deleted", "kept"]}
    b.panel(1)["title"] = "B1"
    assert not b.save(at=NOW + 4, written=NOW + 2).asked
    assert titles(file) == {"1": "B1", "2": "A2", "3": "t3"}
    b.open().delete(2)                          # now it was seen
    b.save(at=NOW + 6, written=NOW + 4)
    assert titles(file) == {"1": "B1", "3": "t3"} and asked(file) == {}


def test_a_deleted_layout_comes_back_only_with_an_edit(file):
    b = Screen(file)
    file["doc"] = None
    assert b.save().layout is None
    b.panel(1)["title"] = "B1"
    got = b.save()
    assert titles(file)["1"] == "B1" and len(got.asked) == 1
    b.panel(1)["title"] = "B2"
    assert not b.save(at=NOW + 2, written=NOW).asked


def test_who_has_seen_that_a_layout_was_deleted_and_goes_on_with_it_keeps_it(file):
    """That question has no value to set: any change of the layout answers it."""
    a, b = Screen(file), Screen(file)
    file["doc"] = None
    b.panel(1)["title"] = "B1"
    b.save()
    b.panel(1)["title"] = "B2"                  # b has not seen it
    b.save(at=NOW + 2, written=NOW)
    assert asked(file) == {"": ["deleted", "kept"]}
    b.open().save(at=NOW + 4, written=NOW + 2)
    assert asked(file), "looking at it is no answer"
    a.open()
    for screen, n in ((b, 2), (a, 3)):          # a has opened it too, and says the same later
        screen.panel(n)["title"] = "kept"
        got = screen.save(at=NOW + 6, written=NOW + 4)
        assert asked(file) == {} and not got.asked and got.seen.marks == ()
    # deleted once more, which nobody has seen: a question of its own
    a.open()
    file["doc"] = None
    b.panel(1)["title"] = "B3"
    assert len(b.save(at=NOW + 8, written=None).asked) == 1
    b.panel(1)["title"] = "B4"
    b.save(at=NOW + 9, written=NOW + 8)
    assert asked(file) == {"": ["deleted", "kept"]}


def test_a_later_question_about_the_whole_layout_stays(file):
    b = Screen(file)
    file["doc"] = None
    b.panel(1)["title"] = "B1"
    b.save()
    b.open()
    file["doc"] = copy.deepcopy(file["doc"])    # (deleted again, and again somebody went on)
    file["doc"][CONFLICTS][0]["values"][0]["at"] = "2027-02-01T00:00:00Z"
    b.panel(1)["title"] = "B2"
    assert not b.save(at=NOW + 2, written=NOW).asked and asked(file) == {"": ["deleted", "kept"]}
    b.open().panel(1)["title"] = "B3"
    b.save(at=NOW + 4, written=NOW + 2)
    assert asked(file) == {}


def test_without_a_base_the_file_gets_the_whole_screen(file):
    """As up to 1.4.6. Another file's base is none."""
    marks = [{"field": "f"}]
    old = {**file["doc"], CONFLICTS: marks}
    new = doc(chart(9))["layout"]
    for seen in (None, ls.Seen.of(os.path.join("project", "layouts", "Other.json"), new)):
        got = ls.merged(PATH, old, seen, new, ls.sides(ME, old, None, NOW, 1), "Main")
        assert (got.layout, got.marks, got.asked) == (new, marks, [])
        assert got.seen == ls.Seen.of(PATH, new, marks)


def test_every_other_key_of_the_file_is_the_file_s(file):
    b = Screen(file)
    more = {"arrangement": {"later": 1}, "dock": {"workspace": "x"}, "foreign": 5,
            "devices": [{"uuid": "u"}]}
    file["doc"] = {**file["doc"], **more, "panel_order": {"chart-1": ["a", "b"]}}
    b.panel(1)["title"] = "B1"
    assert not b.save().asked
    assert {k: file["doc"][k] for k in more} == more
    keys = list(ls.with_marks({"arrangement": 1, "layout": 2, "x": 3}, [{"field": "f"}]))
    assert keys[-1] == "arrangement", "a Share and an edit stay apart for git"


def test_the_file_gets_the_order_of_the_screen(file):
    """An import puts the panels of a group last, so a screen can have another order than its
    file without an edit. A file that kept its own would look like a colleague's version."""
    def import_():
        b = Screen(file)
        b.layout["panels"] = [b.panel(n) for n in (1, 3, 2)]
        b.seen = ls.Seen.of(PATH, b.layout)
        return b
    b = import_()
    b.panel(1)["title"] = "B1"
    b.layout["panels"].append(chart(4))
    b.save()
    assert file["doc"]["layout"] == b.layout
    file["doc"]["layout"]["panels"].insert(1, chart(5, "A's"))
    b.panel(1)["title"] = "B1 again"
    b.save()
    assert list(titles(file)) == ["1", "5", "3", "2", "4"] and not asked(file)


@pytest.mark.parametrize("panels", [None, 5, ["x"], [{"id": ["x"]}]])
def test_an_order_that_nobody_can_read_is_left_alone(file, panels):
    broken = {**file["doc"]["layout"], "panels": panels}
    assert ls._ordered_as({"layout": broken}, file["doc"]["layout"]) == file["doc"]["layout"]
    assert ls._ordered_as(file["doc"], broken) == broken
    assert ls._ordered_as({"layout": 5}, file["doc"]["layout"]) == file["doc"]["layout"]


def test_a_chart_with_a_new_id_is_found_again():
    """Two old versions both add "chart-5". The merge of the records gives one of them another
    id while this screen shows it under the old one."""
    file = {"doc": doc(chart(1), chart(5, "by X", y=1))}
    b = Screen(file)
    moved = {**chart(5, "by X", y=1), "id": "chart-ua4d79c70dc"}
    file["doc"] = doc(chart(1), chart(5, "by Y", y=2), moved)
    b.panel(5)["title"] = "by X, edited by B"
    got = b.save()
    assert {p["id"]: p["title"] for p in file["doc"]["layout"]["panels"]} == {
        "chart-1": "t1", "chart-5": "by Y", "chart-ua4d79c70dc": "by X, edited by B"}
    assert not got.asked


def test_the_screen_s_change_counts_whatever_the_clocks_say(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save(at=NOW + 90_000)                     # a's clock is a day ahead
    b.panel(1)["title"] = "B1"
    b.save(at=NOW, written=NOW + 90_000)
    assert titles(file)["1"] == "B1"
    c = Screen(file)                            # now a question has that time in it as well
    c.panel(1)["title"] = "C1"
    c.save(at=NOW + 1, written=NOW + 1)
    assert titles(file)["1"] == "C1" and asked(file) == {}


def test_sides():
    me, other = ls.sides(ME, None, None, NOW, 7)
    assert (me.at, me.by, me.version) == (NOW, "B", "1.5.0")
    assert (other.at, other.ref, other.by, other.version) == (NOW - 1, "v7", "", None)
    at = datetime.fromtimestamp(NOW + 50, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    marks = [{"field": "x", "values": [{"value": 1, "at": at}, {"at": "yesterday"}, 5]}, 7,
             {"field": "y", "values": None}]
    me, other = ls.sides(ME, {CONFLICTS: marks}, NOW + 20, NOW, 7)
    assert me.at == NOW + 51 and other.at == NOW - 1


# --- keys only an old version writes ------------------------------------------------------------

def test_the_cursors_of_an_old_layout_go_to_the_processors():
    old = doc(chart(1))
    old["layout"]["cursors"] = [{"id": "cur-1", "source": "rga/s", "mz": 28.0, "name": "N2"}]
    old["layout"]["markers"] = [{"t": 1}]
    b = Screen({"doc": old})
    # the import has made a processor of it, and the export says so
    b.layout.pop("cursors")
    b.layout["processors"] = [{"kind": "cursor", "id": "cur-1", "input": "rga/s", "state": {
        "mz": 28.0, "name": "N2", "mode": "peak", "width": 1.0}}]
    b.seen = ls.Seen.of(PATH, b.layout)
    b.panel(1)["title"] = "B1"
    assert not b.save().asked
    kept = b.file["doc"]["layout"]
    assert "cursors" not in kept and kept["processors"] == b.layout["processors"]
    assert kept["markers"] == [{"t": 1}], "the tags in it may be nowhere else"
    b.layout["processors"][0]["state"]["name"] = "Nitrogen"
    b.save()
    assert b.file["doc"]["layout"]["processors"][0]["state"]["name"] == "Nitrogen"


@pytest.mark.parametrize("cursors", [5, [5], [{"id": "cur-1"}], None])
def test_cursors_nobody_can_read_stay(cursors):
    old = doc(chart(1))
    old["layout"]["cursors"] = cursors
    assert ls.without_legacy_keys(old) is old
    assert ls.without_legacy_keys({"layout": cursors}) == {"layout": cursors}
    assert ls.without_legacy_keys(None) is None


# --- the file changes while it is merged ---------------------------------------------------------

def test_a_change_that_arrives_during_the_merge_is_merged_too(tmp_path):
    path = str(tmp_path / "layouts" / "Main.json")
    writes = iter([b"by a worker", b"by a worker again"])
    seen = []

    def make():
        seen.append(ls.file_bytes(path))
        for raw in writes:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(raw)
            break
        return b"made of " + (seen[-1] or b"nothing"), len(seen)
    assert ls.replace_file(path, make) == 3
    assert ls.file_bytes(path) == b"made of by a worker again"


def test_after_three_changes_nothing_is_written(tmp_path):
    path = str(tmp_path / "Main.json")
    n = iter(range(100))

    def make():
        with open(path, "w") as fh:
            fh.write(str(next(n)))
        return b"mine", None
    with pytest.raises(ls.StillChanging):
        ls.replace_file(path, make)
    assert ls.file_bytes(path) == b"2"


def test_the_lock_is_waited_for_once(tmp_path, monkeypatch):
    """``put_layout`` would wait for it a second time. Counted, not timed: a busy machine takes
    longer for one wait and one write than two waits are long."""
    import threading
    path = str(tmp_path / "layouts" / "Main.json")
    lock = project_lock(str(tmp_path))
    held, done, waits = threading.Event(), threading.Event(), []
    brief = type(lock).brief

    @contextmanager
    def counted(self):
        with brief(self) as got:
            waits.append((self.path, got))
            yield got
    monkeypatch.setattr(type(lock), "brief", counted)

    def worker():
        with lock.hold("a record"):
            held.set()
            done.wait(30)
    t = threading.Thread(target=worker)
    t.start()
    try:
        assert held.wait(30)
        ls.replace_file(path, lambda: (b"mine", None))
    finally:
        done.set()
        t.join()
    assert ls.file_bytes(path) == b"mine" and waits == [(lock.path, False)]


# --- the note in the working session --------------------------------------------------------------

def session(layout, seen=None, held=None, wrote=True, merges=True, stem="Main"):
    out = {"active_layout": stem, "layout": layout}
    if seen is not None:
        out[BASE_KEY] = ls.note(stem, seen, safe_canonical(layout),
                                held if held is not None else seen.key, wrote, merges)
    return json.loads(json.dumps(out))


def test_the_base_is_known_after_a_restart(file):
    b = Screen(file)
    b.panel(1)["title"] = "B1"
    b.save()
    s = session(b.layout, b.seen, safe_canonical(file["doc"]["layout"]))
    assert "screen" not in s[BASE_KEY], "it is the session's own layout"
    assert ls.seen_of(s, "Main", PATH, file["doc"]) == b.seen
    a = Screen(file)                            # changed elsewhere since
    a.panel(2)["title"] = "A2"
    a.save()
    assert ls.seen_of(s, "Main", PATH, file["doc"]) == b.seen
    assert reopen_choice(s["layout"], file["doc"]["layout"], read_base(s, "Main")).why \
        == "changed elsewhere"


def test_an_edit_that_was_not_saved_keeps_its_base(file):
    marks = [{"field": "layout/panels[chart-3]/title", "in_force": "t3",
              "values": [{"value": "t3"}, {"value": "x"}]}]
    b = Screen({"doc": {**file["doc"], CONFLICTS: marks}})
    b.panel(1)["title"] = "B1"
    s = session(b.layout, b.seen)
    assert s[BASE_KEY]["screen"] == file["doc"]["layout"]
    got = ls.seen_of(s, "Main", PATH, None)
    assert got == b.seen and list(got.marks) == marks


def test_a_session_that_shows_the_file_knows_its_questions(file):
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save()
    b.panel(1)["title"] = "B1"
    b.save(at=NOW + 2, written=NOW)             # b's value is in force, b's note has no question
    s = session(b.layout, b.seen, safe_canonical(file["doc"]["layout"]))
    assert "marks" not in s[BASE_KEY]
    again = ls.seen_of(s, "Main", PATH, file["doc"])
    assert again.marks == ls.marks_of(file["doc"]) != ()
    b.seen = again
    b.panel(1)["title"] = "B2"
    b.save(at=NOW + 4, written=NOW + 2)
    assert asked(file) == {}


def test_a_1_4_6_shows_a_file_that_holds_more_than_the_screen(file):
    """Its rule is reopen_choice over the old keys of the note, and is unchanged since."""
    a, b = Screen(file), Screen(file)
    a.panel(1)["title"] = "A1"
    a.save()
    b.panel(2)["title"] = "B2"
    b.save()
    s = session(b.layout, b.seen, safe_canonical(file["doc"]["layout"]))
    old = {k: s[BASE_KEY][k] for k in ("layout", "shared", "here", "wrote")}
    got = reopen_choice(s["layout"], file["doc"]["layout"], read_base({BASE_KEY: old}, "Main"))
    assert (got.show, got.keep_aside, got.why) == ("shared", False, "changed elsewhere")


def test_the_note_of_a_1_4_6(file):
    """What it wrote: no base in full, no questions, no "file"."""
    def note_of(held, here, wrote=True):
        out = base_note("Main", safe_canonical(held), safe_canonical(here), wrote=wrote)
        return {k: out[k] for k in ("layout", "shared", "here", "wrote")}
    base = file["doc"]["layout"]
    mine, theirs = (doc(chart(1, t), chart(2), chart(3))["layout"] for t in ("mine", "theirs"))
    # nothing unsaved: the session is the base
    s = {"layout": base, BASE_KEY: note_of(base, base)}
    assert ls.seen_of(s, "Main", PATH, {"layout": theirs}).layout == base
    # an edit that was not saved: the file, as long as it is what the note speaks of
    s = {"layout": mine, BASE_KEY: note_of(base, base)}
    assert ls.seen_of(s, "Main", PATH, {"layout": base}).layout == base
    assert ls.seen_of(s, "Main", PATH, {"layout": theirs}) is None
    # none at all
    assert ls.seen_of({"layout": mine}, "Main", PATH, {"layout": base}) is None
    assert ls.seen_of({"layout": mine}, "Main", PATH, {"layout": mine}).layout == mine


@pytest.mark.parametrize("damage", [
    {"screen": 5}, {"screen": {"panels": 5}}, {"screen": {"panels": []}}, {"marks": 5},
    {"marks": [5, None]}, {"file": 5}, {"here": "x"}, {"shared": None}])
def test_a_damaged_note_is_no_base_and_never_raises(file, damage):
    b = Screen(file)
    b.panel(1)["title"] = "B1"
    s = session(b.layout, b.seen)
    s[BASE_KEY].update(damage)
    got = ls.seen_of(s, "Main", PATH, None)
    assert got is None or got.layout == b.seen.layout
    ls.may_be_missing(s, "Main", None)


def test_when_the_session_is_kept_beside_the_file(file):
    """Where a colleague's record replaces the files (no repository; any project up to 1.4.6),
    it may have been made without what was written here."""
    b, a = Screen(file), Screen(file)
    before = file["doc"]
    theirs = doc(chart(1, "theirs"))
    b.panel(1)["title"] = "B1"
    b.save()
    held = safe_canonical(file["doc"]["layout"])
    assert ls.may_be_missing(session(b.layout, b.seen, held, merges=False), "Main", theirs)
    assert not ls.may_be_missing(session(b.layout, b.seen, held), "Main", theirs)
    a.panel(2)["title"] = "A2"
    a.save()                                    # the file holds more than a's screen
    s = session(a.layout, a.seen, safe_canonical(file["doc"]["layout"]), merges=False)
    assert not ls.may_be_missing(s, "Main", file["doc"]), "it is what was written here"
    assert ls.may_be_missing(s, "Main", theirs)
    c = Screen({"doc": before})                 # has only read it
    assert not ls.may_be_missing(session(c.layout, c.seen, wrote=False, merges=False), "Main", theirs)
    assert ls.may_be_missing({"layout": before["layout"]}, "Main", theirs), "nobody knows"


def test_the_base_belongs_to_one_file():
    assert ls.same_file(PATH, os.path.join("project", ".", "layouts", "Main.json"))
    assert not ls.same_file(PATH, os.path.join("project", "layouts", "Other.json"))
    assert not ls.same_file(None, None) and not ls.same_file(PATH, None)


def test_a_file_as_the_app_writes_it_goes_in_and_out(file, tmp_path):
    path = str(tmp_path / "layouts" / "Main.json")
    raw = json_bytes(file["doc"])
    assert ls.replace_file(path, lambda: (raw, "x")) == "x"
    assert json.loads(ls.file_bytes(path)) == file["doc"]
    assert ls.replace_file(path, lambda: (None, "left alone")) == "left alone"
    assert ls.file_bytes(path) == raw
