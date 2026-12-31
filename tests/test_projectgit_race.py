"""Files written while a project's git sync runs (DESIGN §8.2, "Written during a sync").

A hub record, a rename, a document or a procedure's plot lands in the folder at any moment of
a sync. The merge is computed beside the folder, so it goes on: what was written meanwhile is
in it, or is merged with it, and nobody hears of it. The write is placed by hooking the steps
of the sync, so nothing here depends on timing. Real repos: a bare "hub" and two clones."""

import json
import logging
import os
import subprocess
import threading
import time

import pytest

from ferrodac.core import gitnotes
from ferrodac.core.gitmerge import GitMerge
from ferrodac.core.gitput import GitPut

LAYOUT = "layouts/Main.json"


@pytest.fixture(autouse=True)
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


def _write(folder, rel, text):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")     # these bytes, on Windows too


def _read(folder, rel):
    return (folder / rel).read_text(encoding="utf-8")


def _out(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True,
                          check=True).stdout.decode("utf-8")


def _layout(*titles):
    return json.dumps({"layout": {"panels": [{"id": f"chart-{i}", "kind": "chart", "title": t}
                                             for i, t in enumerate(titles, 1)]}}, indent=2)


def _titles(folder):
    return [p["title"] for p in json.loads(_read(folder, LAYOUT))["layout"]["panels"]]


@pytest.fixture
def pair(tmp_path):
    """(bench A's folder and repo, colleague B's) — clones of one hub repo."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    for rel, text in {"project.json": '{"name": "P"}\n', LAYOUT: _layout("One", "Two"),
                      "notes.txt": "base\n", "docs/log.md": "one\ntwo\nthree\n",
                      "other.txt": "base\n"}.items():
        _write(a, rel, text)
    ra = ProjectRepo(str(a))
    ra.set_remote(str(bare))
    assert ra.sync().ok
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    return a, ra, b, ProjectRepo(str(b))


def _before_put(repo, monkeypatch, write):
    """``write(n)`` just before the n-th merge (from 1) goes into ``repo``'s folder: it is
    computed by then. Returns the plans."""
    real, plans = GitPut.put, []

    def put(self, plan, insist=False):
        if self.folder == repo.path:
            plans.append(plan)
            write(len(plans))
        return real(self, plan, insist)
    monkeypatch.setattr(GitPut, "put", put)
    return plans


def _after_fetch(repo, monkeypatch, write):
    """``write()`` runs once, right after the sync's fetch: its long, slow part."""
    real, done = repo._remote_op, []

    def op(*args, **kw):
        r = real(*args, **kw)
        if args[0] == "fetch" and not done:
            done.append(1)
            write()
        return r
    monkeypatch.setattr(repo, "_remote_op", op)


