"""Putting a finished merge into the project folder (core/gitput.py, DESIGN §8.2).

The merges here are commits made by hand, so that nothing depends on how a merge is computed.
"The power goes" is a copy of the folder as it is at that moment: what a new start of the app
finds."""

import errno
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from ferrodac.core import gitnotes, gitput
from ferrodac.core.gitmerge import Git, Plan
from ferrodac.core.gitput import Busy, Changed, GitPut
from ferrodac.core.projectlock import project_lock

LAYOUT, DOC = "layouts/Main.json", "docs/log.md"
TEXT = b"".join(b"line %d\n" % i for i in range(12))


@pytest.fixture(autouse=True)
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = t\n\temail = t@example.com\n[core]\n\tautocrlf = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(gitput, "HELD", (0.01, 0.01))


def _layout(*titles, **more):
    return json.dumps({"format": 1, "layout": {"panels": [
        {"id": f"chart-{i}", "title": t} for i, t in enumerate(titles, 1)]}, **more},
        indent=2).encode()


def _titles(raw):
    return [p["title"] for p in json.loads(raw)["layout"]["panels"]]


class Bench:
    """A project folder and its git."""

    def __init__(self, path, files=None):
        self.path, self.git = Path(path), Git(str(path))
        if files is not None:
            self.path.mkdir()
            self.write(files)
            self.git.cmd("init", "-q")
            self.git.cmd("symbolic-ref", "HEAD", "refs/heads/main")
            self.commit()

    def write(self, files):
        for rel, raw in files.items():
            path = self.path.joinpath(*rel.split("/"))
            if raw is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)

    def read(self, rel):
        path = self.path.joinpath(*rel.split("/"))
        return path.read_bytes() if os.path.exists(path) else None

    def files(self):
        return {p.relative_to(self.path).as_posix(): p.read_bytes()
                for p in self.path.rglob("*") if p.is_file()
                and p.relative_to(self.path).parts[0] != ".git"}

    def commit(self):
        self.git.cmd("add", "-A")
        self.git.cmd("commit", "-q", "-m", "by hand")
        return self.head()

    def head(self):
        return self.git.line("rev-parse", "HEAD")

    def status(self):
        return self.git.text("status", "--porcelain", "-z")

    def plan(self, files, modes=None):
        """A merge that brings ``files`` ({file: bytes, None: deleted, or (mode, id)})."""
        head, env = self.head(), {"GIT_INDEX_FILE": str(self.path / ".git" / "other-index")}
        rows = []
        for rel, raw in files.items():
            mode, sha = raw if isinstance(raw, tuple) else ("0", "0" * 40) if raw is None \
                else ((modes or {}).get(rel, "100644"),
                      self.git.line("hash-object", "-w", "--stdin", data=raw))
            rows.append(f"{mode} {sha}\t{rel}\0")
        self.git.cmd("read-tree", head, env=env, config=gitput.ANY_NAME)
        self.git.cmd("update-index", "-z", "--index-info", env=env, config=gitput.ANY_NAME,
                     data="".join(sorted(rows, key=lambda r: r[0] != "0")).encode())
        commit = self.git.line("commit-tree", "-p", head, "-m", "merge", self.git.line(
            "write-tree", env=env, config=gitput.ANY_NAME))
        was, now = self.git.tree(head), self.git.tree(commit)
        return Plan(head, commit, commit, {r: (was.get(r), now.get(r)) for r in was.keys() | now
                                           if was.get(r) != now.get(r)})

    def put(self, plan, **kw):
        return GitPut(self.git, str(self.path)).put(plan, **kw)

    def left(self):
        """What is in .git/ferrodac."""
        try:
            return sorted(p.name for p in (self.path / ".git" / "ferrodac").iterdir())
        except FileNotFoundError:
            return []


BEFORE = {"project.json": b'{"v": 1}\n', "sources.json": b'{"sources": []}\n', LAYOUT: _layout("One"), "layouts/Old.json": _layout("Old"),
          DOC: TEXT, "docs/old/gone.md": b"gone\n", "data/a.csv": b"1;2\n",
          "tools/run.sh": b"echo\n"}
MERGE = {"project.json": b'{"v": 2}\n', "sources.json": b'{"sources": ["a"]}\n', LAYOUT: _layout("Two"), "layouts/Old.json": None,
         DOC: TEXT + b"theirs\n", "docs/old/gone.md": None, "data/a.csv": b"1;3\n",
         "docs/new/Prüfung 'x'.md": b"new\n"}
