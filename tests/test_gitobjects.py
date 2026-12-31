"""``core/gitobjects``: what git has stored of a project. Whatever the user has set for git,
two benches read the same out of it; a damaged history is said in words; and no process stays."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from git_history import T0, History, layout, project

from test_proc import _gone

from ferrodac.core import gitobjects as O
from ferrodac.core.gitobjects import Commit, Git, GitFailed, Refused

NOTES = b"# Notes\n\nline one\nline two\nline three\n"


@pytest.fixture
def h(tmp_path):
    with History(tmp_path / "p.git") as history:
        yield history


@pytest.fixture
def odd(tmp_path, monkeypatch):
    """The user has set all of ``ODD``. Whatever runs on the side writes the file ``ran``."""
    hooks, attributes = tmp_path / "hooks", tmp_path / "attributes"
    hooks.mkdir()
    for name in ("post-index-change", "reference-transaction", "pre-commit", "post-commit"):
        (hooks / name).write_text(f"#!/bin/sh\necho ran > '{(tmp_path / 'ran').as_posix()}'\n")
        (hooks / name).chmod(0o755)
    attributes.write_text("* text eol=crlf merge=union working-tree-encoding=UTF-16\n")
    (tmp_path / "config").write_text(ODD.format(hooks=hooks.as_posix(),
                                                attributes=attributes.as_posix()))

    def on():
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "config"))
        return str(tmp_path / "config")
    yield on
    assert not (tmp_path / "ran").exists()


@pytest.fixture
def git(tmp_path):
    """A repository whose objects are files, to damage them."""
    subprocess.run(["git", "init", "-q", tmp_path / "p"], check=True)
    with Git(str(tmp_path / "p")) as g:
        yield g


def one(git, files, *parents, text="Edited", **env):
    """A commit of {path: bytes}."""
    ids = git.store([*files.values()])
    tree = git.write_tree({r: ("100644", i) for r, i in zip(files, ids, strict=True)})
    return git.commit(tree, parents, text, ("Test", "test@x"), env or None)


def _file(git, sha) -> Path:
    return Path(git.path, ".git", "objects", sha[:2], sha[2:])


def _damage(git, sha):
    path = _file(git, sha)
    os.chmod(path, 0o600)
    path.write_bytes(path.read_bytes()[:9] + b"no longer")


# --- reading and writing ----------------------------------------------------------------------

@pytest.mark.parametrize("settings", [False, True], ids=["plain", "odd"])
def test_what_is_written_is_read(git, odd, settings):
    if settings:
        git.env["GIT_CONFIG_GLOBAL"] = odd()
    files = {"a.md": b"a\r\nb\r\n", 'docs/Prüf "1".md': b"", "b.bin": bytes(range(256)) * 99,
             "docs/\udcff\n.txt": b"\0\n", "-x": b"100644\n"}
    a = one(git, files)
    b = one(git, {"a.md": b"a\r\nb\r\n", "new": b"\xff"}, a, text="Ünï\n\nBench: ferrodac@B")
    tree = git.tree(b)
    assert {r: git.blob(i) for r, (_m, i) in git.tree(a).items()} == files
    assert git.tree("") == {} and git.store([]) == []
    assert git.size(git.tree(a)["b.bin"][1]) == 256 * 99
    assert git.blob(git.tree(a)["b.bin"][1], 1000) is None
    (first, second) = git.commits(b)
    assert (first.sha, second.sha, second.parents, second.by, second.bench) == (
        a, b, (a,), "Test", "B")
    changes = git.changes([first, second])
    assert changes[a] == {r: (None, e) for r, e in git.tree(a).items()}
    assert set(changes[b]) == {"new", 'docs/Prüf "1".md', "b.bin", "docs/\udcff\n.txt", "-x"}
    assert changes[b]["new"] == (None, tree["new"]) and changes[b]["-x"][1] is None


def test_a_commit_knows_who_made_it(h):
    sha = [h.commit({"x": b"1"}, version="1.4.6", by="Lab"),
           h.commit({"x": b"2"}, version="", by="Somebody"),
           h.commit({"x": b"3"}, record="12 exact"),
           h.commit({"x": b"4"}, record="12", written=T0)]          # (made again: a rebase)
    with h.git() as git:
        known = {c.sha: c for c in git.commits(*sha)}
        assert [(known[s].bench, known[s].version, known[s].record, known[s].exact)
                for s in sha] == [("Lab", "1.4.6", None, False), ("Somebody", None, None, False),
                                  ("A", "1.5.0", 12, True), ("A", "1.5.0", None, False)]
        assert known[sha[1]].at == T0 + 120 and git.commits("--no-walk=unsorted", *sha[:2]) == [
            known[s] for s in sha[:2]]
        assert [O.old(v) for v in (None, "1.4.6", "1.5.0", "2.0")] == [True, True, False, False]


def test_the_order_of_commits_does_not_depend_on_who_asks(h):
    """Side by side by their time, and in the same second by their id. Never a commit before
    its parents, whatever the clocks say."""
    o = h.commit({"x": b"0"})
    a, b = (h.commit({"x": who}, o, at=T0 + 500) for who in (b"a", b"b"))
    a2, b2 = h.commit({"x": b"a2"}, a, at=T0 + 100), h.commit({"x": b"b2"}, b, at=T0 + 600)
    with h.git() as git:
        got = [c.sha for c in git.commits(a2, b2)]
        assert got == ([o, a, a2, b, b2] if a < b else [o, b, a, a2, b2])
        assert git.commits(a2, b2) == git.commits(b2, a2)


def test_a_merge_changes_what_its_first_parent_has_not(h):
    o = h.commit({"x": b"0"})
    a, b = h.commit({"a": b"a"}, o), h.commit({"b": b"b"}, o)
    m = h.commit({"b": b"b"}, a, b)
    with h.git() as git:
        assert set(git.changes(git.commits("--no-walk=unsorted", m))[m]) == {"b"}


def test_a_repository_with_sha256(tmp_path):
    with History(tmp_path / "p.git", "--object-format=sha256") as h:
        o = h.commit({"docs/n.md": NOTES})
        a = h.commit({"docs/n.md": NOTES.replace(b"one", b"1")}, o)
        b = h.commit({"docs/n.md": NOTES + b"four\n"}, o, by="B")
        assert len(a) == 64
        assert h.both(a, b).files == {"docs/n.md": NOTES.replace(b"one", b"1") + b"four\n"}


# --- the user's own git ---------------------------------------------------------------------------

#: settings that change what git prints, reads or writes, or that start something
ODD = """
[core]
    autocrlf = true
    safecrlf = true
    eol = crlf
    quotePath = false
    abbrev = 4
    splitIndex = true
    fsmonitor = {hooks}/post-commit
    untrackedCache = true
    fsync = none
    fsyncMethod = writeout-only
    commentChar = "#"
    hooksPath = {hooks}
    attributesFile = {attributes}
