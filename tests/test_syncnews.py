"""What a sync tells the user (``ferrodac/ui/syncnews.py``): sentences that are true, and that
fit into the one line of a status bar. What the app does with them: test_projectsync.py."""

from __future__ import annotations

import pytest

from ferrodac.core.projectgit import SyncResult
from ferrodac.ui.syncnews import asked_at_save, news, renumbered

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
        "in force, the other is kept. Whoever wants that one opens the layout again and sets "
        "it."]
    assert all(len(line) < BAR for line in lines)       # (the end of both is in the log)
    assert say(copies=[(n, f"conflicts/{n}", None) for n in names[:2]]) == [
        "There were other versions of docs/note 0.md, docs/note 1.md already. They stay; this "
        "PC's are in conflicts/."]
    [line] = say(asked=[(f"layouts/{n}.json", "unit") for n in "ABCDE"])
    assert line == ("In layout A, layout B, layout C and 2 more both sides had changed the same "
                    "values. One of each is in force, the others are kept. Whoever wants one "
                    "of those sets it; in a layout, after opening it again.")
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


def test_what_a_save_says_of_the_questions_it_has_raised():
    """What counts now, that the other one is kept, and how somebody gets it."""
    me, file = {"bench": "here", "by": "B"}, {"at": "2026-12-31T10:00:00Z", "commit": "v7"}
    title = {"label": 'Chart "P" > title', "values": [{"value": "A1", **file},
                                                      {"value": "B1", **me}]}
    unit = {"label": 'Chart "P" > unit', "values": [{"deleted": True, **file},
                                                    {"value": "Pa", **me}]}
    there = {"label": 'Chart "Q"', "values": [{"deleted": True, **file}, {"kept": True, **me}]}
    here = {"label": 'Chart "R"', "values": [{"kept": True, **file}, {"deleted": True, **me}]}
    gone = {"label": 'Layout "Main"', "values": there["values"]}
    assert asked_at_save("Main", []) == []
    assert asked_at_save("Main", [title, unit]) == [
        'In layout “Main” others had changed the same: Chart "P" > title, Chart "P" > unit. What '
        "you set counts now, the other value is kept. Whoever wants that one opens the layout "
        "again and sets it."]
    assert asked_at_save("Main", [there]) == [
        'Others had deleted this in layout “Main”: Chart "Q". You have changed it, so it is in '
        "the layout again."]
    assert asked_at_save("Main", [here]) == [
        'Others had changed what you deleted in layout “Main”: Chart "R". So it stays. Whoever '
        "does not want it opens the layout again and deletes it."]
    assert asked_at_save("Main", [gone]) == [
        "Others had deleted layout “Main”, or given it another name. You have changed it, so it is "
        "there again."]
    assert len(asked_at_save("Main", [title, there, here])) == 3
    assert asked_at_save(None, [{"field": "x", "values": 5}]), "never raises"


def test_a_channel_with_another_name_is_said_of_the_layout_on_screen():
    """It goes on recording under the old name, which is a colleague's now."""
    main = {"panel": {"slider-5": "slider-u1", "chart-5": "chart-u2"}, "cursor": {"cur-3": "cur-u3"}}
    renamed = {"layouts/Main.json": main, "layouts/Other.json": {"panel": {"button-1": "button-u"}}}
    [line] = renumbered(renamed, "layouts/Main.json")
    assert line == (
        "In layout Main others had made channels of the same name. This PC's have a new one: "
        "slider-5 is slider-u1, cur-3 is cur-u3. Until the layout is opened again, this PC goes "
        "on recording under the old names.")
    assert renumbered(renamed, "") == [] == renumbered({}, "layouts/Main.json")
    assert renumbered({"layouts/Main.json": {"panel": {"chart-5": "x"}}}, "layouts/Main.json") == []
    [line] = news(SyncResult(True, "Merged.", renamed=renamed), "", None, "layouts/Other.json")
    assert "button-1 is button-u" in line and "a channel" in line