AFTER = {rel: raw for rel, raw in {**BEFORE, **MERGE}.items() if raw is not None}


@pytest.fixture
def bench(tmp_path):
    out = Bench(tmp_path / "a", BEFORE)
    yield out
    out.git.close()


def test_a_merge_goes_in(bench):
    """New, changed and deleted files, an emptied folder, and nothing left behind. The deleted
    files first and project.json last of the project's own: 1.4.x goes by the version in it."""
    plan, steps = bench.plan(MERGE), []
    put = GitPut(bench.git, str(bench.path))
    put.probe = steps.append
    calls, t = bench.git.calls, time.monotonic()
    out = put.put(plan)
    print(f"{bench.git.calls - calls} git processes, {time.monotonic() - t:.2f} s")
    assert bench.files() == AFTER and not (bench.path / "docs" / "old").exists()
    assert bench.head() == plan.commit == out.commit and not bench.status()
    assert out.pulled == sorted(MERGE) and not (out.behind or out.merged_again or out.copies)
    assert bench.left() == ["deleted"] and gitnotes.marks(str(bench.path)) == {"layouts/Old.json"}
    order = [s[5:] for s in steps if s.startswith("file ")]
    assert order[:5] == ["layouts/Old.json", LAYOUT, "sources.json", "project.json",
                         "docs/old/gone.md"]
    assert put.finish() is None and put.late() is None


def test_what_a_file_may_be_used_for(bench):
    plan = bench.plan({"tools/run.sh": b"echo\n", "tools/new.sh": b"new\n"},
                      dict.fromkeys(["tools/run.sh", "tools/new.sh"], "100755"))
    assert not bench.put(plan).behind and not bench.status()
    if os.name == "posix":
        mode = os.stat(bench.path / "tools" / "new.sh").st_mode
        assert mode & 0o100 and mode & 0o777 == os.stat(bench.path / "tools" / "run.sh").st_mode & 0o777


def test_a_file_comes_with_its_attributes(bench):
    """git's attributes are those of the merge, not those that the folder has before it."""
    assert not bench.put(bench.plan({".gitattributes": b"*.txt text eol=crlf\n",
                                     "data/n.txt": b"a\nb\n"})).behind
    assert bench.read("data/n.txt") == b"a\r\nb\r\n" and not bench.status()


def test_a_submodule_is_an_empty_folder(bench):
    sub = {"extern/lib": ("160000", "1" * 40)}
    assert not bench.put(bench.plan(sub)).behind
    assert (bench.path / "extern" / "lib").is_dir() and not bench.status()
    bench.put(bench.plan({"extern/lib": None}))
    assert not (bench.path / "extern" / "lib").exists() and not bench.status()


# -- the power goes ---------------------------------------------------------------------------

def _steps(bench, do, where):
    """What the folder is at each step of ``do(put)``: [(step, a copy of it)]"""
    out: list = []
    where.mkdir()

    def probe(step):
        copy = where / str(len(out))
        shutil.copytree(bench.path, copy, symlinks=True)
        out.append((step, Bench(copy)))
    put = GitPut(bench.git, str(bench.path))
    put.probe = probe
    do(put)
    return out


def _start_again(put, plan):
    """The next start of the app: it finishes the merge, and if there was none in the folder
    yet, the sync computes it anew."""
    put.finish()
    if put.git.line("rev-parse", "HEAD") != plan.commit:
        put.put(plan)


ODD = {**MERGE, "docs/git~1/config": b"no\n", LAYOUT: _layout("Two")}


def _is_in(bench, plan, step, held=()):
    want = {**AFTER, **{r: BEFORE[r] for r in held}}
    assert bench.files() == want, step
    assert bench.head() == plan.commit, step
    assert bench.left() == ["behind.json", "deleted"], step
    notes = gitnotes.behind(str(bench.path))
    assert {r: n["kind"] for r, n in notes.items()} == {
        "docs/git~1/config": "name", **dict.fromkeys(held, "held")}, step


@pytest.fixture
def held(monkeypatch):
    """Files that another program has open, as Windows says it: {file: ...}"""
    names, real = set(), os.replace

    def replace(src, dst):
        if any(os.path.normpath(str(dst)).endswith(os.path.normpath(n)) for n in names):
            raise PermissionError(errno.EACCES, "held", str(dst))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    return names


