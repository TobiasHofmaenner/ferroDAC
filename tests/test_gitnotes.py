"""What is noted about a project folder in .git/ferrodac/ (core/gitnotes.py, DESIGN §8.2)."""

import json
import os
import time

import pytest

from ferrodac.core import gitnotes
from ferrodac.core.gitnotes import missing

DOCS = {f"docs/{i}.md" for i in range(6)}
DATA = {f"data/{i}.csv" for i in range(10)}
OWN = {"project.json", "sources.json", "layouts/Main.json"}
ALL = {*DOCS, *DATA, *OWN, "README.md", "conflicts/a.md"}


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "p" / ".git").mkdir(parents=True)
    return str(tmp_path / "p")


@pytest.mark.parametrize("gone, meant, lost", [         # of ALL
    ({"docs/1.md"}, (), ()),                                    # people delete documents
    (DOCS - {"docs/1.md"}, (), ()),                             # tidied up, but one is left
    (DOCS, (), DOCS),                                           # the whole folder is away
    (DOCS, {"docs/1.md"}, DOCS - {"docs/1.md"}),                # one of them on purpose
    (DOCS, DOCS, ()),
    (DOCS, {"docs/1.md", "docs/2.md"}, ()),                     # fewer than so many are left
    ({"README.md", "conflicts/a.md"}, (), ()),
    ({"layouts/Main.json"}, (), {"layouts/Main.json"}),         # only ferroDAC deletes these
    ({"layouts/Main.json"}, {"layouts/Main.json"}, ()),
    ({"layouts/Main.json", "docs/1.md"}, (), {"layouts/Main.json"}),
    (ALL, (), ALL - {"conflicts/a.md"}),                        # everything is gone
    ({"docs/1.md", "docs/2.md", *(DATA - {"data/0.csv"})}, (),  # more than half of all
     {"docs/1.md", "docs/2.md", *(DATA - {"data/0.csv"})}),
])
def test_what_is_missing_though_nobody_has_deleted_it(gone, meant, lost):
    assert missing(set(gone), set(meant), ALL) == set(lost)


@pytest.mark.parametrize("gone, meant, new, lost", [
    ({"a.md", "b.md"}, (), (), ()),                             # a person who tidies up
    ({"a.md", "b.md", "docs/c.md"}, (), (), {"a.md", "b.md", "docs/c.md"}),    # nobody does that
    ({"a.md", "b.md", "docs/c.md"}, {"a.md"}, (), {"b.md", "docs/c.md"}),
    ({"a.md", "b.md", "docs/c.md"}, (), {"docs/new.md"}, ()),   # he has written another one
    ({"a.md", "b.md", "docs/c.md"}, (), {"layouts/New.json"},   # (that was ferroDAC)
     {"a.md", "b.md", "docs/c.md"}),
])
def test_a_small_project(gone, meant, new, lost):
    """Less than five files are never "a whole lot". But if nothing is left of what people had
    in the project, its folder was emptied: ferroDAC has written its own files again since."""
    every = {*OWN, ".gitignore", "a.md", "b.md", "docs/c.md", "conflicts/a.md"}
    assert missing(gone, set(meant), every, new) == set(lost)


@pytest.mark.parametrize("new, lost", [
    ({"data/new.csv"}, ()), ({"docs/new.md"}, DATA), ({"data.csv"}, DATA)])
def test_the_files_of_a_folder_that_is_in_use_were_replaced(new, lost):
    """Last week's tables are gone, and this week's are there."""
    every = ALL | {f"media/{i}.jpg" for i in range(10)}
    assert missing(set(DATA), set(), every, new) == set(lost)


def test_the_marks_of_deleted_files(folder, tmp_path):
    names = ["layouts/Main.json", "docs/Prüfung 'x'.md", "docs/" + "n" * 250, "docs/odd \udcff.md"]
    assert gitnotes.marks(folder) is None                       # an older version was here last
    gitnotes.deleted(folder, *names)
    assert gitnotes.marks(folder) == set(names)
    gitnotes.unmark(folder, [names[0], "never marked"])
    assert gitnotes.marks(folder) == set(names[1:])
    gitnotes.unmark(folder, names)
    assert gitnotes.marks(folder) == set()                      # … and this one since then
    plain = tmp_path / "no git"
    plain.mkdir()
    gitnotes.deleted(str(plain), "a.md")
    assert not list(plain.iterdir()) and gitnotes.marks(str(plain)) is None


def test_a_mark_that_cannot_be_written_stops_nobody(folder):
    with open(os.path.join(folder, ".git", "ferrodac"), "w"):
        pass
    gitnotes.deleted(folder, "a.md")
    assert not gitnotes.marks(folder)


def test_a_new_folder_begins(folder):
    gitnotes.begin(folder), gitnotes.begin(folder)
    assert gitnotes.marks(folder) == set()


@pytest.mark.parametrize("raw", ["", "[]", "1", '{"a.md": 1}', '{"a.md": {"kind": "held"}}', "\0"])
def test_notes_that_nobody_can_read(folder, raw):
    good = {"kind": "held", "why": "", "has": None}
    assert gitnotes.behind(folder) == {}
    os.makedirs(gitnotes.path(folder))
    with open(gitnotes.path(folder, "behind.json"), "w") as fh:
        fh.write(raw)
    assert gitnotes.behind(folder) == {}
    with open(gitnotes.path(folder, "behind.json"), "w") as fh:
        json.dump({"a.md": good, "b.md": None}, fh)
    assert gitnotes.behind(folder) == {"a.md": good}


def test_nobody_waits_for_an_old_journal(tmp_path):
    journal = str(tmp_path / "p.taking")
    assert not gitnotes.at_work(journal)
    with open(journal, "w"):
        pass
    assert gitnotes.at_work(journal)
    for age in (100, -100):                                     # (the clock was put back)
        os.utime(journal, (time.time() - age,) * 2)
        assert not gitnotes.at_work(journal)
