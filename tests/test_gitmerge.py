"""``core/gitmerge``: two commits of a project become one, beside the folder. Nearly all tests
merge in both roles: two benches that merge the same two commits have to get the same."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest
from git_history import T0, History, layout, panels, project

from ferrodac.core import gitbase, gitmerge
from ferrodac.core import recordmerge as R
from ferrodac.core.gitmerge import Git, GitMerge, Refused, copy_name, copy_of
from ferrodac.core.sharedstate import answer, classify
from ferrodac.core.sharedstate.conflicts import Claim

MAIN = "layouts/Main.json"
ONE, TWO, THREE = ("chart-1", "One"), ("chart-2", "Two"), ("chart-3", "Three")
NOTES = b"# Notes\n\nline one\nline two\nline three\n"


@pytest.fixture
def h(tmp_path):
    with History(tmp_path / "p.git") as history:
        yield history


@pytest.fixture
def start(h):
    return h.commit({"project.json": project(), MAIN: layout(ONE, TWO), "docs/notes.md": NOTES,
                     "data.csv": b"1;2\n"})


# --- the project's own files ------------------------------------------------------------------

def test_two_charts_of_one_layout_are_changed_on_two_benches(h, start):
    a = h.commit({MAIN: layout(("chart-1", "A1"), TWO)}, start)
    b = h.commit({MAIN: layout(ONE, ("chart-2", "B2"))}, start, by="B")
    m = h.both(a, b)
    assert panels(m.files[MAIN]) == [("chart-1", "A1"), ("chart-2", "B2")]
    assert m.plan.how == "merge" and m.commit.parents == (a, b)
    assert set(m.plan.changed) == {MAIN} and not m.plan.asked


def test_the_library_merges_where_git_sees_no_conflict(h, start):
    """Two new charts with the same number, at two places of the file: git would take both
    lines, and then there are two of that number."""
    a = h.commit({MAIN: layout(ONE, TWO, ("chart-3", "mine"))}, start)
    b = h.commit({MAIN: layout(("chart-3", "yours"), ONE, TWO)}, start, by="B")
    got = panels(h.both(a, b).files[MAIN])
    assert len(got) == len(dict(got)) == 4 and {"mine", "yours"} <= {t for _i, t in got}


def _colours(**of) -> bytes:
    return json.dumps({"colors": of}, indent=2, sort_keys=True).encode() + b"\n"


@pytest.mark.parametrize("rel, was, now", [
    ("source_colors.json", _colours(p1="#4fc3f7", p2="#ff8a65"),
     _colours(p1="#e57373", p2="#ff8a65")),
    ("source_colors.json", _colours(p1="#e57373"), _colours(p1="#4fc3f7")),
    (MAIN, layout(ONE, TWO, dock="AAA"), layout(ONE, TWO, dock="BBB")),
    (MAIN, layout(ONE, TWO, dock="BBB"), layout(ONE, TWO, dock="AAA")),
])
def test_a_change_that_nobody_would_be_asked_about_is_one(h, start, rel, was, now):
    """A channel's colour, and where the windows stand: two versions that differ only there
    "say the same", but one of them is the base, and the other one somebody's change of it."""
    start = h.commit({rel: was}, start)
    a = h.commit({"docs/notes.md": NOTES + b"by A\n"}, start)
    b = h.commit({rel: now}, start, by="B")
    assert h.both(a, b).files[rel] == now
    # and not taken back by what the others have made of it since
    c = h.commit({rel: was}, b, by="B")
    assert h.both(a, c).files[rel] == was


@pytest.mark.parametrize("first", [False, True])
def test_colours_that_both_have_begun_to_give(h, start, first):
    """The file is new on both sides, and no colour is asked about: each has its channel. The
    same if a project that was used without the hub is synced for the first time."""
    a = h.commit({"source_colors.json": _colours(p1="#4fc3f7", p2="#ff8a65")}, start)
    b = h.commit({"source_colors.json": _colours(p3="#81c784")}, *() if first else (start,), by="B")
    assert h.both(a, b).files["source_colors.json"] == _colours(
        p1="#4fc3f7", p2="#ff8a65", p3="#81c784")


def test_a_slider_is_moved_while_a_colleague_names_it(h, start):
    def with_slider(title, pos):
        doc = json.loads(layout(ONE))
        doc["layout"]["panels"].append({"id": "slider-1", "kind": "slider", "title": title, "state": {
            "min": 0.0, "max": 10.0, "step": 1.0, "unit": "V", "pos": pos}})
        return json.dumps(doc, indent=1).encode()
    start = h.commit({MAIN: with_slider("Bias", 3)}, start)
    a = h.commit({MAIN: with_slider("Bias voltage", 3)}, start)
    b = h.commit({MAIN: with_slider("Bias", 7)}, start, by="B")
    slider = json.loads(h.both(a, b).files[MAIN])["layout"]["panels"][1]
    assert (slider["title"], slider["state"]["pos"]) == ("Bias voltage", 7)


def test_a_question_is_asked_once(h, start):
    a = h.commit({MAIN: layout(("chart-1", "A"), TWO)}, start)
    b = h.commit({MAIN: layout(("chart-1", "B"), TWO)}, start, by="B")
    m = h.both(a, b)
    ((rel, _what),) = m.plan.asked
    assert rel == MAIN and "New questions in: layouts/Main.json" in m.message
    # nobody answers, and the next merge of the same file does not say it again
    c = h.commit({MAIN: m.files[MAIN], "docs/a.md": b"a\n"}, b, a, by="B")
    d = h.commit({MAIN: m.files[MAIN].replace(b"Two", b"Two!")}, c, by="B")
    e = h.commit({MAIN: m.files[MAIN], "docs/c.md": b"c\n"}, c)
    m = h.both(d, e)
    assert b"_conflicts" in m.files[MAIN] and not m.plan.asked