def _whole(folder):
    """What is in it, without git's own and what a sync has set aside."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and p.relative_to(folder).parts[0] not in (".git", "conflicts")}


def _same(a, b):
    """Two benches have the same. (On Windows a file that somebody has written with ``\\n`` comes
    to the others with ``\\r\\n``, if git is set up as its installer does it.)"""
    a, b = ({rel: raw.replace(b"\r\n", b"\n") for rel, raw in _whole(x).items()} for x in (a, b))
    assert a == b
    return True


# -- the write joins the sync ---------------------------------------------------------
#: (file, the colleague's version, the one written here, what becomes of the two)
WRITES = {
    "record": (LAYOUT, _layout("One", "theirs"), _layout("mine", "Two"), None),
    "rename": ("project.json", '{"name": "P", "description": "theirs"}', '{"name": "mine"}', None),
    "channel name": ("source_names.json", '{"names": {"a": "x"}}', '{"names": {"b": "y"}}', None),
    "document": ("docs/log.md", "by theirs\none\ntwo\nthree\n", "one\ntwo\nthree\nby mine\n",
                 "by theirs\none\ntwo\nthree\nby mine\n"),
    "procedure output": ("reports/procedures/i/e/plot.svg", "theirs\n", "mine\n", "mine\n"),
}


@pytest.mark.parametrize("when", ["during the fetch", "as the merge goes in"])
@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
@pytest.mark.parametrize("what", list(WRITES))
def test_a_file_written_during_a_sync_joins_it(pair, monkeypatch, what, kind, when):
    """Whatever is written, whether there is something to merge without it, and wherever in the
    sync it lands: the sync succeeds, and both benches have both changes."""
    rel, theirs, mine, both = WRITES[what]
    a, ra, b, rb = pair
    _write(b, rel, theirs)
    _write(b, "from_b.txt", "b\n")
    with monkeypatch.context() as m:
        m.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - 60} +0000")    # (theirs is older)
        assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
    if when == "during the fetch":
        _after_fetch(ra, monkeypatch, lambda: _write(a, rel, mine))
    else:
        _before_put(ra, monkeypatch, lambda n: n == 1 and _write(a, rel, mine))
    res = ra.sync()
    assert res.ok and res.pushed and not res.raced, res
    assert res.retried == (when == "as the merge goes in")
    assert not ra.is_dirty() and not res.copies and not res.asked
    assert "from_b.txt" in res.pulled and "other.txt" not in res.pulled
    if both:
        assert _read(a, rel) == both
    for word in ("theirs", "mine", '"x"', '"y"') if both is None else ():
        assert (word in theirs + mine) == (word in _read(a, rel)), word
    monkeypatch.undo()
    assert rb.sync().ok and _same(a, b)


def test_a_write_the_merge_does_not_touch_goes_along(pair, monkeypatch):
    a, ra, b, rb = pair
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    _after_fetch(ra, monkeypatch, lambda: _write(a, "docs/log.md", "mine\n"))
    res = ra.sync()
    assert res.ok and res.retried == 0 and not ra.is_dirty()
    monkeypatch.undo()
    _before_put(ra, monkeypatch, lambda n: _write(a, "docs/log.md", "mine, later\n"))
    _write(b, "from_b.txt", "b, again\n")
    assert rb.sync().ok
    res = ra.sync()                                             # too late for this one
    assert res.ok and res.retried == 0 and ra.is_dirty()
    assert _read(a, "docs/log.md") == "mine, later\n"


def test_two_writes_in_one_sync_take_two_retries(pair, monkeypatch, caplog):
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    assert rb.sync().ok
    plans = _before_put(ra, monkeypatch, lambda n: n < 3 and _write(a, LAYOUT, _layout(f"{n}", "Two")))
    res = ra.sync()
    assert res.ok and res.retried == 2 and len(plans) == 3, res
    monkeypatch.undo()
    assert rb.sync().ok and _titles(a) == _titles(b) == ["2", "theirs"]


def test_a_folder_that_never_rests_is_synced_too(pair, monkeypatch):
    """Somebody who drags a slider writes the layout again before every merge. After a few times
    the merge goes in all the same, and the last edit is merged with it."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    assert rb.sync().ok
    plans = _before_put(ra, monkeypatch, lambda n: _write(a, LAYOUT, _layout(f"mine {n}", "Two")))
    res = ra.sync()
    assert res.ok and res.pushed and 3 < len(plans) < 8, res
    assert _titles(a) == [f"mine {len(plans)}", "theirs"] and not ra.is_dirty()
    monkeypatch.undo()
    assert rb.sync().ok and _titles(b) == _titles(a)


def test_a_write_at_the_second_merge(pair, monkeypatch):
    """The push is rejected, because a colleague was faster, and one more file is written before
    the second merge."""
    a, ra, b, rb = pair
    _write(b, "from_b.txt", "1\n")
    assert rb.sync().ok
    _write(a, "other.txt", "changed here\n")
    real, pushes = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "push":
            pushes.append(1)
            if len(pushes) == 1:
                _write(b, LAYOUT, _layout("One", "theirs"))
                assert rb.sync().ok
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    put = GitPut.put

    def late(self, plan, insist=False):
        if len(pushes) == 1 and self.folder == str(a):
            _write(a, LAYOUT, _layout("mine", "Two"))
        return put(self, plan, insist)
    monkeypatch.setattr(GitPut, "put", late)
    res = ra.sync()
    assert res.ok and res.pushed and len(pushes) == 2 and _titles(a) == ["mine", "theirs"], res
    assert sorted(res.pulled) == ["from_b.txt", LAYOUT]