def test_the_power_goes_at_any_step(bench, tmp_path, held):
    """Each file is the old or the new one, and the next start brings the merge to its end:
    also with a file that is held then, and one whose name no PC can have."""
    plan = bench.plan(ODD)
    held.add("data/a.csv")
    steps = _steps(bench, lambda put: put.put(plan), tmp_path / "1")
    assert len(steps) > 15, [s for s, _b in steps]
    _is_in(bench, plan, "no death", {"data/a.csv"})
    for step, copy in steps:
        for rel, raw in copy.files().items():
            assert raw in (BEFORE.get(rel), AFTER.get(rel)), (step, rel)
        _start_again(GitPut(copy.git, str(copy.path)), plan)
        _is_in(copy, plan, step, {"data/a.csv"})
        copy.git.close()


@pytest.mark.parametrize("first", [
    2, *(pytest.param(i, marks=pytest.mark.fleet) for i in range(18) if i != 2)])
def test_the_power_goes_twice(bench, tmp_path, first):
    """… and again at any step of the next start."""
    plan = bench.plan(ODD)
    steps = _steps(bench, lambda put: put.put(plan), tmp_path / "1")
    if first >= len(steps):
        pytest.skip("not so many steps")
    step, copy = steps[first]
    for then, copy2 in _steps(copy, lambda put: _start_again(put, plan), tmp_path / "2"):
        _start_again(GitPut(copy2.git, str(copy2.path)), plan)
        _is_in(copy2, plan, (step, then))
        copy2.git.close()


def test_an_edit_after_the_power_came_back_is_not_lost(bench, tmp_path):
    """The user starts the app and writes, before the rest of the merge goes in: into a file
    that has the merge already, and into one that has not."""
    plan = bench.plan(MERGE)
    at = dict(_steps(bench, lambda put: put.put(plan), tmp_path / "1"))["file data/a.csv"]
    assert at.read("project.json") == AFTER["project.json"]             # in
    assert at.read("data/a.csv") == BEFORE["data/a.csv"] and at.read(DOC) == TEXT     # not yet
    at.write({"project.json": b'{"v": 3}\n', DOC: b"first\n" + TEXT})
    with at.git:
        GitPut(at.git, str(at.path)).finish()
        assert at.head() == plan.commit and at.read("data/a.csv") == AFTER["data/a.csv"]
    assert at.read("project.json") == b'{"v": 3}\n'                     # the next commit has it
    assert at.read(DOC) == b"first\n" + TEXT + b"theirs\n"


# -- written while it goes in -------------------------------------------------------------------

def _when(bench, step, do):
    put = GitPut(bench.git, str(bench.path))
    left = [do]
    put.probe = lambda s: left.pop()() if s == step and left else None
    return put


def test_an_edit_of_a_layout_makes_the_merge_anew(bench):
    """Nothing at all has gone in then: not another layout either, and no journal."""
    plan, edit = bench.plan(MERGE), _layout("Mine")
    with pytest.raises(Changed):
        _when(bench, "journal written", lambda: bench.write({LAYOUT: edit})).put(plan)
    assert bench.files() == {**BEFORE, LAYOUT: edit} and bench.head() == plan.head
    assert bench.left() == []
    with pytest.raises(Changed):                        # (it is seen before the journal, too)
        bench.put(plan)
    assert bench.left() == []


def test_somebody_who_edits_a_layout_without_a_pause(bench):
    """In the end the edit is merged with the result, beside what the merge brought."""
    plan = bench.plan({LAYOUT: _layout("One", "Theirs")})
    out = _when(bench, "journal written", lambda: bench.write(
        {LAYOUT: _layout("Mine")})).put(plan, insist=True)
    assert _titles(bench.read(LAYOUT)) == ["Mine", "Theirs"]
    assert out.merged_again == [LAYOUT] and bench.head() == plan.commit
    assert _titles(bench.git.cmd("show", f"HEAD:{LAYOUT}")) == ["One", "Theirs"]