def test_a_layout_that_one_side_cannot_read(h, start):
    a = h.commit({MAIN: b'{"version": 1, "layo'}, start)
    b = h.commit({MAIN: layout(ONE, ("chart-2", "B2"))}, start, by="B")
    m = h.both(a, b)
    assert panels(m.files[MAIN]) == [ONE, ("chart-2", "B2")]
    assert [(rel, raw) for rel, raw, _why in m.plan.aside] == [(MAIN, b'{"version": 1, "layo')]


def test_a_layout_of_an_absurd_size_is_no_layout(h, start, monkeypatch):
    monkeypatch.setattr(gitmerge, "TYPED_MAX", 2000)
    big = layout(ONE, ("chart-2", "x" * 3000))
    a = h.commit({MAIN: big}, start)
    b = h.commit({MAIN: layout(ONE, ("chart-2", "B2"))}, start, by="B")
    m = h.merge(a, b)
    assert m.files[MAIN] == big and len(m.copies) == 1


# --- documents --------------------------------------------------------------------------------

def test_a_document_is_merged_by_lines(h, start):
    a = h.commit({"docs/notes.md": NOTES.replace(b"line one", b"line ONE")}, start)
    b = h.commit({"docs/notes.md": NOTES.replace(b"three", b"THREE") + b"more\n"}, start, by="B")
    assert h.both(a, b).files["docs/notes.md"] == \
        b"# Notes\n\nline ONE\nline two\nline THREE\nmore\n"


def test_two_changes_of_the_same_line_are_kept_both(h, start):
    """Ours stays, and theirs is a copy whose name says whose it is, and since when."""
    a = h.commit({"docs/notes.md": b"# Notes\n\nAnna\n"}, start, by="Lab 1")
    b = h.commit({"docs/notes.md": b"# Notes\n\nBob\n"}, start, by="B")
    m = h.merge(b, a)
    ((name, raw),) = m.copies.items()
    entry = m.entries[name][1][:8]
    assert m.files["docs/notes.md"] == b"# Notes\n\nBob\n" and raw == b"# Notes\n\nAnna\n"
    assert name == f"conflicts/docs/notes (Lab 2025-12-17 {entry}).md"
    assert m.plan.copies == [("docs/notes.md", name, "Lab")]
    assert f"Both sides changed: docs/notes.md (copy: {name})" in m.message
    # On the other bench it is the other way round, and nothing is lost there either.
    m = h.merge(a, b)
    assert m.files["docs/notes.md"] == b"# Notes\n\nAnna\n"
    assert [*m.copies.values()] == [b"# Notes\n\nBob\n"]


def test_who_merges_the_same_makes_the_same_copy(h, start):
    """C had both commits before A and B did: two merges with the same copy, and then git has
    nothing to merge."""
    a, b = (h.commit({"data.csv": x}, start, by=who) for who, x in (("A", b"a\n"), ("B", b"b\n")))
    first, later = h.merge(b, a), h.merge(b, a, subject="Later")
    assert first.plan.commit != later.plan.commit
    m = h.both(first.plan.commit, later.plan.commit)
    assert m.files == first.files and len(m.copies) == 0 + len(first.copies) == 1


@pytest.mark.parametrize("less, more", [
    (b"we have start", b"we have started the pump\n"),
    (b"we have started\n", b"we have started\nand it runs\n"),
    (b"15 V\n", b"15 V\n5 V\n"),
])
def test_two_benches_in_the_same_live_document(h, start, less, more):
    """Both save it, one a moment later: the text of one is in that of the other."""
    a = h.commit({"docs/notes.md": NOTES + less}, start)
    b = h.commit({"docs/notes.md": NOTES + more}, start, by="B")
    assert h.both(a, b).files["docs/notes.md"] == NOTES + more


@pytest.mark.parametrize("one, other", [
    (b"5 V", b"15 V"), (b"U = 1", b"U = 15 V"), (b"the pump", b"a pump"), (b"a\nb", b"b\na"),
])
def test_two_texts_of_which_none_is_the_other_one_later(h, start, one, other):
    one, other = (NOTES.replace(b"two", x) for x in (one, other))
    a = h.commit({"docs/notes.md": one}, start)
    b = h.commit({"docs/notes.md": other}, start, by="B")
    m = h.merge(a, b)
    assert m.files["docs/notes.md"] == one and [*m.copies.values()] == [other]


def test_two_people_add_lines_at_the_end_of_a_log(h, start):
    a = h.commit({"docs/notes.md": NOTES + b"10:00 pump on\n"}, start)
    b = h.commit({"docs/notes.md": NOTES + b"10:05 valve open\n"}, start, by="B")
    got = h.both(b, a)                          # the earlier commit first, on both benches
    assert got.files["docs/notes.md"] == NOTES + b"10:00 pump on\n10:05 valve open\n"
    assert not got.copies
    # Lines that both have changed are a conflict with it, too.
    a = h.commit({"docs/notes.md": NOTES.replace(b"two", b"2")}, start)
    b = h.commit({"docs/notes.md": NOTES.replace(b"two", b"zwei")}, start, by="B")
    assert len(h.merge(a, b).copies) == 1


@pytest.mark.parametrize("end, one, other, got", [
    (b"", b"\nby Anna", b"\nby Bob", b"\nby Anna\nby Bob"),
    (b"\n", b"\nby Anna", b"\nby Bob", b"\nby Anna\nby Bob"),
    (b"\n", b"\nby Anna", b"\nby Bob\n", b"\nby Anna\nby Bob\n"),
    (b"", b"\nby Anna\n", b"\nby Bob", b"\nby Anna\nby Bob\n"),
    (b"\n", b"\n5 V", b"\n15 V", b"\n5 V\n15 V"),
])
def test_the_last_line_of_a_log_has_no_end_yet(h, end, one, other, got):
    """Who types there has not pressed Return when the document saves itself."""
    o = h.commit({"docs/log.md": b"log" + end})
    a = h.commit({"docs/log.md": b"log" + one}, o)
    b = h.commit({"docs/log.md": b"log" + other}, o, by="B")
    m = h.both(a, b)
    assert m.files["docs/log.md"] == b"log" + got and not m.copies