def test_others_who_are_faster_every_time(pair, monkeypatch):
    """Nothing is wrong, so the app tries again in seconds. What was merged is in the folder."""
    from ferrodac.core import projectgit
    a, ra, b, rb = pair
    monkeypatch.setattr(projectgit.time, "sleep", lambda _s: None)
    _write(a, "other.txt", "changed here\n")
    real, pushes = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "push":
            pushes.append(1)
            _write(b, "from_b.txt", f"{len(pushes)}\n")
            assert rb.sync().ok
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    res = ra.sync()
    assert not res.ok and res.raced and len(pushes) == projectgit.PUSHES
    assert res.message == "Not pushed: others were faster every time"
    assert _read(a, "from_b.txt") == f"{len(pushes) - 1}\n" and res.pulled == ["from_b.txt"]
    monkeypatch.undo()
    assert ra.sync().ok
    # the merges that nobody has got are not in the history
    assert len(_out(a, "log", "--merges", "--format=%H").split()) == 1


def test_a_failed_sync_says_what_it_had_merged(pair, monkeypatch):
    """The colleague's files are in the folder whether or not the push went through,
    and whatever stopped the sync after the merge."""
    a, ra, b, rb = pair
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    _write(a, "other.txt", "changed here\n")
    real = ra._remote_op

    def no_push(*args, **kw):
        if args[0] == "push":
            raise subprocess.TimeoutExpired("git", 120)
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", no_push)
    res = ra.sync()
    assert not res.ok and res.pulled == ["from_b.txt"], res


@pytest.mark.parametrize("lang", ["de", "fr"])
def test_what_the_server_says_is_understood_in_any_language(pair, monkeypatch, tmp_path, lang):
    """"There is no such branch yet" and "somebody was faster" are asked for in English,
    whatever the PC speaks. A first sync into an empty repository failed on a German one."""
    from ferrodac.core import projectgit
    monkeypatch.setenv("LANG", "en_GB.UTF-8")
    monkeypatch.setenv("LANGUAGE", lang)
    monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
    real, envs = projectgit.run_hidden, []

    def spy(cmd, *a, **kw):
        if {"fetch", "push"} & set(cmd):
            envs.append(kw["env"]["LC_ALL"])
        return real(cmd, *a, **kw)
    monkeypatch.setattr(projectgit, "run_hidden", spy)
    a, ra, _b, _rb = pair
    bare = tmp_path / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    ra.set_remote(str(bare))
    assert ra.sync().message == "Pushed." and envs == ["C", "C"]


# -- what a commit takes ----------------------------------------------------------------
def _on_add(repo, monkeypatch, act):
    """``act(n)`` around the n-th `git add -A`: before it returns; may raise."""
    real, adds = repo._git, []

    def spy(*args, **kw):
        r = real(*args, **kw)
        if args[:2] == ("add", "-A"):
            adds.append(1)
            act(len(adds))
        return r
    monkeypatch.setattr(repo, "_git", spy)
    return adds


def test_a_commit_stages_a_file_again_that_was_written_while_git_read_it(pair, monkeypatch):
    """git sizes a file and then opens it: one replaced in between is staged cut to
    its old length. The index does not match the file then, so it is staged again
    (here: the file is written right after the add). Old code committed the first."""
    a, ra, _b, _rb = pair
    _write(a, LAYOUT, "one\n")
    adds = _on_add(ra, monkeypatch, lambda n: n == 1 and _write(a, LAYOUT, "one, longer\n"))
    assert ra.commit("layout") and len(adds) == 2
    assert _out(a, "show", f"HEAD:{LAYOUT}").strip() == "one, longer" and not ra.is_dirty()


def test_a_commit_survives_a_file_that_appears_or_goes_while_it_runs(pair, monkeypatch):
    a, ra, _b, _rb = pair
    _write(a, LAYOUT, "one\n")

    def short_read(n):
        if n == 1:
            raise subprocess.CalledProcessError(
                128, "git", "", f"error: short read while indexing {LAYOUT}\n")
    adds = _on_add(ra, monkeypatch, short_read)
    assert ra.commit("layout") and ra.last_error is None and len(adds) == 2
    monkeypatch.undo()
    # nothing to stage, but a file appears before the status: not "nothing added"
    adds = _on_add(ra, monkeypatch, lambda n: n == 1 and _write(a, "docs/new.md", "new\n"))
    assert ra.commit("new doc") and ra.last_error is None and not ra.is_dirty()