def test_a_document_that_is_written_meanwhile(bench):
    """By lines with what the merge brought; at the same place both stay, one as a copy."""
    plan = bench.plan(MERGE)
    out = _when(bench, "journal written", lambda: bench.write({DOC: b"mine\n" + TEXT})).put(plan)
    assert bench.read(DOC) == b"mine\n" + TEXT + b"theirs\n"
    assert out.merged_again == [DOC] and not out.copies and bench.head() == plan.commit
    assert bench.status().split("\0")[0] == f" M {DOC}"             # for the next commit
    plan = bench.plan({"data/a.csv": b"theirs\n"})
    out = _when(bench, "journal written", lambda: bench.write({"data/a.csv": b"mine\n"})).put(plan)
    [[rel, copy]] = out.copies
    assert rel == "data/a.csv" and copy.startswith("conflicts/data/a (merged ")
    assert bench.read(rel) == b"mine\n" and bench.read(copy) == b"theirs\n"


@pytest.mark.parametrize("then", [TEXT, b"second\n" + TEXT])
@pytest.mark.parametrize("dead", [False, True])
def test_a_document_that_is_written_twice_meanwhile(bench, tmp_path, dead, then):
    """The second time in the moment when the first edit was merged: of that nothing stays which
    the user has taken back. The same after the power went in between."""
    plan, at, put = bench.plan(MERGE), iter(range(9)), GitPut(bench.git, str(bench.path))

    def probe(step):
        if step == f"file {DOC}":
            if (n := next(at)) == 0:
                bench.write({DOC: b"first\n" + TEXT})
            elif n == 1 and dead:
                shutil.copytree(bench.path, tmp_path / "copy", symlinks=True)
            elif n == 1:
                bench.write({DOC: then})
    put.probe = probe
    put.put(plan)
    if dead:
        bench = Bench(tmp_path / "copy")
        bench.write({DOC: then})
        GitPut(bench.git, str(bench.path)).finish()
        bench.git.close()
    assert bench.read(DOC) == then + b"theirs\n" and "conflicts" not in os.listdir(bench.path)


def test_a_file_that_is_deleted_meanwhile(bench):
    """It is needed again if the merge has changed it."""
    plan = bench.plan({DOC: TEXT + b"theirs\n", "docs/old/gone.md": None})
    _when(bench, "journal written", lambda: bench.write(
        {DOC: None, "docs/old/gone.md": None})).put(plan)
    assert bench.read(DOC) == TEXT + b"theirs\n" and bench.read("docs/old/gone.md") is None
    assert not bench.status()


def test_a_large_file_is_never_read_with_the_lock_held(bench, monkeypatch):
    """300 MB of camera images take a second and more, and the user interface would wait. Not
    even if it is written in the last moment, after it was looked at."""
    monkeypatch.setattr(gitput, "LARGE", 1000)
    big, lock = b"x" * 5000, project_lock(str(bench.path))
    bench.write({"data/a.csv": big, "data/b.bin": big})
    bench.commit()
    plan, real = bench.plan({"data/a.csv": big + b"theirs", "data/b.bin": big + b"theirs"}), GitPut._digest

    def digest(path):
        assert not lock._lock._is_owned() or os.path.getsize(path) <= 1000, path
        return real(path)
    monkeypatch.setattr(GitPut, "_digest", staticmethod(digest))
    out = _when(bench, "file data/a.csv", lambda: bench.write({"data/a.csv": big + b"mine"})).put(plan)
    assert bench.read("data/a.csv") == big + b"mine"
    assert bench.read("data/b.bin") == big + b"theirs"
    assert [rel for rel, _c in out.copies] == ["data/a.csv"]
    assert bench.read(out.copies[0][1]) == big + b"theirs"


# -- a file that cannot go in ---------------------------------------------------------------------

def test_a_file_that_is_open_elsewhere_comes_later(bench):
    """On Windows really open. The rest of the merge does not wait for it."""
    plan, path = bench.plan(MERGE), bench.path / "data" / "a.csv"
    names, real = [str(path)], os.replace

    def replace(src, dst):
        if str(dst) in names:
            raise PermissionError(errno.EACCES, "held", str(dst))
        return real(src, dst)
    with pytest.MonkeyPatch.context() as mp, open(path, "rb"):
        if os.name != "nt":
            mp.setattr(os, "replace", replace)
        out = bench.put(plan)
        assert out.behind == {"data/a.csv": "data/a.csv is open in another program"}
        assert "data/a.csv" not in out.pulled and bench.head() == plan.commit
        assert bench.files() == {**AFTER, "data/a.csv": BEFORE["data/a.csv"]}
        note = gitnotes.behind(str(bench.path))["data/a.csv"]
        assert tuple(note["has"]) == plan.changed["data/a.csv"][0] and note["kind"] == "held"
        assert GitPut(bench.git, str(bench.path)).late() is None        # still open
    out = GitPut(bench.git, str(bench.path)).late()
    assert out.pulled == ["data/a.csv"] and not out.behind and bench.left() == ["deleted"]
    assert bench.files() == AFTER and not bench.status() and bench.head() == plan.commit