def test_a_document_that_both_sides_created(h, start):
    a = h.commit({"docs/new.md": b"by Anna\n"}, start)
    b = h.commit({"docs/new.md": b"by Bob\n"}, start, by="B")
    m = h.merge(a, b)
    assert m.files["docs/new.md"] == b"by Anna\n" and [*m.copies.values()] == [b"by Bob\n"]


def test_a_document_that_is_no_text(h, start):
    a = h.commit({"docs/notes.md": b"\0" + NOTES}, start)
    b = h.commit({"docs/notes.md": NOTES + b"more\n"}, start, by="B")
    assert len(h.merge(a, b).copies) == 1


def test_line_ends_are_no_change(h):
    crlf = NOTES.replace(b"\n", b"\r\n")
    o = h.commit({"docs/a.md": NOTES, "docs/b.md": crlf, "docs/c.md": NOTES})
    a = h.commit({"docs/a.md": crlf, "docs/b.md": crlf.replace(b"one", b"1"),
                  "docs/c.md": crlf}, o)
    b = h.commit({"docs/a.md": NOTES.replace(b"one", b"1"), "docs/b.md": crlf + b"four\r\n",
                  "docs/c.md": crlf + b"four\r\n"}, o, by="B")
    got = h.both(a, b).files
    assert got["docs/a.md"] == NOTES.replace(b"one", b"1")
    assert got["docs/b.md"] == crlf.replace(b"one", b"1") + b"four\r\n"
    assert got["docs/c.md"] == crlf + b"four\r\n"


def test_a_line_that_was_taken_back(h, start):
    """The base of a document is the last text that both had, as for a layout: not git's merge
    base if one side has come back to that later."""
    new = NOTES + b"more\n"
    a1 = h.commit({"docs/notes.md": new}, start)
    b1 = h.commit({"docs/notes.md": new}, start, by="B")
    a2 = h.commit({"docs/notes.md": NOTES}, a1)
    b2 = h.commit({"docs/notes.md": new.replace(b"one", b"1")}, b1, by="B")
    assert h.both(a2, b2).files["docs/notes.md"] == NOTES.replace(b"one", b"1")


# --- deleted, renamed, made a folder ----------------------------------------------------------

def test_what_one_side_deletes_and_the_other_one_changes_stays(h, start):
    new = {"docs/notes.md": NOTES + b"x\n", "data.csv": b"1;3\n",
           MAIN: layout(ONE, ("chart-2", "New"))}
    a = h.commit(dict.fromkeys(new), start)
    b = h.commit(new, start, by="B")
    got = h.both(a, b).files
    assert got["docs/notes.md"] == new["docs/notes.md"] and got["data.csv"] == b"1;3\n"
    assert panels(got[MAIN]) == [ONE, ("chart-2", "New")]


def test_what_one_side_deletes_is_gone(h, start):
    a = h.commit({"docs/notes.md": None, "data.csv": None, MAIN: None}, start)
    b = h.commit({"other.csv": b"1\n"}, start, by="B")
    assert set(h.both(a, b).files) == {"project.json", "other.csv"}


def test_a_change_follows_a_renamed_file(h):
    long = b"".join(b"line %d\n" % i for i in range(30))
    o = h.commit({"docs/plan.md": long, "docs/old.md": long[::-1], "x.csv": b"1;2\n",
                  "docs/empty.md": b"", "docs/short.md": b"one\ntwo\nthree\n"})
    a = h.commit({"docs/plan.md": None, "docs/plan 2027.md": long, "x.csv": None,
                  "y.csv": b"1;2\n", "docs/empty.md": None, "docs/also empty.md": b"",
                  "docs/old.md": None, "docs/new.md": long[::-1].replace(b"92 enil", b"29"),
                  "docs/short.md": None, "docs/other.md": b"nothing\nof\nthat\n"}, o)
    b = h.commit({"docs/plan.md": long.replace(b"line 5\n", b"line five\n"), "x.csv": b"1;3\n",
                  "docs/empty.md": b"text\n", "docs/old.md": long[::-1] + b"end\n",
                  "docs/short.md": b"one\ntwo\n3\n"}, o, by="B")
    got = h.both(a, b).files
    assert got == {
        "docs/plan 2027.md": long.replace(b"line 5\n", b"line five\n"), "y.csv": b"1;3\n",
        "docs/new.md": long[::-1].replace(b"92 enil", b"29") + b"end\n",
        # what says nothing has not been renamed, nor what says something else
        "docs/empty.md": b"text\n", "docs/also empty.md": b"",
        "docs/short.md": b"one\ntwo\n3\n", "docs/other.md": b"nothing\nof\nthat\n"}


def test_a_file_where_the_other_side_has_a_folder(h, start):
    o = h.commit({"a": b"file\n"}, start)
    a = h.commit({"a": None, "a/x.txt": b"now a folder\n"}, o)
    b = h.commit({"a": b"file, edited\n"}, o, by="B")
    one, other = h.merge(a, b), h.merge(b, a)
    assert one.files == other.files and one.files["a/x.txt"] == b"now a folder\n"
    assert "a" not in one.files and [*one.copies.values()] == [b"file, edited\n"]


# --- procedures -------------------------------------------------------------------------------

@pytest.fixture
def procedures(h):
    return h.commit({"procedures/run.py": b"1\n", "procedures/run.md": b"run\n",
                     "procedures/templates/run.md": b"t\n"})


def test_a_script_and_its_text_are_changed_on_two_benches(h, procedures):
    a = h.commit({"procedures/run.py": b"A\n"}, procedures)
    b = h.commit({"procedures/run.md": b"B\n", "procedures/templates/run.md": b"B\n"},
                 procedures, by="B")
    assert h.both(a, b).files == {"procedures/run.py": b"A\n", "procedures/run.md": b"B\n",
                                  "procedures/templates/run.md": b"B\n"}


