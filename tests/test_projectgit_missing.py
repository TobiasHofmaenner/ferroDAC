"""What a commit leaves out and what it says (DESIGN §8.2, "Missing is not deleted" and "The
record in a commit"): files that are gone though nobody has deleted them, files that a merge
could not put into the folder yet, a merge that is only half there, and the hub record that is
in the commit. Real git: a bare "hub" and clones."""

import errno
import json
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from ferrodac.core import gitbase, gitmerge, gitnotes, gitput, projectgit
from ferrodac.core.projectgit import ProjectRepo, SyncResult
from ferrodac.core.recordmerge import record_of
from tests.harness import fleet

PROJECT = json.dumps({"id": "p1", "name": "Bakeout", "version": 7}).encode()
SOURCES = b'{"sources": [{"key": "a/1"}]}'


def _layout(*titles):
    return json.dumps({"format": 1, "layout": {"panels": [
        {"id": f"chart-{i}", "title": t} for i, t in enumerate(titles, 1)]}}).encode()


FILES = {"project.json": PROJECT, "sources.json": SOURCES, "layouts/Main.json": _layout("One"),
         "layouts/Old.json": _layout("Old"), "README.md": b"read me\n",
         **{f"docs/{i}.md": b"doc %d\n" % i for i in range(6)}}


@pytest.fixture(autouse=True)
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[core]\n\tautocrlf = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(ProjectRepo, "record_note", None)
    monkeypatch.setattr(gitbase, "SAY_EXACT", False)
    return cfg


class Bench:
    def __init__(self, path, files=None):
        self.path = path
        if files:
            self.write(files)
        self.repo = ProjectRepo(str(path))

    def write(self, files):
        for rel, raw in files.items():
            path = self.path / rel
            if raw is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)

    def read(self, rel):
        return (self.path / rel).read_bytes() if (self.path / rel).exists() else None

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.path), *args], capture_output=True,
                              check=True).stdout.decode()

    def committed(self):
        return set(self.git("ls-tree", "-r", "--name-only", "HEAD").split("\n")) - {"", ".gitignore"}

    def behind(self):
        return {rel: n["kind"] for rel, n in gitnotes.behind(str(self.path)).items()}

    def line(self):
        """The line of the last commit that names a record."""
        last = self.git("log", "-1", "--format=%B").rstrip().split("\n")[-1]
        return last if last.startswith("ferroDAC-Record") else ""


@pytest.fixture
def pair(tmp_path):
    """Two benches with one project."""
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = Bench(tmp_path / "a", FILES)
    a.repo.set_remote(str(bare))
    assert a.repo.sync().ok
    ProjectRepo.clone(str(bare), str(tmp_path / "b"), allow_local=True)
    b = Bench(tmp_path / "b")
    assert b.repo.sync().ok
    for bench in (a, b):
        gitnotes.begin(str(bench.path))
    return a, b


def _delete(bench, *rels):
    """As the app does it."""
    gitnotes.deleted(str(bench.path), *rels)
    bench.write(dict.fromkeys(rels))


# -- missing ---------------------------------------------------------------------------------------

def test_a_layout_that_nobody_deleted_comes_back(pair):
    """By the file manager, or by a virus scanner: it used to be deleted for everybody."""
    a, b = pair
    a.write({"layouts/Old.json": None, "README.md": b"mine\n"})
    out = a.repo.sync()
    assert out.ok and out.missing == ["layouts/Old.json"] and out.pulled == ["layouts/Old.json"]
    assert not out.behind and a.behind() == {} and not a.repo.is_dirty()
    assert a.read("layouts/Old.json") == FILES["layouts/Old.json"]
    assert b.repo.sync().ok and b.read("layouts/Old.json") and b.read("README.md") == b"mine\n"


