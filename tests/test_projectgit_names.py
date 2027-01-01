"""Project files whose names are not plain ASCII sync like any other (2026-12-23).

git quotes such names in its output unless asked for them with ``-z``
("docs/Pr\\303\\274fbericht.md"), so two people's edits of ``docs/Prüfbericht.md`` were
reported as a conflict, and the project stopped syncing until somebody used git by hand.
"""

import shutil
import subprocess

import pytest

from ferrodac.core.projectgit import ProjectRepo
from ferrodac.core.sharedstate import classify
from ferrodac.core.sharedstate.files import DOCUMENT

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

NAMES = ["docs/log.md", "docs/Prüfbericht.md", "layouts/Übersicht.json",
         "reports/Prüfung/plot.svg", "docs/two words – 測定.md"]


@pytest.fixture
def two(tmp_path, monkeypatch):
    """(mine, theirs, write): two clones of one project."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    bare = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)

    def write(repo, rel, text):
        path = tmp_path / repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    write("a", "docs/first.md", "0\n")
    a = ProjectRepo(str(tmp_path / "a"))
    a.set_remote(str(bare))
    assert a.sync().ok
    ProjectRepo.clone(str(bare), str(tmp_path / "b"), allow_local=True)
    return a, ProjectRepo(str(tmp_path / "b")), write


@pytest.mark.parametrize("rel", NAMES)
def test_two_edits_of_one_file_never_block_the_sync(two, tmp_path, rel):
    a, b, write = two
    write("a", rel, "0\n")
    assert a.sync().ok and b.sync().ok
    write("b", rel, "theirs\n")
    assert b.sync().ok
    write("a", rel, "mine\n")
    res = a.sync()
    assert res.ok, res.message
    now = (tmp_path / "a" / rel).read_text(encoding="utf-8")
    if classify(rel).name == DOCUMENT:
        [(named, copy, _whose)] = res.copies
        assert now == "mine\n" and named == rel             # named as the user knows it
        assert (tmp_path / "a" / copy).read_text(encoding="utf-8") == "theirs\n"
    assert b.sync().ok
    assert (tmp_path / "b" / rel).read_text(encoding="utf-8") == now


@pytest.mark.parametrize("rel", NAMES)
def test_the_app_is_told_the_real_name_of_a_pulled_file(two, rel):
    """What it reloads after a sync: a quoted name matches nothing."""
    a, b, write = two
    write("b", rel, "theirs\n")
    assert b.sync().ok
    assert list(a.sync().pulled) == [rel]


def test_a_copy_of_a_file_is_named_after_it(two, tmp_path):
    from ferrodac.ui.syncnews import news
    a, b, write = two
    for name in ("a", "b"):
        write(name, "docs/Maße.txt", f"by {name}\n")
    assert b.sync().ok
    [line] = news(a.sync(), a.path)
    assert "docs/Maße.txt" in line and "conflicts/docs/Maße (" in line
