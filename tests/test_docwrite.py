"""The editor's save (``ferrodac/ui/docwrite.py``, Qt-free): the editor writes its whole
text, and what git, a colleague or another program brought into the file meanwhile stays.
The same with the real page: test_docs_save.py."""

from __future__ import annotations

import os
import random
import threading
import time

import pytest

from ferrodac.core import gitmerge
from ferrodac.core.projectlock import project_lock
from ferrodac.core.sharedstate import text3
from ferrodac.ui import docwrite
from ferrodac.ui.docwrite import project_of, save_text

BASE = "# Run 7\n\npressure 1e-6\n\nleak found\n\ndone\n"


@pytest.fixture
def doc(tmp_path):
    """A document of a project with a git remote: doc(text) -> its path."""
    (tmp_path / "project.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text('[remote "origin"]\n', encoding="utf-8")
    (tmp_path / "docs").mkdir()

    def make(text=BASE, name="run.md", ends="\n"):
        path = tmp_path / "docs" / name
        path.write_bytes(text.replace("\n", ends).encode("utf-8"))
        return str(path)
    return make


def _raw(path):
    with open(path, "rb") as fh:
        return fh.read()


def _copies(tmp_path):
    return {p.relative_to(tmp_path).as_posix(): p.read_bytes().decode("utf-8")
            for p in sorted((tmp_path / "conflicts").rglob("*")) if p.is_file()}


# --- what came meanwhile stays ----------------------------------------------------------------------

def test_a_colleague_s_lines_stay(doc, tmp_path):
    path = doc(BASE.replace("# Run 7\n", "# Run 7\n\nby Bob\n").replace("done\n", "done\nand vented\n"))
    now, copy = save_text(path, BASE, BASE.replace("leak found", "leak found at the valve"))
    assert now == "# Run 7\n\nby Bob\n\npressure 1e-6\n\nleak found at the valve\n\ndone\nand vented\n"
    assert _raw(path).decode() == now and copy == "" and _copies(tmp_path) == {}


def test_what_a_colleague_took_out_stays_out(doc):
    path = doc(BASE.replace("pressure 1e-6\n\n", ""))
    assert save_text(path, BASE, BASE + "more\n")[0] == \
        "# Run 7\n\nleak found\n\ndone\nmore\n"


def test_what_the_editor_took_out_is_no_other_version(doc, tmp_path):
    path = doc(BASE + "by Bob\n")
    mine = BASE.replace("pressure 1e-6\n\n", "")
    assert save_text(path, BASE, mine) == (mine + "by Bob\n", "")
    assert _copies(tmp_path) == {}


def test_the_same_line_the_editor_s_stays_and_the_other_is_kept(doc, tmp_path):
    theirs = BASE.replace("1e-6", "2e-6").replace("done\n", "done\nby Bob\n")
    path = doc(theirs)
    mine = BASE.replace("1e-6", "3e-6")
    now, copy = save_text(path, BASE, mine)
    assert now == mine.replace("done\n", "done\nby Bob\n")     # and all else of it is in
    copies = _copies(tmp_path)
    assert list(copies.values()) == [theirs]
    name = next(iter(copies))
    assert name == os.path.relpath(copy, tmp_path).replace(os.sep, "/")
    # as a merge calls its copies: it must know this one for a copy, too
    stem = name.removeprefix("conflicts/docs/").removesuffix(".md")
    assert gitmerge._COPY.sub("", stem) == "run" and stem != "run"
    # what the editor saves next was made from this one: there is nothing to keep any more
    assert save_text(path, mine, "x\n" + mine) == ("x\n" + now, "")
    assert _copies(tmp_path) == copies


@pytest.mark.parametrize("both", [True, False])
def test_both_write_at_the_end_of_the_log(doc, tmp_path, monkeypatch, both):
    """Where nobody changed a line of the other: the colleague's lines first, they are older."""
    monkeypatch.setattr(text3, "KEEP_BOTH_ADDITIONS", both)
    path = doc(BASE + "by Bob\n")
    now, copy = save_text(path, BASE, BASE + "typed")          # (the line is not finished yet)
    assert now == (BASE + "by Bob\ntyped\n" if both else BASE + "typed")
    assert list(_copies(tmp_path).values()) == ([] if both else [BASE + "by Bob\n"])
    assert bool(copy) != both


def test_a_line_below_the_one_that_is_being_typed(doc, tmp_path):
    base = BASE + "the pump is"                                # saved in a pause
    path = doc(base + "\nby Bob\n")
    assert save_text(path, base, base + " loud") == (base + " loud\nby Bob\n", "")
    # and the line above it, and one that Bob has changed right below
    base, now = "a\nthe pump\nb\n", "a\nby Bob\nthe pump\nb, too\n"
    assert save_text(doc(now), base, "a\nthe pump is loud\nb\n") == (
        "a\nby Bob\nthe pump is loud\nb, too\n", "")
    assert _copies(tmp_path) == {}


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("both", [True, False])
def test_two_people_keep_a_log(doc, tmp_path, monkeypatch, both, seed):
    """One types at the end of the log, with pauses, and may not have got the answer to the
    last save when he types on. The other one's lines come by git, at the end as well."""
    monkeypatch.setattr(text3, "KEEP_BOTH_ADDITIONS", both)
    rnd = random.Random(seed)
    path, base = doc("log\n"), "log\n"
    text, typed, by_bob = base, "", []
    for n in range(40):
        do = rnd.random()
        if do < 0.5:
            more = f"{n}a " if rnd.random() < 0.7 else f"{n}a\n"
            typed, text = typed + more, text + more
        elif do < 0.7:
            by_bob.append(f"Bob {n}")
            log = docwrite.read_lines(path)[0]
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(log + "\n" * (not log.endswith("\n")) + by_bob[-1] + "\n")
        else:
            now, copy = save_text(path, base, text)
            assert not (copy and both)
            base = text
            if rnd.random() < 0.6 and now.endswith(typed.split("\n")[-1]):
                base = text = now                              # the page has taken it
    now = save_text(path, base, text)[0].split("\n")
    kept = "\n".join(_copies(tmp_path).values()).split("\n")
    assert [x for x in now if x in by_bob] == [x for x in by_bob if both or x in now]
    assert set(by_bob) <= {*now, *kept} and (kept == [""] or not both)
    assert [x for x in now if x and x not in ("log", *by_bob)] == [
        x for x in typed.split("\n") if x]


def test_one_version_makes_one_copy(doc, tmp_path):
    for _ in range(2):                                         # (two views of one file)
        save_text(doc(BASE.replace("1e-6", "2e-6")), BASE, BASE.replace("1e-6", "3e-6"))
    assert len(_copies(tmp_path)) == 1


def test_a_line_that_was_only_taken_out_leaves_no_copy(doc, tmp_path):
    path = doc(BASE.replace("leak found\n", ""))
    mine = BASE.replace("leak found", "leak found at the valve")
    assert save_text(path, BASE, mine) == (mine, "")


@pytest.mark.parametrize("ends", ["", "\n"])
def test_the_end_of_the_last_line_stays_as_it_is(doc, ends):
    base = "a\nb\nc" + ends
    assert save_text(doc("by Bob\n" + base), base, base.replace("c", "typed"))[0] == \
        "by Bob\na\nb\ntyped" + ends
    assert save_text(doc(base.replace("b", "by Bob")), base, "x\n" + base)[0] == \
        "x\na\nby Bob\nc" + ends


def test_nothing_new_is_not_written(doc):
    path = doc()
    was = os.stat(path)
    assert save_text(path, BASE, BASE) == (BASE, "")
    assert os.stat(path).st_mtime_ns == was.st_mtime_ns and os.stat(path).st_ino == was.st_ino


def test_a_live_session_is_saved_by_every_member(doc, tmp_path):
    """Two people type at once, and git brings what the other one's app has saved: that is
    this text a moment earlier, or a moment later, and no other version of it."""
    first, later = BASE + "the pump is lo", BASE + "the pump is loud\nand hot"
    assert save_text(doc(first), BASE, later) == (later, "")
    assert save_text(doc(later), BASE, first) == (later, "")
    assert _copies(tmp_path) == {}


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("both", [True, False])
def test_nobody_s_line_gets_lost(doc, tmp_path, monkeypatch, both, seed):
    """Two sides change, add and take out lines anywhere. Whatever a side wrote is in the
    document afterwards, or, if it is the file's, in the copy; and nothing is there twice."""
    monkeypatch.setattr(text3, "KEEP_BOTH_ADDITIONS", both)
    rnd = random.Random(seed)
    base = [rnd.choice(["", f"line {i}"]) for i in range(30)]

    def side(who):
        lines = list(base)
        for n in range(rnd.randint(1, 6)):
            at, do = rnd.randrange(len(lines)), rnd.random()
            lines[at:at + (do < 0.6)] = [] if do < 0.2 else [f"{who} {n}"]
        return lines
    mine, theirs = side("mine"), side("theirs")
    now, copy = save_text(doc("\n".join(theirs)), "\n".join(base), "\n".join(mine))
    got, kept = now.split("\n"), "".join(_copies(tmp_path).values())
    assert {x for x in mine if x.startswith("mine")} <= set(got)
    assert {x for x in theirs if x.startswith("theirs")} <= {*got, *kept.split("\n")}
    assert all(got.count(x) == 1 for x in got if x.startswith(("mine", "theirs")))


# --- the file itself --------------------------------------------------------------------------------

@pytest.mark.parametrize("ends", ["\n", "\r\n"])
def test_the_line_ends_of_the_file_stay(doc, tmp_path, ends):
    """The editor knows only one line end. A file that came from Windows (or did not)
    keeps its own, or git shows every line as changed."""
    path = doc(BASE + "by Bob\n", ends=ends)
    assert save_text(path, BASE, BASE.replace("leak", "a leak"))[0] == \
        BASE.replace("leak", "a leak") + "by Bob\n"
    assert _raw(path) == (BASE.replace("leak", "a leak") + "by Bob\n").replace(
        "\n", ends).encode()
    theirs = _raw(path)
    save_text(path, BASE.replace("leak", "x leak"), BASE.replace("leak", "my leak"))
    assert [c.encode() for c in _copies(tmp_path).values()] == [theirs]    # byte by byte


def test_a_new_document_has_the_line_ends_of_this_computer(doc, tmp_path):
    path = str(tmp_path / "docs" / "new.md")
    assert save_text(path, "", "a\nb\n") == ("a\nb\n", "")
    assert _raw(path) == f"a{os.linesep}b{os.linesep}".encode()


def test_a_document_that_was_deleted_meanwhile_is_whole_again(doc):
    path = doc()
    os.remove(path)
    assert save_text(path, BASE, BASE + "more\n") == (BASE + "more\n", "")
    assert docwrite.read_lines(path)[0] == BASE + "more\n"


def test_a_file_that_is_no_text_is_not_written_over(doc, tmp_path):
    path = doc()
    with open(path, "wb") as fh:
        fh.write(b"\xff\xfe\x00 a picture")
    with pytest.raises(UnicodeDecodeError):
        save_text(path, BASE, "typed")
    assert _raw(path) == b"\xff\xfe\x00 a picture" and os.listdir(tmp_path / "docs") == ["run.md"]


def test_a_file_that_is_held_open_for_a_moment(doc, monkeypatch):
    """Windows refuses to replace a file that a virus scan or an editor has open."""
    path, replace, refused = doc(BASE + "by Bob\n"), os.replace, []

    def busy(src, dst):
        if len(refused) < 3:
            refused.append(dst)
            raise PermissionError(13, "in use", dst)
        replace(src, dst)
    monkeypatch.setattr(docwrite.os, "replace", busy)
    monkeypatch.setattr(docwrite, "REPLACE_PAUSE_S", 0.001)
    save_text(path, BASE, "x\n" + BASE)
    assert _raw(path).decode().replace("\r\n", "\n") == "x\n" + BASE + "by Bob\n" and refused


def test_a_save_that_fails_leaves_the_file_as_it_was(doc, tmp_path, monkeypatch):
    path = doc(BASE.replace("1e-6", "2e-6"))
    was = _raw(path)

    def full(*_a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(docwrite.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        save_text(path, BASE, BASE.replace("1e-6", "3e-6"))
    assert _raw(path) == was


@pytest.mark.parametrize("save", [
    lambda path: save_text(path, BASE, BASE + "more\n"),
    lambda path: docwrite.write_doc_file(path, lambda text: (text + "more\n", None))],
    ids=["the editor", "a procedure"])
def test_git_is_not_in_between(doc, tmp_path, monkeypatch, save):
    """Whoever puts a file in holds the folder's lock. A save waits for it and reads the
    file then, not before."""
    path, held = doc(), threading.Event()
    monkeypatch.setattr(type(project_lock(str(tmp_path))), "PATIENCE", 5)     # (a busy computer)

    def git():
        with project_lock(str(tmp_path)).hold("a sync"):
            held.set()
            time.sleep(0.02)
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write("by Bob\n" + BASE)
    t = threading.Thread(target=git)
    t.start()
    held.wait(5)
    save(path)
    t.join()
    assert _raw(path).decode() == "by Bob\n" + BASE + "more\n"


def test_a_long_table_with_a_few_different_values(doc, tmp_path):
    """No row in it is rare. Still, what the two have changed is one row each, far apart."""
    rows = [f"| {i % 50} | ok |\n" for i in range(1000)]
    mine, now = list(rows), list(rows)
    mine[333] = "| 33 | leak |\n"
    now[5] = "| 5 | open |\n"
    now.insert(667, "| | by Bob |\n")
    path = doc("".join(now))
    out, copy = save_text(path, "".join(rows), "".join(mine))
    now[333] = mine[333]
    assert out == "".join(now) and not copy and not _copies(tmp_path)


def test_a_long_document_does_not_hold_the_user_interface(doc):
    """The save runs in the GUI thread. 5,000 lines, half of them empty; what a merge of
    many changes takes: test_text3.py."""
    lines = [f"line {i}" if i % 2 else "" for i in range(5000)]
    base = "\n".join(lines)
    mine, theirs = base.replace("line 4001", "typed"), base.replace("line 701", "by Bob")
    best = 9.0
    for _ in range(3):
        path = doc(theirs)
        start = time.perf_counter()
        got = save_text(path, base, mine)
        best = min(best, time.perf_counter() - start)
        assert got == (mine.replace("line 701", "by Bob"), "")
    assert best < 0.25, best


# --- where the other version goes -------------------------------------------------------------------

@pytest.mark.parametrize("where", ["", "docs/a/b", "conflicts/docs"])
def test_the_copy_is_in_the_project_s_conflicts_folder(doc, tmp_path, where):
    doc()
    folder = tmp_path.joinpath(*where.split("/"))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "run (A 2026-12-30 3dcbad9c).md"
    path.write_text("theirs\n", encoding="utf-8", newline="")
    copy = save_text(str(path), "base\n", "mine\n")[1]
    rel = os.path.relpath(copy, tmp_path).replace(os.sep, "/")
    # (a copy of a copy is one of the document, and not one folder deeper)
    want = "/".join(filter(None, ("conflicts", where.removeprefix("conflicts/"), "run (on disk ")))
    assert rel.startswith(want) and rel.endswith(").md"), rel
    assert _copies(tmp_path)[rel] == "theirs\n"


def test_a_copy_s_name_is_possible_everywhere(doc, tmp_path):
    path = doc("theirs\n", name="Prüfstand " * 11 + "é.md")
    copy = save_text(path, "base\n", "mine\n")[1]
    assert len(os.path.relpath(copy, tmp_path).encode("utf-8")) <= 150
    assert os.path.basename(copy).startswith("Prüfstand") and copy.endswith(").md")
    if os.name != "nt":                                 # (Windows cannot have this one)
        copy = save_text(doc("theirs\n", name='a:b? "c".md'), "base\n", "mine\n")[1]
        assert os.path.basename(copy).startswith("a-b- -c- (on disk ")


def test_a_document_outside_a_project(tmp_path):
    path = tmp_path / "somewhere" / "note.txt"
    path.parent.mkdir()
    path.write_text("theirs\n", encoding="utf-8", newline="")
    assert project_of(str(path)) == str(tmp_path / "somewhere")
    copy = save_text(str(path), "base\n", "mine\n")[1]
    assert os.path.dirname(copy) == str(tmp_path / "somewhere" / "conflicts")


# --- a live session that was joined -----------------------------------------------------------------

ROOM = BASE + "said in the session\n"


@pytest.mark.parametrize("typed", ["", "typed now\n"])
def test_the_file_knows_more_than_the_session(doc, tmp_path, typed):
    """The hub keeps the text of the last session. Bob has worked on the document since,
    without a session, and git brought it. Whoever joins has it in the file, not in the
    editor. (Up to 1.4.6 the session's old text went over it, and so out to everybody.)"""
    path = doc(ROOM.replace("1e-6", "2e-6").replace("done\n", "done\nby Bob\n"))
    want = _raw(path).decode() + typed
    assert save_text(path, ROOM, ROOM + typed, joined=True) == (want, "")
    assert _raw(path).decode() == want


def test_the_session_knows_more_than_the_file(doc):
    path = doc(BASE)
    assert save_text(path, ROOM, ROOM + "typed now\n", joined=True)[0] == ROOM + "typed now\n"
    assert save_text(doc(""), ROOM, ROOM, joined=True)[0] == ROOM


def test_without_git_the_session_is_the_only_way(doc, tmp_path):
    """Nobody else brings what the others did in the session."""
    path = doc(BASE.replace("1e-6", "2e-6"))
    (tmp_path / ".git" / "config").write_text("", encoding="utf-8")
    assert save_text(path, ROOM, ROOM, joined=True)[0] == ROOM