def test_a_layout_that_is_deleted_in_the_app(pair):
    a, b = pair
    _delete(a, "layouts/Old.json")
    a.write({"docs/1.md": None})                    # … and a document anywhere
    out = a.repo.sync()
    assert out.ok and not out.missing and gitnotes.marks(str(a.path)) == set()
    assert b.repo.sync().ok and b.committed() == FILES.keys() - {"layouts/Old.json", "docs/1.md"}
    assert not b.read("layouts/Old.json") and not b.read("docs/1.md")


def test_deleted_for_everybody_after_all(pair):
    """The user says so of files that were missing."""
    a, b = pair
    a.write({"layouts/Old.json": None})
    assert a.repo.commit("one") is None and not a.repo.last_error
    assert a.behind() == {"layouts/Old.json": "missing"} and not a.repo.is_dirty()
    gitnotes.deleted(str(a.path), "layouts/Old.json")
    a.write({"README.md": b"mine\n"})
    assert a.repo.commit("two") and a.behind() == {}
    assert "layouts/Old.json" not in a.committed() and gitnotes.marks(str(a.path)) == set()


@pytest.mark.parametrize("note", ["sent", "taking"])
def test_a_mark_stays_while_nobody_knows_what_the_hub_has(pair, note):
    """A layout was published, and the link was gone before the hub answered; then it was
    deleted. When the hub is back its record has the layout, and only the mark says that it is
    not missing here."""
    a, _b = pair
    a.write({"layouts/New.json": _layout("New"), "layouts/Again.json": _layout("Again")})
    assert a.repo.commit("one")
    waits = a.path.parent / f"a.{note}"
    waits.write_text("{}")
    _delete(a, "layouts/New.json", "layouts/Again.json")
    a.write({"layouts/Again.json": _layout("Again")})
    assert a.repo.commit("two") and "layouts/New.json" not in a.committed()
    assert gitnotes.marks(str(a.path)) == {"layouts/New.json"}      # (the other one is there)
    waits.unlink()
    a.write({"README.md": b"mine\n"})
    assert a.repo.commit("three") and gitnotes.marks(str(a.path)) == set()


def test_a_missing_file_that_the_user_puts_back(pair):
    a, _b = pair
    a.write({"layouts/Old.json": None})
    a.repo.commit("one")
    assert a.behind()
    a.write({"layouts/Old.json": _layout("Mine")})
    assert a.repo.is_dirty() and a.repo.commit("two") and a.behind() == {}
    assert json.loads(a.git("show", "HEAD:layouts/Old.json")) == json.loads(_layout("Mine"))


def test_a_folder_that_was_wiped(pair):
    """Everything but project.json is gone: no person tidies up like that. With project.json
    gone as well the folder is not what it was, and nothing is committed at all."""
    a, b = pair
    for rel in FILES.keys() - {"project.json"}:
        (a.path / rel).unlink()
    out = a.repo.sync()
    assert out.ok and set(out.missing) == set(out.pulled) == FILES.keys() - {"project.json"}
    assert all(a.read(rel) == raw for rel, raw in FILES.items())
    for rel in FILES:
        (a.path / rel).unlink()
    out, head = a.repo.sync(), a.git("rev-parse", "HEAD")
    assert not out.ok and "project.json is missing" in out.message
    assert a.repo.commit("x") is None and "project.json is missing" in a.repo.last_error
    assert a.git("rev-parse", "HEAD") == head
    assert b.repo.sync().ok and b.committed() == FILES.keys()


def test_a_small_project_is_wiped(pair):
    """With the app closed, and .git, which one does not see, stays. At the next start the
    hub's record brings the project's own files back, and nothing else is known of it."""
    a, b = pair
    files = {f"docs/{i}.md" for i in (0, 1)} | {"README.md"}
    _delete(b, *(f"docs/{i}.md" for i in range(2, 6)))
    assert b.repo.sync().ok and a.repo.sync().ok and a.committed() == {*files, *(
        rel for rel in FILES if rel.endswith(".json"))}
    for rel in files:
        (a.path / rel).unlink()
    out = a.repo.sync()
    assert out.ok and set(out.missing) == files and all(a.read(rel) == FILES[rel] for rel in files)