@pytest.mark.skipif(os.name == "nt", reason="signals")
def test_a_git_killed_while_it_reads_leaves_no_lock_behind(pair, monkeypatch):
    """git maps a file over 32 KB; cut short under it, git dies of SIGBUS and leaves
    its index.lock, which refused every later commit for a quarter of an hour."""
    a, ra, _b, _rb = pair
    lock = a / ".git" / "index.lock"
    _write(a, LAYOUT, "one\n")

    def killed(n):
        if n == 1:
            lock.write_text("")
            raise subprocess.CalledProcessError(-7, "git", "", "")
    _on_add(ra, monkeypatch, killed)
    assert ra.commit("layout") and not lock.exists()


def test_a_file_that_never_rests_is_committed_as_it_is(pair, monkeypatch):
    """A log some program appends to all the time must not keep a commit from
    being made: staged a few times, then taken as it is, as before."""
    a, ra, _b, _rb = pair
    adds = _on_add(ra, monkeypatch, lambda n: _write(a, "docs/log.md", f"line {n}\n" * n))
    assert ra.commit("log") and 1 < len(adds) < 8 and ra.last_error is None


def test_a_large_file_still_being_written_is_staged_once(pair, monkeypatch):
    """A CSV export writes hundreds of megabytes into reports/ while the sync commits:
    each further try to stage it stored all of it once more (five copies in .git) and
    the commit held a part of it anyway. A layout written at the same moment is still
    staged again, without the export."""
    from ferrodac.core import projectgit
    monkeypatch.setattr(projectgit, "RESTAGE_MAX", 1000)
    a, ra, _b, _rb = pair
    csv = "reports/run [1]/data: a.csv" if os.name != "nt" else "reports/run [1]/data.csv"
    _write(a, csv, "1,2\n" * 1000)

    def grow(n):
        with open(a / csv, "a", encoding="utf-8", newline="") as fh:
            fh.write(f"{n},{n}\n" * 1000)
    adds = _on_add(ra, monkeypatch, grow)
    assert ra.commit("export") and len(adds) == 1
    monkeypatch.undo()
    first = _out(a, "show", f"HEAD:{csv}")
    copies = []

    def grow_and_write(n):
        grow(n)
        if n < 3:
            _write(a, LAYOUT, f"layout {n}\n")
        copies.append(_out(a, "rev-parse", f":{csv}"))
    monkeypatch.setattr(projectgit, "RESTAGE_MAX", 1000)
    adds = _on_add(ra, monkeypatch, grow_and_write)
    assert ra.commit("more") and len(adds) == 3
    assert _out(a, "show", f"HEAD:{LAYOUT}") == "layout 2\n"
    assert len(set(copies)) == 1 and len(_out(a, "show", f"HEAD:{csv}")) > len(first)
    monkeypatch.undo()                                   # the export has ended
    assert ra.commit("the rest") and not ra.is_dirty()
    assert _out(a, "show", f"HEAD:{csv}") == _read(a, csv)