def test_a_virus_scanner_has_it_for_a_moment(bench, monkeypatch):
    real, left = os.replace, [2]

    def replace(src, dst):
        if str(dst).endswith("a.csv") and left[0]:
            left[0] -= 1
            raise PermissionError(errno.EACCES, "held", str(dst))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    assert not bench.put(bench.plan(MERGE)).behind and bench.files() == AFTER


def test_a_held_file_that_is_edited_and_changed_again(bench, held):
    """What comes later is merged with what the folder has by then, from what that was made of."""
    held.add(DOC)
    assert list(bench.put(bench.plan({DOC: TEXT + b"theirs\n"})).behind) == [DOC]
    bench.write({DOC: b"mine\n" + TEXT})
    plan = bench.plan({DOC: TEXT + b"theirs\nagain\n", "data/a.csv": b"new\n"})
    assert list(bench.put(plan).behind) == [DOC] and bench.read("data/a.csv") == b"new\n"
    held.clear()
    assert GitPut(bench.git, str(bench.path)).late().merged_again == [DOC]
    assert bench.read(DOC) == b"mine\n" + TEXT + b"theirs\nagain\n"
    assert bench.head() == plan.commit and bench.left() == []


def test_a_held_file_that_is_deleted_by_the_next_merge(bench, held):
    held.add("data/a.csv")
    bench.put(bench.plan({"data/a.csv": b"1;3\n"}))
    held.clear()
    assert not bench.put(bench.plan({"data/a.csv": None})).behind
    assert bench.read("data/a.csv") is None and bench.left() == [] and not bench.status()


def test_a_write_protected_file(bench):
    """Windows neither replaces nor deletes it; git does, and so does this."""
    for rel in ("data/a.csv", "docs/old/gone.md"):
        os.chmod(bench.path / rel, 0o444)
    assert not bench.put(bench.plan(MERGE)).behind
    assert bench.files() == AFTER and not bench.status()


def test_write_protection_as_windows_says_it(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"")
    path.chmod(0o444)

    def do():
        if not os.stat(path).st_mode & 0o200:
            raise PermissionError
        done.append(1)
    done: list = []
    gitput._although_read_only(str(path), do)
    assert done

    def held():
        raise PermissionError
    path.chmod(0o444)
    with pytest.raises(PermissionError):
        gitput._although_read_only(str(path), held)
    assert not os.stat(path).st_mode & 0o200            # as it was


def test_a_file_that_nobody_may_read(bench, monkeypatch):
    """Windows lets a program shut everybody else out of a file. The merge goes on without it."""
    plan, real = bench.plan(MERGE), GitPut._digest

    def digest(path):
        if path.endswith("a.csv"):
            raise PermissionError(errno.EACCES, "held", path)
        return real(path)
    monkeypatch.setattr(GitPut, "_digest", staticmethod(digest))
    out = bench.put(plan)
    assert list(out.behind) == ["data/a.csv"] and bench.head() == plan.commit
    assert bench.read(DOC) == AFTER[DOC]


def test_a_folder_on_another_disk(bench, monkeypatch):
    """A file cannot be renamed from one disk to another."""
    real = os.replace

    def replace(src, dst):
        far = [os.sep + "data" + os.sep in str(p) for p in (src, dst)]
        if far[0] != far[1]:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    assert not bench.put(bench.plan({**MERGE, "data/b.csv": b"new\n"})).behind
    assert bench.files() == {**AFTER, "data/b.csv": b"new\n"} and not bench.status()


def test_something_else_is_where_a_file_belongs(bench):
    """A file where its folder is to be, and a folder where the file is to be. When that is
    gone, it comes."""
    bench.write({"new": b"a file\n", "plan.md/x.txt": b"in a folder\n"})
    out = bench.put(bench.plan({"new/a.md": b"a\n", "plan.md": b"plan\n"}))
    assert sorted(out.behind) == ["new/a.md", "plan.md"], out
    assert {n["kind"] for n in gitnotes.behind(str(bench.path)).values()} == {"folder"}
    assert bench.read("new") == b"a file\n" and bench.read("plan.md/x.txt")
    assert GitPut(bench.git, str(bench.path)).late() is None
    (bench.path / "new").unlink()
    shutil.rmtree(bench.path / "plan.md")
    out = GitPut(bench.git, str(bench.path)).late()
    assert out.pulled == ["new/a.md", "plan.md"] and not bench.status() and bench.left() == []