def test_the_files_of_a_folder_are_replaced(pair):
    """By as many others: it is no folder that somebody has lost."""
    a, b = pair
    b.write({f"media/{i}.jpg": b"%d" % i for i in range(9)})
    assert b.repo.sync().ok and a.repo.sync().ok
    a.write({**{f"docs/{i}.md": None for i in range(6)},
             **{f"docs/new-{i}.md": b"new %d\n" % i for i in range(6)}})
    out = a.repo.sync()
    assert out.ok and not out.missing and b.repo.sync().ok
    assert {r for r in b.committed() if r.startswith("docs/")} == {
        f"docs/new-{i}.md" for i in range(6)}


@pytest.mark.parametrize("rel", ["docs", "layouts/Main.json"])
def test_something_else_is_where_the_files_were(pair, rel):
    """A file instead of a folder, a folder instead of a file: the others keep what they have,
    the rest is synced, and when it is gone the files are there again."""
    a, b = pair
    if rel == "docs":
        shutil.rmtree(a.path / rel)
        a.write({rel: b"a file\n"})
    else:
        a.write({rel: None})
        a.write({f"{rel}/x.txt": b"in a folder\n"})
    a.write({"README.md": b"mine\n"})
    lost = {r for r in FILES if r.startswith(rel)}
    for _ in range(2):
        out = a.repo.sync()
        assert out.ok and out.behind.keys() == lost and set(a.behind().values()) == {"folder"}
    assert b.repo.sync().ok and b.committed() == FILES.keys() and b.read("README.md") == b"mine\n"
    (os.remove if rel == "docs" else shutil.rmtree)(a.path / rel)
    out = a.repo.sync()
    assert out.ok and not out.behind and set(out.pulled) == lost and not a.repo.is_dirty()


def test_a_folder_that_a_person_renames(pair):
    """Six documents of one folder are gone at once, and all of them are in another."""
    a, b = pair
    os.rename(a.path / "docs", a.path / "reports")
    out = a.repo.sync()
    assert out.ok and not out.missing and a.behind() == {} and b.repo.sync().ok
    assert {r for r in b.committed() if "/" in r and "layouts" not in r} == {
        f"reports/{i}.md" for i in range(6)}
    assert not (b.path / "docs").exists()


@pytest.mark.parametrize("unsent", [False, True])
def test_the_first_commit_after_the_update(pair, monkeypatch, unsent):
    """1.4.6 made no marks. A layout that the hub has is missing then, unless an edit of this
    bench is not at the hub yet: it may be the deletion."""
    a, _b = pair
    shutil.rmtree(gitnotes.path(str(a.path), "deleted"))
    has = {rel: raw for rel, raw in FILES.items() if rel.endswith("json")}
    monkeypatch.setattr(ProjectRepo, "record_note", staticmethod(
        lambda folder: {"version": 7, "record": record_of(has, {}, 7)}))
    a.write({"layouts/New.json": _layout("New")})
    a.repo.commit("New")                            # (a layout of ours that the hub has not)
    shutil.rmtree(gitnotes.path(str(a.path), "deleted"))
    if unsent:
        (a.path.parent / "a.offline").write_text("{}")
    a.write({"layouts/Old.json": None, "layouts/New.json": None, "docs/1.md": None})
    assert a.repo.commit("one")
    kept = set() if unsent else {"layouts/Old.json"}
    assert a.behind().keys() == kept
    assert a.committed() == FILES.keys() - {"layouts/Old.json", "docs/1.md"} | kept
    assert gitnotes.marks(str(a.path)) == set()     # from now on a mark is what counts