# -- a file written while the merge goes in --------------------------------------------
@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
@pytest.mark.parametrize("how", ["sync", "pull"])
def test_a_record_written_while_a_merge_goes_in_is_not_lost(pair, monkeypatch, how, kind):
    """The hub's next record arrives when the merge has begun to go in, and is put into the
    folder by a worker. git's own merge overwrote it: the sync was fine, the record was noted as
    taken in, and its content was gone."""
    from ferrodac.core.projectlock import project_lock
    from ferrodac.core.projects import put_file
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    _write(b, "a slow.txt", "theirs\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
        assert ra.commit("mine")

    def record():
        with project_lock(str(a)).hold("record 2", timeout=30):
            put_file(str(a / LAYOUT), _layout("record 2", "Two").encode())

    def step(name):
        if name == "journal written":
            worker = threading.Thread(target=record)
            worker.start()
            worker.join()
    monkeypatch.setattr(GitPut, "probe", staticmethod(step))
    res = ra.sync() if how == "sync" else ra.pull()
    assert res.ok, res
    monkeypatch.undo()
    assert _titles(a) == ["record 2", "theirs"] and _read(a, "a slow.txt") == "theirs\n"
    assert ra.sync().ok and rb.sync().ok and _titles(b) == ["record 2", "theirs"]


def test_the_first_sync_of_an_empty_folder(pair, tmp_path):
    from ferrodac.core.projectgit import ProjectRepo
    a, ra, _b, _rb = pair
    c = tmp_path / "c"
    rc = ProjectRepo(str(c))
    rc.set_remote(str(tmp_path / "hub.git"))
    res = rc.sync()
    assert res.ok and LAYOUT in res.pulled and not res.copies, res
    assert rc.head() == ra.head() and rc.current_branch() == "main" and not rc.is_dirty()
    assert _same(a, c)


@pytest.mark.parametrize("how", ["sync", "pull"])
def test_nobody_waits_for_the_network_or_while_a_merge_is_computed(pair, monkeypatch, how):
    """The folder is free while git talks to the server, and while it merges: whoever writes
    a file, the user interface first of all, does not wait for that."""
    from ferrodac.core.projectlock import project_lock
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    assert rb.sync().ok
    _write(a, "other.txt", "changed here\n")
    asked = []

    def ask(what):
        def take():
            with project_lock(str(a)).hold("somebody", timeout=0):
                asked.append(what)
        t = threading.Thread(target=take)
        t.start()
        t.join()
    op, plan = ra._remote_op, GitMerge.plan
    monkeypatch.setattr(ra, "_remote_op", lambda *args, **kw: (ask(args[0]), op(*args, **kw))[1])
    monkeypatch.setattr(GitMerge, "plan", lambda *args: (ask("merge"), plan(*args))[1])
    assert getattr(ra, how)().ok
    assert asked == ["fetch", "merge", "push"][:3 if how == "sync" else 2]


# -- both have changed a file that is no document of ferroDAC's ----------------------------
@pytest.mark.parametrize("crlf", ["true", "input", "false"])
def test_no_file_ever_has_conflict_markers(pair, git_isolated, crlf):
    """Line endings (Windows' core.autocrlf, a CRLF file in the history) make a file compare
    unequal that nobody touched. This PC's version stays, the other one is beside it."""
    a, ra, b, rb = pair
    (b / "README.md").write_bytes(b"one\r\ntwo\r\n")
    assert rb.sync().ok and ra.sync().ok
    git_isolated.write_text(f"[core]\n\tautocrlf = {crlf}\n")
    (b / "README.md").write_bytes(b"one\r\ntheirs\r\n")
    assert rb.sync().ok
    (a / "README.md").write_bytes(b"one\r\nmine\r\n")
    res = ra.sync()
    [(rel, copy, _whose)] = res.copies
    assert res.ok and rel == "README.md", res
    assert (a / "README.md").read_bytes().split() == [b"one", b"mine"]
    assert (a / copy).read_bytes().split() == [b"one", b"theirs"]
    assert _out(a, "show", "HEAD:README.md").split() == ["one", "mine"]
    assert not ra.is_dirty()


@pytest.mark.parametrize("crlf", ["true", "input", "false"])
def test_a_file_that_git_has_with_windows_line_ends_is_no_edit(pair, git_isolated, crlf):
    """Python's csv module writes them on every system. Nobody here has touched these files, so
    what the colleague makes of them, or that he deletes them, is what everybody has."""
    a, ra, b, rb = pair
    names = ("procedures/bake.py", "reports/procedures/bake/result.csv", "data/run.csv",
             "docs/bake.md", LAYOUT)
    old, new = ({rel: (_layout(t) if rel == LAYOUT else f"# {t}\n\nT = 200\n").replace("\n", "\r\n")
                 for rel in names} for t in ("old", "new"))
    gone = [rel.replace(".", "-2.") for rel in names]
    for rel, two in zip(names, gone, strict=True):
        _write(b, rel, old[rel])
        _write(b, two, old[rel])
    assert rb.sync().ok
    git_isolated.write_text(f"[core]\n\tautocrlf = {crlf}\n")
    assert ra.sync().ok and not ra.is_dirty()
    git_isolated.write_text("[core]\n\tautocrlf = false\n")
    for rel, two in zip(names, gone, strict=True):
        _write(b, rel, new[rel])
        _put(b, two, None)
    assert rb.sync().ok
    git_isolated.write_text(f"[core]\n\tautocrlf = {crlf}\n")
    res, head = ra.sync(), rb.head()
    assert res.ok and not (res.retried or res.merged_again or res.copies), res
    assert ra.head() == head and not ra.is_dirty()
    for rel, two in zip(names, gone, strict=True):
        assert (a / rel).read_bytes() == new[rel].encode() and not (a / two).exists(), rel


# what the file is: (in the last common commit, ours, theirs, written as the merge goes in)
BESIDE = {
    "theirs changed it": ("base\n", "base\n", "theirs\n", "late\n"),
    "both changed it": ("base\n", "mine\n", "theirs\n", "late\n"),
    "theirs added it": (None, None, "theirs\n", "late\n"),
    "both added it": (None, "mine\n", "theirs\n", "late\n"),
    "theirs deleted it": ("base\n", "base\n", None, "late\n"),
    "we changed it, theirs deleted it": ("base\n", "mine\n", None, "late\n"),
    "theirs changed it, gone now": ("base\n", "base\n", "theirs\n", None),
    "both changed it, gone now": ("base\n", "mine\n", "theirs\n", None),
    "nobody changed it": ("base\n", "base\n", "base\n", "late\n"),
}


def _put(folder, rel, text):
    if text is not None:
        _write(folder, rel, text)
    elif (folder / rel).exists():
        gitnotes.deleted(str(folder), rel)              # as the app does
        (folder / rel).unlink()


@pytest.mark.parametrize("how", ["sync", "pull"])
@pytest.mark.parametrize("what", list(BESIDE))
def test_a_write_as_a_merge_with_a_conflict_goes_in(pair, monkeypatch, what, how):
    """Both sides edit notes.txt, and a table is written just before the result is put into the
    folder. The write stays, and what the colleague had made of the table is in a copy. (The
    sync used to stop there: with the merge undone, or half in the folder.)"""
    base, ours, theirs, late = BESIDE[what]
    a, ra, b, rb = pair
    rel = "data/Übersicht [1].csv"                      # (git quotes such names in its lists)
    _put(a, rel, base)
    assert ra.sync().ok and rb.sync().ok
    _put(b, rel, theirs)
    _write(b, "notes.txt", "theirs\n")
    assert rb.sync().ok
    _put(a, rel, ours)
    _write(a, "notes.txt", "mine\n")
    _before_put(ra, monkeypatch, lambda n: _put(a, rel, late))
    res = getattr(ra, how)()
    monkeypatch.undo()
    assert res.ok and not ra.in_conflict(), res
    assert _read(a, "notes.txt") == "mine\n"
    copies = {p.read_text() for p in (a / "conflicts").rglob("*") if p.is_file()}
    assert "theirs\n" in copies                         # that of notes.txt, at least
    now = _read(a, rel) if (a / rel).exists() else None
    if late:
        assert now == late
        if theirs == "theirs\n":
            assert sum(rel == r for r, *_ in res.copies) >= 1, res.copies
    else:                       # deleted, as a colleague's new version came: it is there again
        assert now in ("theirs\n", None)
    assert ra.sync().ok and rb.sync().ok and _same(a, b)


# -- a merge that fails ------------------------------------------------------------------
@pytest.mark.parametrize("how", ["sync", "pull"])
@pytest.mark.parametrize("where", ["plan", "put"])
def test_a_merge_that_fails_changes_nothing(pair, monkeypatch, how, where):
    """There is nothing to undo: the folder, the branch and git's index are as they were, and
    the next sync does it."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    assert rb.sync().ok
    _write(a, "other.txt", "changed here\n")
    assert ra.commit("mine")

    def fail(*_a, **_kw):
        raise OSError(28, "No space left on device", str(a))
    monkeypatch.setattr(*{"plan": (GitMerge, "plan", fail),
                          "put": (GitPut, "_write_new", fail)}[where])
    before, head = _whole(a), ra.head()
    res = getattr(ra, how)()
    assert not res.ok and "No space left on device" in res.message and not res.raced, res
    assert _whole(a) == before and ra.head() == head and not ra.is_dirty()
    assert os.listdir(a / ".git" / "ferrodac") in ([], ["deleted"])
    monkeypatch.undo()
    assert ra.sync().ok and _titles(a) == ["One", "theirs"]


@pytest.mark.parametrize("how", ["pull", "first sync"])
def test_a_merge_that_is_stopped_leaves_no_lock_behind(pair, tmp_path, monkeypatch, how):
    """Its time is up: the killed git leaves its index.lock, and then no commit works for the
    15 minutes until such a lock counts as stale."""
    from ferrodac.core.projectgit import ProjectRepo
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    assert rb.sync().ok
    if how == "first sync":
        a = tmp_path / "c"
        ra = ProjectRepo(str(a))
        ra.set_remote(str(tmp_path / "hub.git"))
    lock = a / ".git" / "index.lock"

    def stopped(_n):
        lock.write_text("")
        raise subprocess.TimeoutExpired("git", 120)
    _before_put(ra, monkeypatch, stopped)
    res = ra.pull() if how == "pull" else ra.sync()
    assert not res.ok and "timed out after 120 s" in res.message and not lock.exists(), res
    monkeypatch.undo()
    assert ra.sync().ok and _titles(a) == ["One", "theirs"]


# -- History > Pull --------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
def test_pull_takes_in_what_was_written_since_it_began(pair, monkeypatch, kind, caplog):
    """A pull is a sync without the push. What is written meanwhile is committed too, by the
    same author."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, _layout("One", "theirs"))
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")

    def write():
        _write(a, "source_names.json", "{}\n")
        _write(a, "from_b.txt", "written here\n")       # both new
    _after_fetch(ra, monkeypatch, write)
    caplog.set_level(logging.INFO, "ferrodac")
    head = _out(b, "rev-parse", "origin/main")
    res = ra.pull(author=("Ada", "ada@example.com"), message="Before pull")
    assert res.ok and not res.pushed and not ra.is_dirty(), res
    assert _titles(a) == ["One", "theirs"] and _read(a, "from_b.txt") == "written here\n"
    [(rel, copy, _whose)] = res.copies
    assert rel == "from_b.txt" and _read(a, copy) == "b\n"
    assert "ferroDAC-Version:" in _out(a, "log", "-1", "--format=%B")
    assert set(_out(a, "log", "-2", "--first-parent", "--format=%an").split()) == {"Ada"}
    assert "Before pull" in _out(a, "log", "--format=%s")
    _out(b, "fetch", "-q")
    assert _out(b, "rev-parse", "origin/main") == head       # nothing was published


# -- the record's layouts are written whole ---------------------------------------------
def _record(text, name="P"):
    return {"id": "a" * 32, "name": name, "version": 2, "sources": [], "windows": [],
            "layouts": {"Main": text}}


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be replaced on Windows")
def test_a_hub_copys_layout_is_never_seen_half_written(tmp_path):
    """A reader that opened the layout before a record rewrote it (git, committing)
    reads the old file to its end; the hub's own folders are written as before."""
    from ferrodac.core.projects import HubProject, Project
    for cls, whole in ((HubProject, True), (Project, False)):
        p = cls(str(tmp_path / cls.__name__))
        p.apply_record(_record("old " * 5000))
        with open(p.layout_path("Main"), encoding="utf-8") as fh:
            assert fh.read(4) == "old "
            p.apply_record(_record("new\n"))
            rest = fh.read()
        assert (rest == "old " * 4999) is whole
        with open(p.layout_path("Main"), encoding="utf-8") as fh:
            assert fh.read() == "new\n"
        assert os.listdir(p.layouts_dir) == ["Main.json"]


def test_a_layout_a_record_does_not_change_is_not_rewritten(tmp_path):
    from ferrodac.core.projects import HubProject, Project
    blob = json.dumps({"layout": {"panels": []}}, indent=2)
    p = HubProject(str(tmp_path / "p"))
    p.apply_record(_record(blob))
    path = p.layout_path("Main")
    os.utime(path, (1e9, 1e9))
    p.apply_record(_record(blob, name="Renamed"))
    assert p.name == "Renamed" and os.path.getmtime(path) == 1e9
    with open(path, "rb") as fh:                      # line ends as the hub's own writes
        hub_side = Project(str(tmp_path / "hub"))
        hub_side.apply_record(_record(blob))
        with open(hub_side.layout_path("Main"), "rb") as other:
            assert fh.read() == other.read()


def test_a_layout_another_program_holds_open_is_still_written(tmp_path, monkeypatch):
    """Windows refuses to rename over an open file (git reading it for a commit): the
    record's layout goes into the file in place, as before, never lost."""
    from ferrodac.core import projects
    p = projects.HubProject(str(tmp_path / "p"))
    p.apply_record(_record("old, and longer\n"))
    path, real = p.layout_path("Main"), os.replace

    def replace(src, dst):
        if str(dst) == path:
            raise PermissionError(13, "Access is denied")
        return real(src, dst)
    monkeypatch.setattr(projects.os, "replace", replace)
    p.apply_record(_record("new\n"))
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "new\n"
    assert os.listdir(p.layouts_dir) == ["Main.json"]