def test_two_versions_of_a_script_are_not_mixed(h, procedures):
    """One stays, with everything that belongs to it."""
    a = h.commit({"procedures/run.py": b"A\n", "procedures/run.md": b"A\n"}, procedures)
    b = h.commit({"procedures/run.py": b"B\n", "procedures/templates/run.md": b"B\n"},
                 procedures, by="B")
    m = h.merge(b, a)
    assert m.rest == {"procedures/run.py": b"B\n", "procedures/run.md": b"run\n",
                      "procedures/templates/run.md": b"B\n"}
    assert sorted(m.copies.values()) == [b"A\n", b"A\n"]


def test_a_script_is_deleted_and_changed(h, procedures):
    """It stays complete, also with what nobody has touched there."""
    a = h.commit({"procedures/run.py": None, "procedures/run.md": None,
                  "procedures/templates/run.md": None}, procedures)
    for changed in ({"procedures/run.md": b"better\n"}, {"procedures/templates/run.md": b"T\n"},
                    {"procedures/run.py": b"2\n"}):
        b = h.commit(changed, procedures, by="B")
        assert h.both(a, b).files == {**h.files(procedures), **changed}
    b = h.commit({"docs/x.md": b"x\n"}, procedures, by="B")
    assert set(h.both(a, b).files) == {"docs/x.md"}
    # who has deleted the script, but written into its text, has the text as a copy
    a = h.commit({"procedures/run.py": None, "procedures/run.md": b"use the new one\n"}, procedures)
    b = h.commit({"procedures/run.py": b"2\n"}, procedures, by="B")
    one, other = h.merge(a, b), h.merge(b, a)
    assert one.files == other.files and one.rest == {**h.files(procedures),
                                                     "procedures/run.py": b"2\n"}
    assert [*one.copies.values()] == [b"use the new one\n"]


# --- all other kinds --------------------------------------------------------------------------

def test_of_two_reports_of_a_procedure_the_later_one(h, start):
    report = "reports/procedures/run/last.html"
    o = h.commit({report: b"0"}, start)
    a = h.commit({report: b"earlier"}, o)
    b = h.commit({report: b"later"}, o, by="B")
    assert h.both(a, b).files[report] == b"later"
    at = T0 + 9999                              # in the same second: any, but the same
    a, b = (h.commit({report: x}, o, by=x.decode(), at=at) for x in (b"A", b"B"))
    h.both(a, b)


def test_lines_of_gitignore_are_never_a_question(h, start):
    o = h.commit({".gitignore": b"*.zarr\n"}, start)
    a = h.commit({".gitignore": b"*.zarr\n*.h5\n"}, o)
    b = h.commit({".gitignore": b"*.zarr\n*.csv\n"}, o, by="B")
    assert h.both(b, a).files[".gitignore"] == b"*.zarr\n*.h5\n*.csv\n"


def test_may_be_run_is_a_change_of_its_own(h):
    o = h.commit({"a.sh": b"1\n", "b.sh": b"1\n", "c.bin": b"\0"})
    a = h.commit({"a.sh": ("100755", b"1\n"), "b.sh": ("100755", b"1\n"),
                  "c.bin": ("100755", b"\0A")}, o)
    b = h.commit({"a.sh": b"2\n", "c.bin": b"\0B"}, o, by="B")
    for m, mine in ((h.merge(a, b), b"\0A"), (h.merge(b, a), b"\0B")):
        assert m.entries["a.sh"][0] == m.entries["b.sh"][0] == m.entries["c.bin"][0] == "100755"
        assert m.files["a.sh"] == b"2\n" and m.files["c.bin"] == mine
        ((mode, _id),) = [e for r, e in m.entries.items() if r.startswith("conflicts/")]
        assert mode == "100644"                 # (a copy is there to be read)


def test_a_repository_in_a_folder(h, start):
    o = h.commit({"lib": ("160000", "1" * 40)}, start)
    a = h.commit({"lib": ("160000", "2" * 40)}, o)
    b = h.commit({"lib": ("160000", "3" * 40), "x.txt": b"x\n"}, o, by="B")
    m = h.merge(a, b)
    assert m.entries["lib"] == ("160000", "2" * 40) and not m.copies
    assert "lib (a git submodule) differs" in m.message
    c = h.commit({"y.txt": b"y\n"}, o, by="B")
    assert h.both(a, c).entries["lib"] == ("160000", "2" * 40)


def test_a_link_is_no_text(h, start):
    a = h.commit({"docs/l.md": ("120000", b"notes.md")}, start)
    b = h.commit({"docs/l.md": b"notes\n"}, start, by="B")
    m = h.merge(a, b)
    assert m.entries["docs/l.md"][0] == "120000" and [*m.copies.values()] == [b"notes\n"]


@pytest.mark.parametrize("name", [
    'docs/Prüfbericht "1".md', '"docs".md', "docs/a\tb.md", "docs/a:b.md", "docs/CON.md",
    "docs/dot..md", "docs/git~1/n.md",
    "docs/.g\u200cit/n.md", "docs/a\\b.md", "docs/-n.md", "docs/ü" + "x" * 300 + ".md",
    "docs/\udcff.md",                           # (a byte that is no UTF-8)
])
def test_names_that_git_quotes_or_a_pc_cannot_have(h, name):
    o = h.commit({name: b"a\nb\nc\nd\ne\n", "x.md": b"x\n"})
    a = h.commit({name: b"A\nb\nc\nd\ne\n"}, o)
    b = h.commit({name: b"a\nb\nc\nd\nE\n"}, o, by="B")
    assert h.both(a, b).files[name] == b"A\nb\nc\nd\nE\n"
    b = h.commit({name: b"B\nb\nc\nd\ne\n"}, o, by="B")
    m = h.merge(a, b)
    ((copy, raw),) = m.copies.items()
    assert raw == b"B\nb\nc\nd\ne\n" and len(copy.encode("utf-8", "surrogateescape")) <= 150
    assert not set(copy) & set('<>:"\\|?*\t') and copy.encode("utf-8")