def test_a_project_of_one_person(tmp_path):
    """Without a hub nobody loses anything, and there is no sync that would put it back: as
    in 1.4.6, whoever deletes a file has deleted it."""
    a = Bench(tmp_path / "a", FILES)
    assert a.repo.commit("one")
    gitnotes.begin(str(a.path))
    for rel in FILES:
        (a.path / rel).unlink()
    assert a.repo.commit("two") and a.committed() == set() and a.behind() == {}


# -- files that a merge could not put into the folder yet -----------------------------------------------

def _bring(bench, files):
    """A merge that brings ``files``, by hand; the files that could not go in."""
    git, env = bench.repo.plumbing(), {"GIT_INDEX_FILE": str(bench.path / ".git" / "other-index")}
    try:
        head = git.line("rev-parse", "HEAD")
        git.cmd("read-tree", head, env=env)
        git.cmd("update-index", "-z", "--index-info", env=env, data="".join(
            f"0 {'0' * 40}\t{rel}\0" if raw is None else "100644 {}\t{}\0".format(
                git.line("hash-object", "-w", "--stdin", data=raw), rel)
            for rel, raw in files.items()).encode())
        commit = git.line("commit-tree", "-p", head, "-m", "merge", git.line("write-tree", env=env))
        was, now = git.tree(head), git.tree(commit)
        plan = gitmerge.Plan(head, commit, commit, {
            r: (was.get(r), now.get(r)) for r in files})
        return bench.repo._put(git).put(plan)
    finally:
        git.close()


@pytest.fixture
def held(monkeypatch):
    """Files that another program has open, as Windows says it."""
    names, real = set(), os.replace

    def replace(src, dst):
        if os.path.basename(dst) in names:
            raise PermissionError(errno.EACCES, "held", str(dst))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(gitput, "HELD", (0.01,))
    return names


def test_a_held_file_is_not_taken_back_for_the_others(pair, held):
    """The folder has the old one. A commit would undo what a colleague did."""
    a, b = pair
    held.add("1.md")
    assert list(_bring(a, {"docs/1.md": b"new\n", "docs/2.md": b"new\n"}).behind) == ["docs/1.md"]
    assert not a.repo.is_dirty() and a.repo.commit("nothing") is None and not a.repo.last_error
    a.write({"README.md": b"mine\n"})
    assert a.repo.is_dirty() and a.repo.commit("one")
    assert a.git("show", "--name-only", "--format=").split() == ["README.md"]
    out = a.repo.sync()
    assert out.ok and {rel: (n["kind"], n["why"]) for rel, n in out.behind.items()} == {
        "docs/1.md": ("held", "docs/1.md is open in another program")}
    assert not out.missing
    held.clear()
    assert a.repo.late().pulled == ["docs/1.md"] and a.read("docs/1.md") == b"new\n"
    assert a.behind() == {} and a.repo.late().pulled == [] and not a.repo.is_dirty()
    assert b.repo.sync().ok and b.read("docs/1.md") == b"new\n"


def test_an_edit_of_a_held_file_is_not_lost(pair, held):
    """It waits, and is merged with the new version when that goes in."""
    a, _b = pair
    long = b"".join(b"line %d\n" % i for i in range(9))
    a.write({"docs/1.md": long})
    a.repo.commit("one")
    held.add("1.md")
    _bring(a, {"docs/1.md": long + b"theirs\n"})
    a.write({"docs/1.md": b"mine\n" + long})
    assert a.repo.commit("two") is None
    held.clear()
    assert a.repo.late().pulled == ["docs/1.md"] and a.read("docs/1.md") == b"mine\n" + long + b"theirs\n"
    assert a.repo.is_dirty() and a.repo.commit("three")
    assert a.git("show", "HEAD:docs/1.md").encode() == b"mine\n" + long + b"theirs\n"