[i18n]
    commitEncoding = ISO-8859-1
    logOutputEncoding = ISO-8859-1
[log]
    showSignature = true
    diffMerges = on
    follow = true
    date = relative
    decorate = full
    showRoot = false
[format]
    pretty = oneline
[diff]
    renames = copies
    renameLimit = 1
    noprefix = true
    external = false
    algorithm = patience
[merge]
    conflictStyle = diff3
    renames = false
[color]
    ui = always
[commit]
    gpgSign = true
[user]
    useConfigOnly = true
[alias]
    log = status
"""


def _team(h):
    """Two commits that need all of the merge."""
    o = h.commit({"project.json": project(), "layouts/M.json": layout(("chart-1", "Ü")),
                  "docs/Prüfung.md": NOTES, "docs/n.md": NOTES, "x.sh": ("100755", b"x\r\n")})
    a = h.commit({"layouts/M.json": layout(("chart-1", "A")), "docs/n.md": b"A\r\n",
                  "docs/Prüfung.md": NOTES.replace(b"one", b"1")}, o, by="Prüfstand", record="3")
    b = h.commit({"layouts/M.json": layout(("chart-1", "Ü"), ("chart-2", "B")), "docs/n.md": b"B\n",
                  "docs/Prüfung.md": NOTES + "vier ü\n".encode()}, o, by="B", text="Änderung")
    return a, b


def test_the_users_settings_change_nothing(h, odd):
    a, b = _team(h)
    plain, before = h.merge(b, a), _beside_the_objects(h)
    odd()
    again = h.merge(b, a)
    assert again.entries == plain.entries and again.plan.copies == plain.plan.copies != []
    assert again.message == plain.message and _beside_the_objects(h) == before


def _beside_the_objects(h):
    h.git().close()                             # (all that ``h`` has to write is written)
    top = Path(h.path)
    return {p.relative_to(top).as_posix(): p.read_bytes() for p in top.rglob("*")
            if p.is_file() and "objects" not in p.parts}


def test_the_variables_of_a_hook_change_nothing(h, tmp_path, monkeypatch):
    """A ferroDAC that was started by a git has them: the way to that one's repository."""
    a, b = _team(h)
    plain = h.merge(b, a)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE", "GIT_SHALLOW_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_NAMESPACE", "x")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert h.merge(b, a).entries == plain.entries