# --- the names of the copies ------------------------------------------------------------------

@pytest.mark.parametrize("rel, name", [
    ("docs/notes.md", "conflicts/docs/notes (A 2026-12-31 3dcbad9c).md"),
    ("Makefile", "conflicts/Makefile (A 2026-12-31 3dcbad9c)"),
    ("docs/.hidden", "conflicts/docs/.hidden (A 2026-12-31 3dcbad9c)"),
    ("v1.2 of the plan with a long end", "conflicts/v1.2 of the plan with a long end "
                                         "(A 2026-12-31 3dcbad9c)"),
    ("a:b /x?/c .txt", "conflicts/a-b/x-/c (A 2026-12-31 3dcbad9c).txt"),
    # the copy of a copy is one of the file
    ("conflicts/docs/notes (Lab 2 2026-11-30 01234567).md",
     "conflicts/docs/notes (A 2026-12-31 3dcbad9c).md"),
    ("conflicts/docs/notes (merged 2026-11-30 01234567).md",
     "conflicts/docs/notes (A 2026-12-31 3dcbad9c).md"),
    ("notes (final) (2).md", "conflicts/notes (final) (2) (A 2026-12-31 3dcbad9c).md"),
])
def test_the_name_of_a_copy(rel, name):
    assert copy_name(rel, "A 2026-12-31 3dcbad9c") == name


@pytest.mark.parametrize("rel", [
    "ü" * 200 + ".md", "Größe" * 9 + "/" + "x" * 200, "/".join(["folder" * 9] * 9) + "/x.md", "a" * 90 + "/" + "b" * 90 + "/c",
    "x." + "y" * 300, "." * 200, "docs/ . /  .md", "\U0001f600" * 60 + ".txt"])
def test_the_name_of_a_copy_fits_on_every_disk(rel):
    name = copy_name(rel, "x" * 24 + " 2026-12-31 3dcbad9c")
    assert len(name.encode()) <= 150 and name.count("conflicts/") == 1
    assert all(p and p == p.strip(" ") and not p.endswith(".") for p in name.split("/"))


@pytest.mark.parametrize("rel", ["docs/notes.md", "Makefile", "docs/.hidden", "notes (final) (2).md",
                                 "data.tar.gz"])
@pytest.mark.parametrize("whose", ["LAB-PC-2", "this bench", "merged"])
def test_the_name_of_a_copy_is_read_back(rel, whose):
    assert copy_of(copy_name(rel, f"{whose} 2026-12-31 3dcbad9c")) == (rel, whose, "2026-12-31")
    assert copy_of(rel) is None and copy_of(f"conflicts/{rel}") is None


def test_a_copy_is_changed_on_both_sides(h, start):
    name = "conflicts/docs/notes (A 2026-12-31 3dcbad9c).md"
    o = h.commit({name: NOTES}, start)
    a = h.commit({name: b"Anna\n"}, o)
    b = h.commit({name: b"Bob\n"}, o, by="B")
    m = h.merge(a, b)
    assert m.files[name] == b"Anna\n"
    ((copy, raw),) = [(r, x) for r, x in m.copies.items() if r != name]
    assert raw == b"Bob\n" and copy.startswith("conflicts/docs/notes (B 20")


def test_a_copy_that_somebody_works_in_is_not_written_over(h, start):
    a = h.commit({"data.csv": b"a\n"}, start)
    b = h.commit({"data.csv": b"b\n"}, start, by="B")
    (name,) = h.merge(b, a).copies
    c = h.commit({name: b"my notes on it\n"}, b, by="B")
    copies = h.merge(c, a).copies
    assert copies == {name: b"my notes on it\n", name + "~": b"a\n"}


# --- the first sync ---------------------------------------------------------------------------

def test_two_histories_with_nothing_in_common(h, start):
    """The team's files stay where they are, and ours are copied."""
    n = h.commit({"project.json": project("Mine"), "docs/notes.md": b"mine\n", "data.csv": b"1;2\n",
                  MAIN: layout(("chart-1", "x")), "docs/only.md": b"only here\n"}, by="N")
    m = h.merge(n, start)
    assert m.plan.first and m.rest == {**h.files(start), "docs/only.md": b"only here\n"}
    assert {rel for rel, _copy, _whose in m.plan.copies} == {
        "project.json", "docs/notes.md", MAIN}
    assert all(whose is None for *_r, whose in m.plan.copies)       # (our own version)
    # With the same content there is nothing to copy, whatever the order of the keys.
    raw = json.loads(layout(ONE, TWO))
    n = h.commit({MAIN: json.dumps(dict(reversed(raw.items()))).encode()}, by="N")
    assert not h.merge(n, start).copies


def test_an_untouched_readme_is_not_worth_a_copy(h, start, tmp_path):
    from ferrodac.core.projects import Project
    mine = Project(str(tmp_path / "x"))
    mine.ensure_readme()
    raw = (tmp_path / "x" / "README.md").read_bytes()
    theirs = h.commit({"README.md": b"# About us\n"}, start)
    m = h.merge(h.commit({"README.md": raw}, by="N"), theirs)
    assert m.files["README.md"] == b"# About us\n" and not m.copies
    assert len(h.merge(h.commit({"README.md": raw + b"\nmine\n"}, by="N"), theirs).copies) == 1


def test_the_repository_of_another_project(h, start):
    n = h.commit({"project.json": project("Another", id="b" * 32)}, by="N")
    with pytest.raises(Refused, match='belongs to another project, "P"'):
        h.merge(n, start)
    # Not where the two have a common commit: then it is this one, whatever became of its id.
    a = h.commit({"project.json": project("P", id="c" * 32)}, start)
    b = h.commit({"docs/x.md": b"x\n"}, start, by="B")
    assert h.merge(a, b).plan.how == "merge"


# --- the shape of the history -----------------------------------------------------------------