def test_a_path_that_is_long_for_windows(pair):
    """Over 260 characters. There it goes in or is noted, as Windows is set up; a commit never
    takes it for deleted."""
    a, b = pair
    rel = "docs/" + "/".join(["a" * 50] * 5) + "/x.md"
    assert _bring(a, {rel: b"long\n", "docs/1.md": b"new\n"}).behind.keys() <= {rel}
    assert not a.repo.is_dirty() and a.repo.commit("nothing") is None and not a.repo.last_error
    a.write({"README.md": b"mine\n"})
    assert a.repo.sync().ok and a.committed() == {*FILES, rel}
    assert b.repo.sync().ok and b.committed() == {*FILES, rel}


def test_an_edit_beside_a_name_that_differs_only_in_case(pair):
    """Where both are one file, git stages the edit under the name of the one that is not here."""
    a, b = pair
    if not (a.path / "DOCS").exists():
        pytest.skip("this disk tells them apart")
    assert list(_bring(a, {"docs/A.MD": b"theirs\n", "docs/a.md": b"mine\n"}).behind)
    [[other, kind]] = a.behind().items()
    here = {"docs/A.MD": "docs/a.md", "docs/a.md": "docs/A.MD"}[other]
    was = a.git("show", f"HEAD:{other}")
    a.write({here: b"edited\n"})
    assert kind == "twin" and a.repo.commit("edit")
    assert a.git("show", f"HEAD:{here}") == "edited\n" and a.git("show", f"HEAD:{other}") == was


def test_a_file_that_is_renamed_only_in_upper_and_lower_case(pair):
    """In the file manager, on a PC where both names are one file: git does not see it there and
    goes on with the old name. It stays one file, for everybody."""
    a, b = pair
    if not (a.path / "DOCS").exists():
        pytest.skip("this disk tells them apart")
    renamed = {"docs/1.md": "docs/1.MD", "docs/2.md": "docs/2.MD",
               "layouts/Main.json": "layouts/main.json"}
    for rel, new in renamed.items():                # (Linux needs the step between)
        os.rename(a.path / rel, a.path / "between")
        os.rename(a.path / "between", a.path / new)
    assert not a.repo.is_dirty()
    a.write({"docs/1.MD": b"mine\n" + FILES["docs/1.md"]})
    out = _bring(a, {"docs/1.md": FILES["docs/1.md"] + b"end\n", "docs/2.md": None,
                     "layouts/Main.json": _layout("Two")})
    assert not (out.behind or out.copies or a.behind()) and a.repo.sync().ok
    assert b.repo.sync().ok
    for bench in (a, b):
        assert bench.committed() == FILES.keys() - {"docs/2.md"} and not bench.repo.is_dirty()
        assert bench.read("docs/1.md").split() == [b"mine", b"doc", b"1", b"end"]
        assert not bench.read("docs/2.md")
        assert json.loads(bench.read("layouts/Main.json")) == json.loads(_layout("Two"))


# -- a merge that is only half in the folder ------------------------------------------------------------

class Dies(BaseException):
    pass


def _dies_at(monkeypatch, step):
    def probe(s):
        if s == step:
            raise Dies
    monkeypatch.setattr(gitput.GitPut, "probe", staticmethod(probe))


def test_half_a_merge_is_never_committed(pair, monkeypatch):
    """The app was closed in the middle of it. The commit finishes the merge first: else the
    half would go to the others as this bench's own work, and undo the rest."""
    a, b = pair
    with pytest.MonkeyPatch.context() as mp:
        _dies_at(mp, "file docs/2.md")
        with pytest.raises(Dies):
            _bring(a, {"docs/1.md": b"new\n", "docs/2.md": b"new\n", "docs/3.md": None})
    assert a.read("docs/3.md") is None and a.read("docs/1.md") == b"new\n" != a.read("docs/2.md")
    a.write({"README.md": b"mine\n"})
    assert a.repo.commit("mine")
    assert a.repo.did.pulled == ["docs/1.md", "docs/2.md", "docs/3.md"]
    assert a.git("show", "--name-only", "--format=").split() == ["README.md"]
    assert a.git("log", "-1", "--format=%s", "HEAD~1") == "merge\n"
    assert a.repo.commit("nothing") is None and a.repo.did.pulled == []