def test_nothing_goes_through_a_link(bench, tmp_path):
    """A folder of the project that is a link: git does not follow it, and who writes there
    writes into somebody else's folder."""
    away = tmp_path / "away"
    away.mkdir()
    try:
        os.symlink(away, bench.path / "shared", target_is_directory=True)
    except OSError:
        pytest.skip("this user cannot make links")
    out = bench.put(bench.plan({"shared/a.md": b"a\n"}))
    assert list(out.behind) == ["shared/a.md"] and not list(away.iterdir())
    assert GitPut(bench.git, str(bench.path)).late() is None


def test_a_link_comes(bench, tmp_path):
    """As a link, or as a file with its text where git is told so (Windows)."""
    try:
        os.symlink("x", tmp_path / "try")
    except OSError:
        bench.git.cmd("config", "core.symlinks", "false")
    link = {"docs/link.md": "120000"}
    assert not bench.put(bench.plan({"docs/link.md": b"log.md"}, link)).behind
    assert not bench.status()
    bench.git.cmd("config", "core.symlinks", "false")
    assert not bench.put(bench.plan({"docs/second.md": b"log.md"}, {"docs/second.md": "120000"})).behind
    assert not (bench.path / "docs" / "second.md").is_symlink()
    assert bench.read("docs/second.md") == b"log.md" and "second" not in bench.status()


# -- names ------------------------------------------------------------------------------------------

def test_the_names_that_a_pc_can_have():
    never = [".git/config", ".GIT/hooks/x", "a/.git", "git~1/config", "GIT~2", ".git ./x", ".git::$DATA",
             ".git::$INDEX_ALLOCATION/config", ".g\u200cit/config", "a\\.git\\config", ".git\\hooks\\x"]
    windows = ["docs/a:b.md", "CON", "aux.txt", "docs/com1.log", "docs/end.", "docs/end ", "a\\b",
               "what?.md", "a\x1fb", "x/LPT9 .md", "NUL.tar.gz"]
    good = ["docs/Prüfung 'x'.md", ".gitignore", ".gitattributes", "git/x", "digit~1", "console.md",
            "com10.txt", "a.b.c", ".github/x", "docs/.hidden"]
    for rel in never:
        assert not gitput.can_have(rel, False) and not gitput.can_have(rel, True), rel
    for rel in windows:
        assert gitput.can_have(rel, False) and not gitput.can_have(rel, True), rel
    for rel in good:
        assert gitput.can_have(rel, False) and gitput.can_have(rel, True), rel


def test_no_file_gets_into_git(bench):
    """Neither written nor deleted there: a hook would be a program that git starts. And the
    names that this PC cannot have do not stop the others."""
    odd = [".git /config", "docs/git~1/hooks/post-commit", "a\\.git\\config"]
    config = bench.read(".git/config")
    long = "docs/" + "ü" * 200 + ".md"                  # 200 letters, 400 bytes
    plan = bench.plan({**dict.fromkeys(odd, b"no\n"), long: b"long\n", DOC: b"new\n"})
    names = plan.changed.keys() & set(odd)              # (git on Windows does not take each)
    out = bench.put(plan)
    assert bench.read(".git/config") == config and bench.read(DOC) == b"new\n"
    assert odd[1] in names <= out.behind.keys() and not (bench.path / "docs" / "git~1").exists()
    assert (long in out.behind) == (bench.read(long) is None)
    assert GitPut(bench.git, str(bench.path)).late() is None
    assert not bench.put(bench.plan(dict.fromkeys([*names, long]))).behind
    assert bench.read(".git/config") == config and bench.left() == []


def test_no_file_is_deleted_in_git(bench):
    """Where "git~1" is another name of .git, the file is there and nobody has noted anything."""
    rel = "docs/git~1/config"
    bench.put(bench.plan({rel: b"same\n"}))
    os.remove(bench.path / ".git" / "ferrodac" / "behind.json")
    bench.write({rel: b"same\n"})
    out = bench.put(bench.plan({rel: None}))
    assert not out.behind and not out.merged_again and bench.read(rel) == b"same\n"