def test_nothing_to_merge(h, start):
    a = h.commit({"data.csv": b"a\n"}, start)
    assert h.merge(a, start).plan.how == "" and h.merge(a, start).plan.commit == a
    m = h.merge(start, a)
    assert (m.plan.how, m.plan.commit, set(m.plan.changed)) == ("fast-forward", a, {"data.csv"})
    m = h.merge("", start)
    assert (m.plan.how, m.plan.commit) == ("fast-forward", start)
    assert set(m.plan.changed) == set(m.files)


@pytest.mark.parametrize("swap", [False, True])
def test_two_merge_bases(h, start, swap):
    """Two have pulled from each other's folder. Then git has two bases, and what each of them
    has brought must not look like new, nor like deleted."""
    o = h.commit({"x.csv": b"0\n", "y.csv": b"0\n", "gone.csv": b"0\n"}, start)
    a = h.commit({"x.csv": b"A\n", "gone.csv": None}, o)
    b = h.commit({"y.csv": b"B\n"}, o, by="B")
    if swap:                                    # (their ids are in the other order)
        n = 0
        while (a < b) == (h.first if hasattr(h, "first") else True):
            n += 1
            b = h.commit({"y.csv": b"B\n"}, o, by="B", text=f"Edited {n}")
    m1 = h.commit({"y.csv": b"B\n"}, a, b)
    m2 = h.commit({"x.csv": b"A\n", "gone.csv": None}, b, a, by="B")
    a2 = h.commit({"x.csv": b"A2\n"}, m1)
    b2 = h.commit({"y.csv": b"B2\n"}, m2, by="B")
    with h.git() as git:
        assert len(git.line("merge-base", "--all", a2, b2).split()) == 2
    got = h.both(a2, b2).files
    assert (got["x.csv"], got["y.csv"], "gone.csv" in got) == (b"A2\n", b"B2\n", False)


def test_an_own_merge_that_lost_the_race_is_made_anew(h, start):
    """Somebody else was faster at the server. The merge of a merge would give another one in
    every round, and its copies once more."""
    a = h.commit({"data.csv": b"a\n"}, start, by="A")
    b = h.commit({"data.csv": b"b\n"}, start, by="B")
    c = h.commit({"docs/c.md": b"c\n"}, b, by="C")
    lost = h.merge(a, b, trailers=lambda _f, _n: "ferroDAC-Version: 1.5.0\nBench: ferrodac@A")
    m = h.merge(lost.plan.commit, c, bench="A")
    assert m.commit.parents == (a, c) and m.plan.head == lost.plan.commit
    assert len(m.copies) == 1 and set(m.plan.changed) == {"docs/c.md"}
    for who in ("B", ""):                       # somebody else's merge is a commit like others
        assert h.merge(lost.plan.commit, c, bench=who).commit.parents == (lost.plan.commit, c)
    # nor if somebody else may have it, or if there is an own edit in what it merged
    on = h.commit({"docs/d.md": b"d\n"}, lost.plan.commit)
    assert h.merge(on, c, bench="A").commit.parents == (on, c)