def test_replaced_objects_are_one_pcs_view(h):
    """`git replace` and its refs stay on the PC where somebody has used it."""
    a, b = _team(h)
    plain = h.merge(a, b)
    with h.git() as git:
        git.cmd("replace", b, a)
    assert h.merge(a, b).entries == plain.entries


def test_objects_are_on_the_disk_before_a_branch_points_to_them(monkeypatch):
    """`git` says "done" before that by itself. Up to 2.35 it can only flush one by one, which
    for the 4,000 files of an `add` takes half a minute."""
    for version, one_by_one, many in (
            ((2, 30), {"core.fsyncObjectFiles": "true"}, {}),
            ((2, 35), {"core.fsyncObjectFiles": "true"}, {}),
            ((2, 36), {"core.fsync": "all", "core.fsyncMethod": "batch"}, None),
            ((3, 0), {"core.fsync": "all", "core.fsyncMethod": "batch"}, None)):
        monkeypatch.setattr(O, "_version", lambda _git, v=version: v)
        assert O.safe() == one_by_one and O.safe(many=True) == (one_by_one if many is None else many)
        assert one_by_one.items() <= Git("x").config.items()


def test_nothing_but_objects(h, tmp_path):
    """No index, no branch, no lock: whoever works in the folder does not notice a merge."""
    a, b = _team(h)
    before, temp = _beside_the_objects(h), tmp_path / "temp"
    temp.mkdir()
    with pytest.MonkeyPatch.context() as m:
        m.setattr("tempfile.tempdir", str(temp))
        h.merge(a, b)
    assert _beside_the_objects(h) == before and not [*temp.iterdir()]


# --- damaged, dead, or without an end ---------------------------------------------------------

@pytest.mark.parametrize("damage", [_damage, lambda git, sha: _remove(_file(git, sha))],
                         ids=["damaged", "missing"])
@pytest.mark.parametrize("what", ["file", "tree", "commit"])
def test_a_part_of_the_history_is_damaged(git, what, damage):
    """In words for the user, with the id for whoever helps him. Never half a merge."""
    from ferrodac.core.gitmerge import GitMerge
    o = one(git, {"docs/n.md": NOTES})
    a = one(git, {"docs/n.md": NOTES + b"a\n"}, o)
    b = one(git, {"docs/n.md": b"b\n" + NOTES}, o)
    (commit,) = git.commits("--no-walk=unsorted", b)
    sha = {"file": git.tree(b)["docs/n.md"][1], "tree": commit.tree, "commit": b}[what]
    damage(git, sha)
    git.close()
    with pytest.raises(Refused, match=f"the history is damaged or missing .({sha}|{b})"):
        GitMerge(git, (), ("T", "t@x")).plan(a, b)
    # and what is not damaged can still be read
    assert git.blob(git.tree(a)["docs/n.md"][1]) == NOTES + b"a\n"