def test_two_names_that_are_one_file_here(bench, tmp_path):
    """The other one waits until this one is gone."""
    if not (bench.path / "PROJECT.json").exists():
        pytest.skip("this disk tells them apart")
    out = bench.put(bench.plan({"docs/LOG.md": b"other\n"}))
    assert list(out.behind) == ["docs/LOG.md"] and bench.read(DOC) == TEXT
    assert gitnotes.behind(str(bench.path))["docs/LOG.md"]["kind"] == "twin"
    bench.put(bench.plan({DOC: None}))
    assert os.listdir(bench.path / "docs").count("LOG.md") == 1 and bench.left() == []
    bench.put(bench.plan({"docs/LOG.md": None, "docs/Log.md": b"other\n"}))      # another spelling
    assert "Log.md" in os.listdir(bench.path / "docs") and bench.left() == []


# -- somebody else is at work --------------------------------------------------------------------------

def test_a_commit_by_hand_just_before_the_branch_moves(bench):
    """It stays. The merge is not ours to finish then, and what is in already is no difference
    for the next one."""
    plan = bench.plan(MERGE)

    def by_hand():
        bench.git.cmd("commit", "-q", "--allow-empty", "-m", "by hand")
        bench.mine = bench.head()
    put = _when(bench, "branch", by_hand)
    with pytest.raises(Busy):
        put.put(plan)
    assert bench.head() == bench.mine
    assert put.finish() is None and bench.head() == bench.mine and "merge.json" not in bench.left()
    assert bench.files() == AFTER
    with pytest.raises(Busy):                           # nor does one that is computed for the old one
        put.put(plan)


def test_the_branch_is_changed_or_the_merge_gone_from_git(bench, tmp_path):
    plan = bench.plan(MERGE)
    steps = dict(_steps(bench, lambda put: put.put(plan), tmp_path / "1"))
    other, gone = steps["file data/a.csv"], steps["index"]
    other.git.cmd("checkout", "-q", "-f", "-b", "mine/main")
    head, files = other.head(), other.files()
    assert GitPut(other.git, str(other.path)).finish() is None
    assert other.head() == head and other.files() == files and "merge.json" not in other.left()
    path = gone.path / ".git" / "objects" / plan.commit[:2] / plan.commit[2:]
    path.chmod(0o644)
    path.unlink()
    assert GitPut(gone.git, str(gone.path)).finish() is None and "merge.json" not in gone.left()
    assert gone.head() == plan.head
    gone.git.close(), other.git.close()


def test_a_hub_record_that_is_going_in(bench):
    """Who began first goes on; the other waits, but not for one that cannot go on."""
    plan, taking = bench.plan(MERGE), Path(f"{bench.path}.taking")
    taking.write_text("{}")
    with pytest.raises(Busy, match="hub"):
        bench.put(plan)
    assert bench.files() == BEFORE and bench.left() == []
    os.utime(taking, (time.time() - 100,) * 2)
    assert bench.put(plan).commit == bench.head() == plan.commit


def test_the_look_for_the_record_and_the_journal_are_one_step(bench, monkeypatch):
    """Else both could begin."""
    lock, real, held = project_lock(str(bench.path)), gitnotes.at_work, []
    monkeypatch.setattr(gitnotes, "at_work", lambda j: held.append(lock._lock._is_owned()) or real(j))
    replace = os.replace
    monkeypatch.setattr(os, "replace", lambda s, d: (
        held.append(lock._lock._is_owned()) if str(d).endswith("merge.json") else None) or replace(s, d))
    bench.put(bench.plan(MERGE))
    assert held[:2] == [1, 1]


def test_the_lock_is_free_while_git_works_and_between_the_files(bench, monkeypatch):
    """Thousands of files come with a first sync, and the user interface wants to write."""
    lock, holds, real = project_lock(str(bench.path)), [], project_lock(str(bench.path)).hold
    cmd = Git.cmd

    def run(self, *args, **kw):
        assert not lock._lock._is_owned(), args
        return cmd(self, *args, **kw)
    monkeypatch.setattr(Git, "cmd", run)
    monkeypatch.setattr(lock, "hold", lambda *a, **kw: holds.append(1) or real(*a, **kw))
    monkeypatch.setattr(gitput, "HOLD", 0)
    monkeypatch.setattr(gitput.time, "sleep", lambda s: free.append(_can_write(lock)))
    free: list = []
    bench.put(bench.plan({f"data/{i}.csv": b"%d\n" % i for i in range(20)}))
    assert len(holds) >= 20 and free.count(True) >= 19


