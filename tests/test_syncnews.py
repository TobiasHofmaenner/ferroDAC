"""What a sync tells the user (``ferrodac/ui/syncnews.py``): sentences that are true, and that
fit into the one line of a status bar. What the app does with them: test_projectsync.py."""

from __future__ import annotations

import pytest

from ferrodac.core.projectgit import SyncResult
from ferrodac.ui.syncnews import news

BAR = 268                       # characters that fit in, in a window of 1600 pixels


def say(told=None, **what) -> list:
    return news(SyncResult(True, "Merged.", **what), "", told)


def test_whose_version_is_in_the_copy():
    """The merge says it. (By the names of the PCs nobody can tell: two can have the same one.)"""
    assert say(copies=[("docs/a.md", "conflicts/docs/a (Lab).md", "Lab")]) == [
        "Both sides had changed docs/a.md. This PC's version stays; the one from Lab is in "
        "conflicts/docs/a (Lab).md."]
    assert say(copies=[("docs/a.md", "conflicts/docs/a (Lab).md", None)]) == [
        "There was another version of docs/a.md already. It stays; this PC's is in "
        "conflicts/docs/a (Lab).md."]
    assert say(copies=[("docs/a.md", "conflicts/docs/a (Lab).md", "")]) == [
        "docs/a.md was changed here and by others in the same moment. This PC's version stays; "
        "the other one is in conflicts/docs/a (Lab).md."]


def test_several_copies_and_questions_are_one_line():
    names = [f"docs/note {i}.md" for i in range(9)]
    copies = [(n, f"conflicts/{n[:-3]} (a-pc-with-a-long-name 2026-12-31 0123abcd).md", "Lab")
              for n in names[:4]]
    asked = [("layouts/Main.json", "title of the chart Pressure"), ("layouts/Main.json", "unit")]
    lines = say(copies=copies, asked=asked)
    assert lines == [
        "Both sides had changed docs/note 0.md, docs/note 1.md, docs/note 2.md and 1 more. This "
        "PC's versions stay; the others are in conflicts/.",
        "In layout Main both sides had changed: title of the chart Pressure, unit. One value is "
        "in force, the other is kept."]
    assert len(" ".join(lines)) < BAR
    assert say(copies=[(n, f"conflicts/{n}", None) for n in names[:2]]) == [
        "There were other versions of docs/note 0.md, docs/note 1.md already. They stay; this "
        "PC's are in conflicts/."]
    [line] = say(asked=[(f"layouts/{n}.json", "unit") for n in "ABCDE"])
    assert line == ("In layout A, layout B, layout C and 2 more both sides had changed the same "
                    "values. One of each is in force, the others are kept.")
    # of the two kinds there is one line each
    assert len(say(copies=copies + [(n, f"conflicts/{n}", None) for n in names[4:]])) == 2


@pytest.mark.parametrize("why, says", [
    ("data/x.csv is open in another program", "data/x.csv is open in another program, or "
     "write-protected. Everything else is synced; this file follows as soon as that is over."),
    ("data/x.csv: Input/output error", "data/x.csv could not be replaced: Input/output error. "
     "Everything else is synced; this file follows as soon as that works."),
    ("data/x.csv: it is being written all the time", "data/x.csv could not be replaced: it is "
     "being written all the time. Everything else is synced; this file follows as soon as that "
     "works."),
])
def test_why_a_file_could_not_be_replaced(why, says):
    """Nobody waits for a program that does not exist to be closed. And it is said once."""
    told: set = set()
    behind = {"data/x.csv": {"kind": "held", "why": why}}
    assert say(told, behind=behind) == [says]
    assert say(told, behind=behind) == []
    assert say(told, pulled=["data/x.csv"]) == ["data/x.csv is up to date now."]
    assert not told


def test_files_that_wait_for_different_reasons():
    held = {rel: {"kind": "held", "why": f"{rel}{why}"} for rel, why in {
        "a.csv": ": Input/output error", "b.csv": " is open in another program",
        "c.csv": ": Input/output error"}.items()}
    assert [line.partition(". ")[0] for line in say(behind=held)] == [
        "a.csv, c.csv could not be replaced: Input/output error",
        "b.csv is open in another program, or write-protected"]