def test_the_same_result_whatever_the_order_of_a_set(h, start, tmp_path):
    """Python mixes the order of sets from one start to the next. (Each stores its objects in a
    folder of its own: Windows does not always let two write the same one at the same time.)"""
    files = {f"layouts/{x}.json": layout(ONE, TWO) for x in "abcdef"}
    o = h.commit(files, start)
    a = h.commit({r: layout(("chart-1", "A"), TWO, (f"chart-{i}", "new")) for i, r in
                  enumerate(files, 3)}, o)
    b = h.commit({r: layout(ONE, ("chart-2", "B"), (f"chart-{i}", "neu")) for i, r in
                  enumerate(files, 3)}, o, by="B")
    h.git().close()
    code = ("import sys; from ferrodac.core.gitmerge import *\n"
            "path, own, a, b = sys.argv[1:]\n"
            "with Git(path, {'GIT_OBJECT_DIRECTORY': own,\n"
            "                'GIT_ALTERNATE_OBJECT_DIRECTORIES': path + '/objects'}) as g:\n"
            "    for a, b in ((a, b), (b, a)):\n"
            "        p = GitMerge(g, (), ('x', 'x')).plan(a, b)\n"
            "        print(g.line('rev-parse', p.commit + '^{tree}'))\n")
    for seed in "1234":
        os.mkdir(tmp_path / seed)
    runs = [subprocess.Popen(
        [sys.executable, "-c", code, h.path, str(tmp_path / seed), a, b], stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONHASHSEED": seed}) for seed in "1234"]
    assert len({line for p in runs for line in p.communicate(timeout=60)[0].split()}) == 1
    assert not any(p.returncode for p in runs)


# --- what an older version has left out ------------------------------------------------------

def test_what_an_older_version_left_out_is_put_back_once(h, start):
    full = layout(ONE, TWO, theme={"mode": "dark"})
    less = layout(("chart-1", "new"), TWO)
    o = h.commit({MAIN: full}, start)
    old = h.commit({MAIN: less}, o, by="S", version="1.4.0")
    m = h.merge(o, old)
    assert json.loads(m.files[MAIN])["layout"]["theme"] == {"mode": "dark"}
    assert panels(m.files[MAIN]) == [("chart-1", "new"), TWO]
    assert m.plan.repaired == [MAIN] and m.commit.parents == (old,)
    assert m.commit.by == "ferroDAC" and m.commit.at == T0 + 60 * h.n
    # Another bench makes the same commit, to the byte, and one that has it does nothing.
    a = h.commit({"docs/a.md": b"a\n"}, o)
    assert h.merge(a, old).commit.parents == (a, m.plan.commit)
    assert h.merge(m.plan.commit, old).plan.how == ""
    # Whoever has made a commit on top of it with 1.5 has seen it. It is their decision then.
    seen = h.commit({"docs/b.md": b"b\n"}, old, by="B")
    assert h.merge(o, seen).plan.how == "fast-forward" and not h.merge(o, seen).plan.repaired
    # What a person changed with 1.4 is no such thing.
    old = h.commit({MAIN: layout(ONE, theme={"mode": "dark"})}, o, by="S", version="1.4.6")
    assert not h.merge(o, old).plan.repaired


def test_what_an_older_version_left_out_of_a_file_that_only_it_changed(h, start):
    """Our own commits can be of 1.4, too: the first merge after the update."""
    o = h.commit({MAIN: layout(ONE, TWO, theme={"mode": "dark"})}, start)
    a = h.commit({MAIN: layout(("chart-1", "new"), TWO)}, o, version="1.4.0")
    b = h.commit({"docs/b.md": b"b\n"}, o, by="B")
    m = h.both(a, b)
    assert json.loads(m.files[MAIN])["layout"]["theme"] == {"mode": "dark"}
    assert m.plan.repaired == [MAIN]


@pytest.mark.parametrize("edit", [False, True], ids=["nothing of our own", "an edit beside it"])
def test_a_question_closed_without_a_choice_is_told_and_a_persons_choice_is_not(h, start, edit):
    """A person keeps the value in force. A 1.4.0 writes the layout without the question, and
    somebody with 1.5 has gone on from there, so it is not put back."""
    shared = {"arrangement": {"node": "panel"}, "panel_order": {"chart-1": ["u/ch2", "u/ch1"]}}

    def full(*charts):
        return json.dumps({**json.loads(layout(*charts)), **shared}).encode()
    o = h.commit({MAIN: full(ONE, TWO)}, start)
    asked_raw = h.both(h.commit({MAIN: full(("chart-1", "A"), TWO)}, o),
                       h.commit({MAIN: full(("chart-1", "B"), TWO)}, o, by="B")).files[MAIN]
    doc = json.loads(asked_raw)
    (entry,) = doc["_conflicts"]
    # In git both values carry the name of their PC: so each of the two benches finds its own.
    assert {v["bench"] for v in entry["values"]} == {"A", "B"}
    asked = h.commit({MAIN: asked_raw}, o)
    beside = json.loads(asked_raw)
    beside["layout"]["panels"][1]["title"] = "ours"
    ours = h.commit({MAIN: json.dumps(beside).encode()}, asked) if edit else asked
    kept = answer.keep(classify(MAIN).schema, doc, [entry], Claim(None, "", "", "Ben", "B"))
    bare = {k: v for k, v in doc.items() if k != "_conflicts"}
    dropped = {k: v for k, v in bare.items() if k not in shared}
    for what, told in ((kept, False), (bare, False), (dropped, True)):
        theirs = h.commit({MAIN: json.dumps(what).encode()}, asked, by="B",
                          version="1.4.0" if told else "1.5.0")
        if told:
            theirs = h.commit({"docs/b.md": b"b\n"}, theirs, by="C")
        plan = h.both(ours, theirs).plan if edit else h.merge(ours, theirs).plan
        assert plan.how == ("merge" if edit else "fast-forward")
        assert [(rel, e["field"]) for rel, e in plan.gone] == (
            [(MAIN, entry["field"])] if told else []), what


# --- the hub's records ------------------------------------------------------------------------

def record(n, *charts, at=0, **more):
    """(number, when it was published, its files), as the merge gets it."""
    rec = R.record_of({"project.json": project(**more), MAIN: layout(*charts)}, {}, n)
    return n, T0 + at, R.documents(rec)


def test_a_record_that_both_have_taken_in_is_the_base(h, start):
    """Each writes it into its own folder and commits it. Seen from git's merge base both have
    made the same chart, and one has made another one of it since."""
    two, three = record(2, ONE, TWO), record(3, ONE, TWO, THREE)
    a = h.commit({MAIN: three[2][MAIN]}, start, record="3")
    b = h.commit({MAIN: three[2][MAIN]}, start, by="B", record="3")
    a = h.commit({MAIN: layout(ONE, TWO)}, a, record="3")                   # A deletes it
    b = h.commit({MAIN: layout(ONE, ("chart-2", "B"), THREE)}, b, by="B", record="3")
    m = h.both(a, b, records=(two, three))
    assert panels(m.files[MAIN]) == [ONE, ("chart-2", "B")] and not m.plan.asked


def test_a_record_that_is_newer_than_gits_merge_base(h, start):
    """A took record 2 in before he merged B's first commit, B after it. So git's merge base is
    B's first commit, and record 2 is newer: both have had it."""
    p, own, z = ("chart-p", "P"), ("chart-w", "W"), ("chart-z", "Z")
    known = (record(1, ONE, TWO), record(2, ONE, TWO, p), record(3, ONE, TWO, own))
    a, b = (h.commit({f"docs/{who}.md": b"1"}, start, by=who, record="1") for who in "AB")
    a = h.commit({MAIN: known[2][2][MAIN]}, a, record="3")
    a = h.commit({"docs/B.md": b"1"}, a, b, record="3")                     # merges b
    b = h.commit({MAIN: layout(ONE, TWO, p, z)}, b, by="B", record="2")
    m = h.both(a, b, records=known)
    assert sorted(panels(m.files[MAIN])) == [ONE, TWO, own, z]


@pytest.mark.parametrize("version, says", [("1.5.0", ""), ("1.5.0", "2"), ("1.4.6", "")])
@pytest.mark.parametrize("rel", [MAIN, "source_colors.json"])
def test_a_setting_that_one_tried_and_the_other_one_wants(h, start, rel, version, says):
    """A changes a chart and takes it back. After that B makes the same change, to keep it.
    Nobody else touches it, so it stays; that both have had it once was a coincidence. A 1.4.6
    does not say whether it had it from a record: there it could be A who took B's back."""
    was, now = (_colours(p1="#4fc3f7"), _colours(p1="#e57373")) if rel != MAIN else \
        (layout(ONE, TWO), layout(("chart-1", "One (log)"), TWO))
    known = [record(2, ONE, TWO)] if says else []
    more = {"record": says, "version": version}
    start = h.commit({rel: was}, start, **more)
    a = h.commit({rel: was}, h.commit({rel: now}, start, **more), **more)
    b = h.commit({rel: now, "docs/b.md": b"b\n"}, start, by="B", **more)
    kept = version != "1.4.6" or rel != MAIN
    assert h.both(a, b, records=known).files[rel] == (now if kept else was)


def test_a_first_sync_with_the_record_in_common(h, start):
    """A folder that the hub had made, and only now gets its repository."""
    known = [record(7, ONE, TWO)]
    n = h.commit(known[0][2], by="N", record="7")
    n = h.commit({MAIN: layout(ONE, TWO, ("chart-3", "N"))}, n, by="N", record="7")
    a = h.commit({MAIN: layout(("chart-1", "A1"), TWO)}, start, record="7")
    m = h.both(a, n, records=known)
    assert panels(m.files[MAIN]) == [("chart-1", "A1"), TWO, ("chart-3", "N")]


@pytest.mark.parametrize("exact", [True, False])
def test_a_bench_that_was_away_learns_from_exact_commits(h, start, exact):
    """Record 2 brought chart 3 and record 3 a new title for it. C has only seen the newer one,
    B has changed the title since the older one. That C has had chart 3 by record 2 as well
    says B's commit; else each of them seems to have made a chart 3 of his own."""
    known = [record(3, ONE, TWO, ("chart-3", "by C"), at=9999)]
    b = h.commit({MAIN: layout(ONE, TWO, THREE)}, start, by="B", record="2" + " exact" * exact)
    b = h.commit({MAIN: layout(ONE, TWO, ("chart-3", "by B"))}, b, by="B", record="2")
    c = h.commit({MAIN: known[0][2][MAIN]}, start, by="C", record="3", at=T0 + 10**4)
    m = h.both(b, c, records=known)
    assert len(panels(m.files[MAIN])) == (3 if exact else 4) and len(m.plan.asked) == exact


def test_nothing_of_our_own(h, start):
    """If all that we have is records written down, and theirs has the same: no merge. A commit
    that may hold an edit stays in the history, also if its content is there already."""
    three = record(3, ONE, TWO, THREE)
    a = h.commit({MAIN: three[2][MAIN]}, start, record="3 exact")
    b = h.commit({MAIN: three[2][MAIN], "docs/b.md": b"b\n"}, start, by="B", record="3 exact")
    m = h.merge(a, b, records=[three])
    assert (m.plan.how, m.plan.commit, set(m.plan.changed)) == ("nothing own", b, {"docs/b.md"})
    for own in (h.commit({MAIN: three[2][MAIN]}, start, record="3"),
                h.commit({MAIN: three[2][MAIN], "docs/b.md": b"b\n"}, start,
                         record="3 exact")):
        m = h.merge(own, b, records=[three])
        assert m.plan.how == "merge" and m.commit.parents == (own, b)
        assert m.files == h.files(b)


def test_what_the_message_gets(h, start):
    """The newest record that a commit below names goes to ``trailers`` with the typed files."""
    a = h.commit({"docs/a.md": b"a\n"}, start, record="4")
    b = h.commit({"docs/b.md": b"b\n"}, start, by="B", record="6")
    b = h.commit({"docs/b.md": b"c\n"}, b, by="B")
    got = []
    m = h.merge(a, b, subject="Merge 'x'", trailers=lambda files, n: got.append((files, n)) or
                f"ferroDAC-Version: 1.5.0\n{gitbase.record_line(n)}")
    ((files, n),) = got
    assert n == 6 and set(files) == {"project.json", MAIN}
    assert m.message.strip() == "Merge 'x'\n\nferroDAC-Version: 1.5.0\nferroDAC-Record: 6"
    assert m.commit.record == 6 and m.commit.by == "Test"


# --- how much it reads --------------------------------------------------------------------------

def test_only_what_differs_is_read_and_a_large_file_never(h, start, monkeypatch):
    many = {f"docs/{i}.md": b"%d\n" % i for i in range(50)}
    o = h.commit({**many, "movie.bin": b"\0" * 9}, start)
    a = h.commit({"docs/1.md": b"a\n", "movie.bin": b"\0a", "docs/big.md": b"a" * 3000,
                  "docs/scan.pdf": b"%PDF a"}, o)
    b = h.commit({"docs/1.md": b"b\n", "movie.bin": b"\0b", "docs/big.md": b"b" * 3000,
                  "docs/scan.pdf": b"%PDF b"}, o, by="B")
    monkeypatch.setattr(gitmerge, "TEXT_MAX", 1000)
    asked = []
    ask = Git._ask
    monkeypatch.setattr(Git, "_ask", lambda self, how, sha: (
        asked.append(sha) if how == "--batch" else None, ask(self, how, sha))[1])
    with h.git() as git:
        plan = GitMerge(git, (), ("T", "t@x")).plan(a, b)
        read, entries = set(asked), {**git.tree(o), **git.tree(a)}
    names = {rel for rel, (_m, sha) in entries.items() if sha in read}
    assert names == {"docs/1.md", MAIN, "project.json"} and len(plan.copies) == 4


def test_what_a_merge_costs(h, start, record_property):
    """The number of processes counts on Windows, where one takes 30 ms. With 100 commits on
    each side it is the same as with one."""
    many = {f"layouts/{x}.json": layout(ONE, TWO) for x in "abcdef"}
    a = b = h.commit(many, start)
    for i in range(100):
        rel = f"layouts/{'abcdef'[i % 6]}.json"
        a = h.commit({rel: layout(("chart-1", f"A{i}"), TWO)}, a, record=f"{i // 9 + 1}")
        b = h.commit({rel: layout(ONE, ("chart-2", f"B{i}"))}, b, by="B", record=f"{i // 9 + 1}")
    with h.git() as git:
        t = time.perf_counter()
        GitMerge(git, (), ("T", "t@x")).plan(a, b)
        took = time.perf_counter() - t
    record_property("measured", f"a merge of 100 and 100 commits, computed: {took:.2f} s, "
                                f"{git.calls} git processes")
    assert git.calls <= 14