def _can_write(lock):
    got = []

    def gui():
        with lock.brief() as mine:
            got.append(mine)
    t = threading.Thread(target=gui)
    t.start(), t.join()
    return got[0]


# -- what goes wrong before anything has happened -------------------------------------------------------

@pytest.mark.parametrize("how", ["no room", "git fails", "the disk is full at the journal"])
def test_an_error_before_the_journal_leaves_nothing(bench, monkeypatch, how):
    """Above all no copies of the files on a full disk."""
    plan = bench.plan(MERGE)
    if how == "no room":
        monkeypatch.setattr(gitput, "KEEP_FREE", 1 << 60)
    elif how == "git fails":
        plan.changed["docs/x.md"] = None, ("100644", plan.changed[DOC][1][1])       # not in it
    else:
        monkeypatch.setattr(gitput, "_on_disk", _raise(OSError(errno.ENOSPC, "no space left")))
    with pytest.raises(Exception, match="room|docs/x.md|space"):
        bench.put(plan)
    assert bench.files() == BEFORE and bench.left() == [] and bench.head() == plan.head
    assert not bench.status()


def _raise(exc):
    def do(*_a):
        raise exc
    return do


@pytest.mark.parametrize("raw", [b"", b"\0" * 50, b"[]", b'{"format": 2}', b'{"head": 1}'])
def test_a_journal_that_nobody_can_read(bench, raw):
    path = Path(gitnotes.path(str(bench.path), "merge.json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    assert GitPut(bench.git, str(bench.path)).finish() is None and bench.left() == []


def test_a_merge_that_can_never_be_finished_is_given_up(bench, tmp_path, monkeypatch):
    """Nothing can be committed while its journal is there. So after an hour the next sync makes
    it anew."""
    plan = bench.plan(MERGE)
    copy = dict(_steps(bench, lambda put: put.put(plan), tmp_path / "1"))["index"]
    monkeypatch.setattr(gitput, "write_behind", _raise(ValueError("never")))
    put = GitPut(copy.git, str(copy.path))
    with pytest.raises(ValueError):
        put.finish()
    assert "merge.json" in copy.left()
    monkeypatch.setattr(gitput, "GIVE_UP", -1)
    with pytest.raises(ValueError):
        put.finish()
    assert "merge.json" not in copy.left() and put.finish() is None
    copy.git.close()


def test_a_branch_that_the_power_cut_left_empty(bench, tmp_path):
    """git before 2.36 does not flush it. The journal knows where it was."""
    plan = bench.plan(MERGE)
    copy = dict(_steps(bench, lambda put: put.put(plan), tmp_path / "1"))["done"]
    (copy.path / ".git" / "refs" / "heads" / "main").write_bytes(b"\0" * 41)
    assert GitPut(copy.git, str(copy.path)).finish().commit == plan.commit == copy.head()
    assert copy.files() == AFTER and not copy.status()
    copy.git.close()


def test_the_new_files_are_on_the_disk_before_the_journal(bench, monkeypatch):
    """… and that before the first file of the folder, and so on: what a power cut may not turn
    around."""
    seen, folder = [], str(bench.path)
    for name in ("_on_disk", "_names_on_disk"):
        real = getattr(gitput, name)
        monkeypatch.setattr(gitput, name, lambda p, real=real: (
            seen.append(os.path.relpath(p, folder).replace(os.sep, "/")), real(p))[1])
    put = GitPut(bench.git, folder)
    put.probe = lambda step: seen.append(f"[{step}]")
    put.put(bench.plan(MERGE))
    new = {".git/ferrodac/merge/" + os.path.basename(put._new(r)) for r, raw in MERGE.items() if raw}
    ready, begun = seen.index("[journal]"), seen.index("[journal written]")
    assert new <= set(seen[:ready]) and seen[ready - 1] == ".git/ferrodac/merge"
    assert seen[ready + 1:begun] == [".git/ferrodac/merge.json.new", ".git/ferrodac"]
    noted = seen.index("[behind]")
    folders = {"", "layouts", "docs", "docs/new", "data"}
    assert folders <= {p.removeprefix(".") for p in seen[:noted]}
    assert ".git/refs/heads/main" in seen[seen.index("[branch]"):seen.index("[done]")]