def _remove(path):
    os.chmod(path, 0o600)
    path.unlink()


def test_a_reader_that_somebody_has_ended(git):
    ids = git.store([b"one", b"two", b"three"])
    assert git.blob(ids[0]) == b"one"
    git._readers["--batch"].p.kill()
    git._readers["--batch"].p.wait(10)
    assert git.blob(ids[1]) == b"two"
    git.close()
    assert git.blob(ids[2]) == b"three"         # (and after its end a new one)


def _readers():
    return [t for t in threading.enumerate() if t.name == "git cat-file"]


@pytest.mark.parametrize("say, raises", [
    ("import sys; sys.stdin.readline()", EOFError),                     # dies of a question
    ("import sys; sys.stdin.readline(); print('00 blob 99'); print('short')", EOFError),
    ("import sys; sys.stdin.readline(); print('00 missing', flush=True); input()", Refused),
    ("import time; time.sleep(60)", subprocess.TimeoutExpired),         # says nothing
    ("import sys, time; print('00 blob 99', flush=True); time.sleep(60)",
     subprocess.TimeoutExpired),
])
def test_a_reader_that_does_not_answer(monkeypatch, say, raises):
    monkeypatch.setattr(O, "PATIENCE", 1.0)
    began = time.monotonic()
    reader = O._Reader([sys.executable, "-c", say, "--batch"], dict(os.environ))
    monkeypatch.setattr(O, "PATIENCE", 1.0 if raises is subprocess.TimeoutExpired else 30.0)
    with pytest.raises(raises):
        reader.ask("00")
    reader.close()
    assert reader.p.returncode is not None and not reader.thread.is_alive()
    assert reader.p.stdout.closed and time.monotonic() - began < 15


def test_no_process_stays(h):
    a, b = _team(h)
    git, before = h.git(), _readers()
    with pytest.raises(RuntimeError), git:
        from ferrodac.core.gitmerge import GitMerge
        GitMerge(git, (), ("T", "t@x")).plan(a, b)
        left = [r.p for r in git._readers.values()]
        assert len(left) == 2 and all(p.poll() is None for p in left)
        raise RuntimeError
    assert all(p.poll() is not None for p in left) and _readers() == before


def test_a_command_that_does_not_end(git, tmp_path):
    """It ends with the helper it has started, which holds its output open."""
    began, where = time.monotonic(), tmp_path / "helper"
    with pytest.raises(subprocess.TimeoutExpired):
        git.cmd("hang", config={
            "alias.hang": f"!echo $$ > '{where.as_posix()}'; sleep 60; true"}, timeout=1.0)
    assert time.monotonic() - began < 15
    if sys.platform != "win32":                 # (there it is a number of the shell's own)
        assert _gone(int(where.read_text()))


def test_an_error_is_said_as_git_says_it(git):
    with pytest.raises(GitFailed, match="^git log: fatal: .*no-such-branch") as failed:
        git.commits("no-such-branch")
    assert failed.value.returncode == 128 and isinstance(failed.value,
                                                         subprocess.CalledProcessError)
    assert git.line("rev-parse", "--verify", "-q", "x", ok=(0, 1)) == ""
    assert git.cmd("nonsense", check=False) == b"" and git.last.returncode == 1
    with pytest.raises(GitFailed, match="^git nonsense: "):
        git.cmd("nonsense")


def test_the_kept_files_have_a_limit(git, monkeypatch):
    monkeypatch.setattr(O, "CACHE", 1600)
    git._room = 1600
    ids = git.store([b"%d" % i * 40 for i in range(100)] + [b"x" * 200])
    for sha in ids:
        git.blob(sha)
        assert sum(map(len, git._kept.values())) <= 1600
    assert ids[-1] not in git._kept and ids[-2] in git._kept


def test_commits_are_plain_data():
    c = Commit("a", (), "t", 1.0, "x", "x", None, None, False)
    assert c == Commit("a", (), "t", 1.0, "x", "x", None, None, False)