def test_a_commit_that_cannot_finish_the_merge_does_nothing(pair, monkeypatch):
    a, _b = pair
    with pytest.MonkeyPatch.context() as mp:
        _dies_at(mp, "file docs/2.md")
        with pytest.raises(Dies):
            _bring(a, {"docs/1.md": b"new\n", "docs/2.md": b"new\n"})
    a.write({"README.md": b"mine\n"})
    (a.path.parent / "a.taking").write_text("{}")               # a hub record is going in
    head = a.git("rev-parse", "HEAD")
    assert a.repo.commit("mine") is None and "a merge is not in the folder" in a.repo.last_error
    out = a.repo.sync()
    assert not out.ok and "a merge is not in the folder" in out.message
    assert a.repo.late().pulled == [] and a.git("rev-parse", "HEAD") == head
    os.remove(a.path.parent / "a.taking")
    assert a.repo.sync().ok and a.read("docs/2.md") == b"new\n"


def test_late_never_raises(pair, monkeypatch, held):
    a, _b = pair
    held.add("1.md")
    _bring(a, {"docs/1.md": b"new\n"})
    held.clear()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gitput.GitPut, "put", lambda *a, **kw: 1 / 0)
        assert a.repo.late().pulled == []
    assert a.repo.late().pulled == ["docs/1.md"]
    assert ProjectRepo(str(a.path.parent / "no such project")).late() == SyncResult(True, "")


def test_nothing_goes_in_while_a_person_resolves_a_conflict(pair, held):
    a, _b = pair
    held.add("1.md")
    _bring(a, {"docs/1.md": b"new\n"})
    held.clear()
    (a.path / ".git" / "MERGE_HEAD").write_text(a.git("rev-parse", "HEAD"))
    assert a.repo.late().pulled == [] and a.behind()
    os.remove(a.path / ".git" / "MERGE_HEAD")
    assert a.repo.late().pulled == ["docs/1.md"]


OLD = '''
import json, sys
sys.path.insert(0, sys.argv[1])
from ferrodac.core.projectgit import ProjectRepo
repo = ProjectRepo(sys.argv[2])
open(sys.argv[2] + "/README.md", "w").write("in 1.4.6")
done = repo.sync(message="in 1.4.6")
print(json.dumps([done.ok, done.message, repo.is_dirty()]))
'''


@pytest.mark.parametrize("half", [False, True])
def test_back_to_1_4_6_and_here_again(pair, held, half):
    """It knows nothing of these notes, and commits what is in the folder. Nothing hinders it,
    and the notes do not count any more after that."""
    if why := fleet.available("1.4.6"):
        pytest.skip(why)
    a, b = pair
    held.add("1.md")
    news = {"docs/0.md": b"new\n", "docs/1.md": b"new\n", "docs/2.md": b"new\n"}
    if half:
        with pytest.MonkeyPatch.context() as mp:
            _dies_at(mp, "file docs/2.md")
            with pytest.raises(Dies):
                _bring(a, news)
    else:
        _bring(a, news)
    held.clear()
    r = subprocess.run([sys.executable, "-c", OLD, str(fleet.source("1.4.6")), str(a.path)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and json.loads(r.stdout)[::2] == [True, False], r.stderr + r.stdout
    out = a.repo.sync()
    assert out.ok and not out.behind and not out.missing and not a.repo.is_dirty()
    a.write({"README.md": b"here again\n"})
    assert a.repo.sync().ok and b.repo.sync().ok
    left = set(os.listdir(gitnotes.path(str(a.path))))
    assert not left & {"merge.json", "behind.json", "merge"}, left
    assert all(a.read(r) == b.read(r) for r in FILES) and a.read("README.md") == b"here again\n"
    assert a.read("docs/0.md") == b"new\n"


# -- the line ----------------------------------------------------------------------------------------------

def _noted(monkeypatch, bench, n, files=None):
    """The hub record ``n`` has gone into the folder. With ``files``, or what is in it."""
    has = {rel: raw for rel in ("project.json", "sources.json", "layouts/Main.json",
                                "layouts/Old.json", "layouts/New.json")
           if (raw := bench.read(rel)) is not None} | (files or {})
    notes = {**getattr(ProjectRepo.record_note, "notes", {}),
             str(bench.path): {"version": n, "record": record_of(has, {}, n)}}

    def note(folder):
        return notes.get(str(folder))
    note.notes = notes
    monkeypatch.setattr(ProjectRepo, "record_note", staticmethod(note))


@pytest.mark.parametrize("exact", [False, True])
def test_a_commit_says_which_record_is_in_it(pair, monkeypatch, exact):
    """"exact" only when it is asked for: what the record says, and nothing else."""
    a, _b = pair
    monkeypatch.setattr(gitbase, "SAY_EXACT", exact)
    a.write({"README.md": b"0\n"})
    assert a.repo.commit("no hub") and a.line() == ""
    _noted(monkeypatch, a, 8)
    a.write({"README.md": b"1\n"})
    assert a.repo.commit("as the record") and a.line() == "ferroDAC-Record: 8" + " exact" * exact
    message = a.git("log", "-1", "--format=%B")
    at = float(a.git("log", "-1", "--format=%at"))
    assert gitbase.record_named(message, at, at) == (8, exact)
    a.write({"layouts/Main.json": _layout("Mine")})
    assert a.repo.commit("an edit") and a.line() == "ferroDAC-Record: 8"
    _noted(monkeypatch, a, 0)
    a.write({"README.md": b"2\n"})
    assert a.repo.commit("never confirmed") and a.line() == ""


def test_a_commit_without_a_part_of_the_record_does_not_name_it(pair, monkeypatch, held):
    """A layout that this PC cannot put in place, or that is missing."""
    a, _b = pair
    _noted(monkeypatch, a, 8, {"layouts/a:b.json": _layout("x")})
    a.write({"README.md": b"1\n"})
    assert a.repo.commit("one") and a.line() == ""
    _noted(monkeypatch, a, 9)
    held.add("Main.json")
    _bring(a, {"layouts/Main.json": _layout("Two")})
    a.write({"README.md": b"2\n"})
    assert a.repo.commit("two") and a.line() == ""
    held.clear()
    a.repo.late()
    a.write({"README.md": b"3\n"})
    assert a.repo.commit("three") and a.line() == "ferroDAC-Record: 9"
    a.write({"README.md": b"4\n", "layouts/Old.json": None})
    assert a.repo.commit("four") and a.line() == "" and a.behind()
    a.repo.late()
    _delete(a, "layouts/Old.json")                  # an edit like any other
    assert a.repo.commit("five") and a.line() == "ferroDAC-Record: 9"


def test_a_record_that_comes_in_while_git_stages(pair, monkeypatch):
    """The commit has at least what it names: the note is read before the files are."""
    a, _b = pair
    _noted(monkeypatch, a, 8)
    a.write({"README.md": b"1\n"})
    real = a.repo._stage

    def stage():
        out = real()
        _noted(monkeypatch, a, 9)
        return out
    monkeypatch.setattr(a.repo, "_stage", stage)
    assert a.repo.commit("one") and a.line() == "ferroDAC-Record: 8"


@pytest.mark.parametrize("exact", [False, True])
def test_the_line_of_a_merge(pair, monkeypatch, exact):
    """Only what is known for sure: the record of the note if the merge says just that, else
    the highest one that a commit below it names."""
    a, _b = pair
    monkeypatch.setattr(gitbase, "SAY_EXACT", exact)
    _noted(monkeypatch, a, 9)
    note = a.repo._record_note()
    files = {rel: raw for rel, raw in FILES.items() if rel.endswith(".json")}
    full = "ferroDAC-Record: 9" + " exact" * exact
    assert a.repo.record_line(note, files, below=7) == full == a.repo.record_line(note, files, below=0)
    edited = {**files, "layouts/Main.json": _layout("Mine")}
    assert a.repo.record_line(note, edited, below=7) == "ferroDAC-Record: 7"
    assert a.repo.record_line(note, edited, below=0) == "" == a.repo.record_line(None, files, below=0)
    assert a.repo.record_line(None, files, below=7) == "ferroDAC-Record: 7"
    assert a.repo.record_line(note, files, {"layouts/Main.json"}, below=7) == "ferroDAC-Record: 7"
    assert a.repo.record_line(note, files, {"docs/1.md"}, below=7) == full


def test_a_note_that_cannot_be_read_stops_no_commit(pair, monkeypatch):
    a, _b = pair
    monkeypatch.setattr(ProjectRepo, "record_note", staticmethod(lambda folder: 1 / 0))
    a.write({"README.md": b"1\n"})
    assert a.repo.commit("one") and a.line() == ""


def test_two_projects_at_the_same_time(pair, monkeypatch):
    """Each commit names the record of its own project."""
    a, b = pair
    _noted(monkeypatch, a, 8)
    _noted(monkeypatch, b, 21)
    said, meet = {}, threading.Barrier(2)

    def work(bench):
        for i in range(3):
            bench.write({"README.md": b"%d\n" % i})
            meet.wait(20)
            bench.repo.commit("x")
            said.setdefault(bench.path.name, set()).add(bench.line())
    threads = [threading.Thread(target=work, args=(x,)) for x in pair]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert said == {"a": {"ferroDAC-Record: 8"}, "b": {"ferroDAC-Record: 21"}}


# -- the disk, and what a power cut leaves -------------------------------------------------------------------

def test_what_a_branch_points_to_is_on_the_disk(pair, monkeypatch):
    """git flushes nothing by itself, and a power cut leaves a branch without its files. (The
    hub never commits, and what it calls stays as it was.)"""
    a, _b = pair
    seen, real = [], projectgit.run_hidden
    monkeypatch.setattr(projectgit, "run_hidden", lambda cmd, **kw: seen.append(cmd) or real(cmd, **kw))
    monkeypatch.setattr(gitmerge, "safe", lambda git, many=False: {"core.fsync": "all"})
    a.write({"README.md": b"1\n"})
    assert a.repo.sync().ok
    assert a.repo.bundle(str(a.path.parent / "x.bundle"))
    for word in ("add", "commit", "fetch"):
        cmds = [c for c in seen if word in c]
        assert cmds and all("core.fsync=all" in c for c in cmds), word
    others = [c for c in seen if not {"add", "commit", "fetch", "merge"} & set(c)]
    assert any("bundle" in c for c in others) and not any("core.fsync=all" in c for c in others)


@pytest.mark.parametrize("name", ["index.lock", "HEAD.lock", "refs/heads/main.lock", "config.lock"])
def test_a_lock_file_from_before_the_pc_was_started(pair, monkeypatch, name):
    """git never removes one itself, and after a power cut nothing worked until somebody did.
    One that is newer belongs to a git that is at work."""
    a, _b = pair
    lock, now = a.path / ".git" / name, time.time()
    lock.write_text("")
    os.utime(lock, (now - 300, now - 300))
    a.write({"README.md": b"1\n"})
    monkeypatch.setattr(projectgit, "_pc_started", lambda: now - 600)
    a.repo.commit("one")
    assert lock.exists()
    monkeypatch.setattr(projectgit, "_pc_started", lambda: 0.0)         # not known
    a.repo.commit("two")
    assert lock.exists()
    monkeypatch.setattr(projectgit, "_pc_started", lambda: now - 60)
    a.write({"README.md": b"2\n"})
    assert a.repo.commit("three") and not lock.exists() and not a.repo.is_dirty()


def test_when_this_pc_was_started():
    assert 0 < projectgit._pc_started() < time.time()
