"""Files written while a project's git sync runs (DESIGN §8.2, "Written during a sync").

A hub record, a rename, a document or a procedure's plot lands in the folder between
the sync's commit and its merge; git refuses the merge and the project used to stop
syncing for five minutes. What was written is committed too now and the merge is done
again — only for this refusal — and no half-written file goes into the history. The
write is placed by hooking the repo's own git calls, so nothing here depends on
timing. Real repos: a bare "hub" and two clones."""

import json
import logging
import os
import subprocess
import threading
import time

import pytest

from ferrodac.core import gitnotes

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


@pytest.fixture
def pair(tmp_path):
    """(bench A's folder and repo, colleague B's) — clones of one hub repo."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    for rel, text in {"project.json": '{"v": 1}\n', LAYOUT: "base\n", "notes.txt": "base\n",
                      "docs/log.md": "base\n", "other.txt": "base\n"}.items():
        _write(a, rel, text)
    ra = ProjectRepo(str(a))
    ra.set_remote(str(bare))
    assert ra.sync().ok
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    return a, ra, b, ProjectRepo(str(b))


def _is_merge(args):
    return "merge" in args and "FETCH_HEAD" in args


def _hook(repo, monkeypatch, before=None, after=None, result=None):
    """Watch ``repo``'s merges of FETCH_HEAD: ``before(n)`` runs just before the n-th
    (from 1), ``after(n)`` just after it, ``result(n)`` replaces it with a (returncode,
    stderr) unless None. Returns the list of the merges' environments."""
    real, merges = repo._git, []

    def spy(*args, **kw):
        if not _is_merge(args):
            return real(*args, **kw)
        merges.append(kw.get("extra_env") or {})
        n = len(merges)
        if before is not None:
            before(n)
        fake = result(n) if result is not None else None
        r = (subprocess.CompletedProcess(args, fake[0], "", fake[1]) if fake
             else real(*args, **kw))
        if after is not None:
            after(n)
        return r
    monkeypatch.setattr(repo, "_git", spy)
    return merges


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


# -- the race, resolved inside the sync --------------------------------------------
WRITES = {
    "record": (LAYOUT, "theirs\n", "mine\n"),
    "rename": ("project.json", '{"v": 2}\n', '{"v": 3}\n'),
    "channel name": ("source_names.json", '{"names": {"a": "x"}}\n', '{"names": {"a": "y"}}\n'),
    "document": ("docs/log.md", "base\ntheirs\n", "base\nmine\n"),
    "procedure output": ("reports/procedures/i/e/plot.svg", "theirs\n", "mine\n"),
}


@pytest.mark.parametrize("when", ["during the fetch", "as the merge starts"])
@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
@pytest.mark.parametrize("what", list(WRITES))
def test_a_file_written_during_a_sync_joins_it(pair, monkeypatch, caplog, what, kind, when):
    """Whatever is written, whether git would fast-forward or merge, and wherever in
    the sync it lands: the sync succeeds, both sides have what was written here, and
    the log (not the user) hears of the retry. (Old code: "the merge did not
    complete".)"""
    rel, theirs, mine = WRITES[what]
    a, ra, b, rb = pair
    _write(b, rel, theirs)
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
    if when == "during the fetch":
        _after_fetch(ra, monkeypatch, lambda: _write(a, rel, mine))
    else:
        _hook(ra, monkeypatch, before=lambda n: n == 1 and _write(a, rel, mine))
    caplog.set_level(logging.INFO, "ferrodac")
    res = ra.sync()
    assert res.ok and res.pushed and res.retried == 1 and not res.raced, res
    assert _read(a, rel) == mine and not ra.in_conflict() and not ra.is_dirty()
    assert "from_b.txt" in res.pulled                 # what origin brought here …
    assert rel not in res.pulled and "other.txt" not in res.pulled    # … and only that
    assert any(rel in r.message and "merging again" in r.getMessage()
               for r in caplog.records)
    assert rb.sync().ok and _read(b, rel) == mine


def test_a_write_the_merge_does_not_touch_needs_no_retry(pair, monkeypatch):
    a, ra, b, rb = pair
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    _after_fetch(ra, monkeypatch, lambda: _write(a, "docs/log.md", "mine\n"))
    res = ra.sync()
    assert res.ok and res.retried == 0 and ra.is_dirty()       # the next sync's
    assert _read(a, "docs/log.md") == "mine\n"


def test_two_writes_in_one_sync_take_two_retries(pair, monkeypatch):
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    merges = _hook(ra, monkeypatch, before=lambda n: n < 3 and _write(a, LAYOUT, f"{n}\n"))
    res = ra.sync()
    assert res.ok and res.retried == 2 and len(merges) == 3, res
    assert rb.sync().ok and _read(b, LAYOUT) == "2\n"


def test_gits_own_stash_failing_once_is_retried(pair, monkeypatch):
    """A real merge runs `git stash create` first, which dies when a file changes
    while it reads it: seen once in the mixed-fleet tests, exit code 128."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    merges = _hook(ra, monkeypatch, result=lambda n: (128, "fatal: stash failed\n")
                   if n == 1 else None)
    res = ra.sync()
    assert res.ok and len(merges) == 2 and _read(a, LAYOUT) == "theirs\n", res


# -- telling the race from everything else -------------------------------------------
@pytest.mark.parametrize("lang", ["de", "fr"])
def test_the_refusal_is_recognised_in_any_language(pair, monkeypatch, lang):
    """The merge is asked for in English whatever the PC speaks."""
    monkeypatch.setenv("LANG", "en_GB.UTF-8")
    monkeypatch.setenv("LANGUAGE", lang)
    monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    merges = _hook(ra, monkeypatch, before=lambda n: n == 1 and _write(a, LAYOUT, "mine\n"))
    assert ra.sync().ok and len(merges) == 2
    assert all(env.get("LC_ALL") == "C" for env in merges)


def test_a_refusal_in_words_nobody_knows_is_told_by_the_changed_file(pair, monkeypatch):
    """Should git word it differently one day: a plain refusal while a file the merge
    must write is changed here is this one."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok

    def refuse(n):
        if n > 1:
            return None
        _write(a, LAYOUT, "mine\n")
        return 1, "Fehler: Ihre lokalen Änderungen würden überschrieben werden\n"
    _hook(ra, monkeypatch, result=refuse)
    res = ra.sync()
    assert res.ok and res.retried == 1 and _read(a, LAYOUT) == "mine\n", res


@pytest.mark.parametrize("said, code, names, race", [
    ("error: Your local changes to the following files would be overwritten by merge:\n"
     "\tf\nAborting", 1, [], True),
    ("error: The following untracked working tree files would be overwritten by merge:\n"
     "\tn\nAborting\nMerge with strategy ort failed.", 2, [], True),
    ("error: The following untracked working tree files would be removed by merge:", 1, [],
     True),
    ("error: Updating the following directories would lose untracked files in them:", 1, [],
     True),
    ("error: Entry 'f' not uptodate. Cannot merge.", 128, [], True),
    ("fatal: stash failed", 128, [], True),
    # git putting the folder back after its refusal, itself raced (seen in the probes)
    ("error: Your local changes to the following files would be overwritten by merge:\n"
     "error: unable to create file f: File exists\nfatal: x", 128, ["f"], True),
    ("no words at all", 2, ["f"], True),
    ("no words at all", 2, [], False),
    # Windows: another program holds the file open; the merge got half way
    ("error: unable to unlink old 'data.csv': Invalid argument", 1, ["f"], False),
    ("error: unable to write file f", 1, ["f"], False),
    ("error: open(\"f\"): Permission denied", 1, ["f"], False),
    ("error: cannot replace f: Operation not permitted", 1, ["f"], False),
    # a name this PC cannot create (over 260 characters on Windows): git had written the
    # other files by then, so those differ from the last commit
    ("error: unable to create file a/b.svg: File name too long", 1, ["f"], False),
    ("error: unable to create file a/b.svg: Filename too long\n"
     "Merge with strategy ort failed.", 2, ["f"], False),
    ("error: unable to create file a: b.svg: No such file or directory", 1, ["f"], False),
    ("error: unable to create symlink l: Function not implemented", 1, ["f"], False),
    ("error: unable to create file f: File exists\n"
     "error: unable to create file a/b.svg: File name too long", 1, ["f"], False),
    # … but a record's rename that got there first is a write here
    ("error: unable to create file f: File exists", 1, ["f"], True),
    ("error: unable to create file run 3: f: File exists\n"
     "Merge with strategy ort failed.", 2, ["run 3: f"], True),
    ("fatal: Unable to create '/p/.git/index.lock': File exists.", 128, ["f"], False),
    ("error: Unable to create '/p/.git/index.lock': File exists.", 1, ["f"], False),
    ("fatal: bad object 1234", 128, ["f"], False),
])
def test_what_counts_as_written_meanwhile(said, code, names, race):
    from ferrodac.core.projectgit import ProjectRepo
    r = subprocess.CompletedProcess([], code, "", said)
    assert ProjectRepo._refused_for_changes(r, names) is race


def test_other_failures_are_not_retried(pair, monkeypatch, tmp_path):
    """A real conflict, a file another program holds, another git's lock, a repo that
    is gone: one merge at most, the message as ever, and not "raced"."""
    a, ra, b, rb = pair
    _write(b, "notes.txt", "theirs\n")
    assert rb.sync().ok
    _write(a, "notes.txt", "mine\n")
    merges = _hook(ra, monkeypatch)
    res = ra.sync()
    assert not res.ok and "both edit notes.txt" in res.message, res
    assert len(merges) == 1 and not res.raced and res.retried == 0
    monkeypatch.undo()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for code, said in ((1, "error: unable to unlink old 'notes.txt': Invalid argument"),
                       (128, "fatal: unable to read tree 1234")):
        merges = _hook(ra, monkeypatch, result=lambda n, r=(code, said): r)
        res = ra.sync()
        assert not res.ok and "the merge did not complete" in res.message, res
        assert len(merges) == 1 and not res.raced and res.retried == 0
        monkeypatch.undo()
    lock = a / ".git" / "index.lock"
    merges = _hook(ra, monkeypatch, before=lambda n: lock.write_text(""))
    res = ra.sync()
    lock.unlink()
    assert not res.ok and not res.raced and len(merges) == 1, res
    monkeypatch.undo()
    ra.set_remote(str(tmp_path / "gone.git"))
    merges = _hook(ra, monkeypatch)
    res = ra.sync()
    assert not res.ok and not res.raced and not merges, res


def test_a_file_this_pc_cannot_create_is_named_and_not_retried(pair, monkeypatch):
    """A colleague's file whose path is too long for this PC (over 260 characters on
    Windows). git writes the other files, then fails: those are not "written here", and
    the report names the file, at the next sync's real merge too. (They were committed
    at once as if somebody had written them, and what the user read was "Merge with
    strategy ort failed.") git's answers as recorded; its half merge is written here."""
    a, ra, b, rb = pair
    _write(b, "notes.txt", "theirs\n")
    _write(b, "reports/long.svg", "plot\n")
    assert rb.sync().ok
    said = "error: unable to create file reports/long.svg: File name too long\n"

    def fail(n):
        if n == 1:
            _write(a, "notes.txt", "theirs\n")
            return 1, said
        return 2, said + "Merge with strategy ort failed.\n"
    merges = _hook(ra, monkeypatch, result=fail)
    for n in (1, 2):
        res = ra.sync()
        assert not res.ok and not res.raced and res.retried == 0 and len(merges) == n, res
        assert "reports/long.svg: File name too long" in res.message, res


def test_a_refusal_with_nothing_written_is_a_failure_not_a_race(pair, monkeypatch):
    """git keeps refusing and there is nothing to commit in between: something else
    keeps it from merging. One more try, then today's report (and its back-off)."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    head = ra.head()
    merges = _hook(ra, monkeypatch, result=lambda n: (128, "fatal: stash failed\n"))
    res = ra.sync()
    assert not res.ok and not res.raced and len(merges) == 2, res
    assert "the merge did not complete (fatal: stash failed)" in res.message
    assert ra.head() == head


def test_a_write_after_one_that_git_put_back_is_still_a_race(pair, monkeypatch):
    """Refusing a real merge, git may put the folder back to the last commit: then the
    write is gone and there is nothing to commit. The next record is a race again,
    not "refused twice with nothing written"."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    merges = _hook(ra, monkeypatch, before=lambda n: n == 2 and _write(a, LAYOUT, "mine\n"),
                   result=lambda n: (2, "error: Your local changes to the following files "
                                        "would be overwritten by merge:\n") if n == 1 else None)
    res = ra.sync()
    assert res.ok and res.retried == 2 and len(merges) == 3, res
    assert _read(a, LAYOUT) == "mine\n"


def test_a_file_that_is_always_different_is_a_failure_not_a_race(pair, monkeypatch):
    """git calls a file changed and `add -A` has nothing to commit for it (two names
    that differ in case only, on Windows): tried, then reported as ever, and not
    again every few seconds."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    _after_fetch(ra, monkeypatch, lambda: _write(a, LAYOUT, "mine\n"))

    def nothing_to_commit(*_a, **_k):
        ra.last_error = None
    monkeypatch.setattr(ra, "commit", nothing_to_commit)
    res = ra.sync()
    assert not res.ok and not res.raced and "did not complete" in res.message, res
    assert _read(a, LAYOUT) == "mine\n"


def test_a_folder_that_keeps_changing_gives_up_as_raced(pair, monkeypatch):
    """Written again before every merge: three retries, then "raced" — the caller runs
    the sync again in seconds — with nothing lost and no merge left behind."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    merges = _hook(ra, monkeypatch, before=lambda n: _write(a, LAYOUT, f"mine {n}\n"))
    res = ra.sync()
    assert not res.ok and res.raced and res.retried == 3 and len(merges) == 4, res
    assert res.message == f"Not synced: {LAYOUT} is still being written here."
    assert _read(a, LAYOUT) == "mine 4\n" and not ra.in_conflict()
    monkeypatch.undo()
    assert ra.sync().ok and rb.sync().ok and _read(b, LAYOUT) == "mine 4\n"


def _origin_moves_at_the_first_push(ra, rb, b, monkeypatch, rel, text, at_fetch=None):
    """A's first push is rejected for real: B pushes ``rel`` just before it.
    ``at_fetch(n)`` runs right after A's n-th fetch."""
    real, seen = ra._remote_op, {"push": 0, "fetch": 0}

    def op(*args, **kw):
        seen[args[0]] += 1
        if args[0] == "push" and seen["push"] == 1:
            _write(b, rel, text)
            assert rb.sync().ok
        r = real(*args, **kw)
        if args[0] == "fetch" and at_fetch is not None:
            at_fetch(seen["fetch"])
        return r
    monkeypatch.setattr(ra, "_remote_op", op)


@pytest.mark.parametrize("when", ["during the second fetch", "as the second merge starts"])
def test_a_write_at_the_second_merge_is_still_a_race(pair, monkeypatch, when):
    """The first merge needs all three retries, the push is rejected (a colleague was
    faster) and one more file is written before the second merge: outrun, the caller
    tries again in seconds. (It was a failure with five minutes of back-off, "Not
    synced:  is still being written here." or git's own words.)"""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    fetch = when == "during the second fetch"
    _hook(ra, monkeypatch, before=lambda n: (n <= 3 or n == 5 and not fetch)
          and _write(a, LAYOUT, f"mine {n}\n"))
    _origin_moves_at_the_first_push(
        ra, rb, b, monkeypatch, LAYOUT, "theirs again\n",
        at_fetch=lambda n: n == 2 and fetch and _write(a, LAYOUT, "mine, once more\n"))
    res = ra.sync()
    assert not res.ok and res.raced and res.retried == 3, res
    assert res.message == f"Not synced: {LAYOUT} is still being written here."
    monkeypatch.undo()
    assert ra.sync().ok and rb.sync().ok
    assert _read(b, LAYOUT) == ("mine, once more\n" if fetch else "mine 5\n")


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


# -- no half-written file ------------------------------------------------------------
def _committed(folder, rel):
    """Every version of ``rel`` in the history."""
    out = []
    for sha in _out(folder, "rev-list", "HEAD", "--", rel).split():
        r = subprocess.run(["git", "-C", str(folder), "cat-file", "blob", f"{sha}:{rel}"],
                           capture_output=True)
        out += [r.stdout.decode()] if r.returncode == 0 else []
    return out


def test_the_retry_waits_until_a_file_is_written_to_its_end(pair, monkeypatch):
    """A colleague's change waits while a file is copied into the folder piece by
    piece: the retry commits it whole, never a part of it."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    parts = [f"part {i}\n" * 50 for i in range(8)]
    path = a / "docs" / "datasheet.txt"
    started = threading.Event()

    def copy():
        with open(path, "w", encoding="utf-8", newline="") as fh:
            for part in parts:
                fh.write(part)
                fh.flush()
                started.set()
                time.sleep(0.08)
    copier = threading.Thread(target=copy)

    def write():
        _write(a, LAYOUT, "mine\n")
        copier.start()
        started.wait(5)
    _after_fetch(ra, monkeypatch, write)
    res = ra.sync()
    copier.join()
    assert res.ok and res.retried == 1, res
    assert _committed(a, "docs/datasheet.txt") == ["".join(parts)]


def test_a_retry_never_commits_while_a_file_is_still_written(pair, monkeypatch):
    from ferrodac.core import projectgit
    monkeypatch.setattr(projectgit, "SETTLE_MAX_S", 0.4)
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    stop = threading.Event()

    def grow():
        with open(a / "docs" / "big.txt", "w", encoding="utf-8") as fh:
            while not stop.wait(0.01):
                fh.write("x" * 100)
                fh.flush()
    writer = threading.Thread(target=grow)
    _after_fetch(ra, monkeypatch, lambda: (_write(a, LAYOUT, "mine\n"), writer.start()))
    head = ra.head()
    try:
        res = ra.sync()
    finally:
        stop.set()
        writer.join()
    assert not res.ok and res.raced and "docs/big.txt is still being written" in res.message
    assert ra.head() == head and _read(a, LAYOUT) == "mine\n"      # nothing committed
    assert ra.sync().ok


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


# -- a file written during the merge itself ------------------------------------------
def _colleague_and(pair, kind):
    """The colleague changed the layout and ``a slow.txt``; ``real merge``: something else
    was committed here as well."""
    a, ra, b, rb = pair
    _write(a, "a slow.txt", "base\n")
    assert ra.sync().ok and rb.sync().ok
    _write(b, LAYOUT, "theirs\n")
    _write(b, "a slow.txt", "theirs\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
        assert ra.commit("mine")


def _git_pauses_in_its_merge(folder):
    """git stops for a moment when it writes ``a slow.txt``: it has looked at every file
    by then, and the layout, the next one, is not written yet. Whatever is written into
    the layout now, git overwrites without a word. Returns the file it makes there."""
    _out(folder, "config", "filter.slow.smudge", "touch .git/merging; sleep 0.4; cat")
    _write(folder, ".git/info/attributes", '"a slow.txt" filter=slow\n')
    return folder / ".git" / "merging"


@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
@pytest.mark.parametrize("how", ["sync", "pull"])
def test_a_record_written_while_git_merges_is_not_lost(pair, how, kind):
    """The hub's next record arrives when git has begun to merge, and is put into the
    folder by a worker. git overwrote it: the sync was fine, the record was noted as taken
    in, and its content was gone. Now it waits for the end of the merge."""
    from ferrodac.core.projectlock import project_lock
    from ferrodac.core.projects import put_file
    a, ra, b, rb = pair
    _colleague_and(pair, kind)
    merging = _git_pauses_in_its_merge(a)
    seen = []

    def record():
        end = time.monotonic() + 30
        while not merging.exists() and time.monotonic() < end:
            time.sleep(0.002)
        seen.append(merging.exists())
        with project_lock(str(a)).hold("record 2", timeout=30):
            put_file(str(a / LAYOUT), b"record 2\n")
    worker = threading.Thread(target=record)
    worker.start()
    ok, msg = (lambda r: (r.ok, r.message))(ra.sync()) if how == "sync" else ra.pull()
    worker.join()
    assert ok and seen == [True], msg
    assert _read(a, LAYOUT) == "record 2\n" and _read(a, "a slow.txt") == "theirs\n"
    assert ra.sync().ok and rb.sync().ok and _read(b, LAYOUT) == "record 2\n"


def test_the_first_merge_into_an_empty_folder_is_locked_too(pair, tmp_path):
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.core.projectlock import LockTimeout, project_lock
    c = tmp_path / "c"
    rc = ProjectRepo(str(c))
    rc.set_remote(str(tmp_path / "hub.git"))
    merging, held = _git_pauses_in_its_merge(c), []
    a, ra, _b, _rb = pair
    _write(a, "a slow.txt", "1\n")
    assert ra.sync().ok

    def look():
        while not merging.exists():
            time.sleep(0.002)
        try:
            with project_lock(str(c)).hold("look", timeout=0):
                held.append(False)
        except LockTimeout:
            held.append(True)
    worker = threading.Thread(target=look, daemon=True)
    worker.start()
    res = rc.sync()
    worker.join(20)
    assert res.ok and held == [True] and "a slow.txt" in res.pulled, res
    assert rc.head() == ra.head() and rc.current_branch() == "main" and not rc.is_dirty()


@pytest.mark.parametrize("how", ["sync", "pull"])
def test_nobody_waits_for_the_network_or_for_a_quiet_folder(pair, monkeypatch, how):
    """The folder is free while git talks to the server, and while a sync waits for a file
    to be written to its end: whoever writes it may want the folder."""
    from ferrodac.core.projectlock import project_lock
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    asked = []

    def ask(what):
        def take():
            with project_lock(str(a)).hold("somebody", timeout=0):
                asked.append(what)
        t = threading.Thread(target=take)
        t.start()
        t.join()
    op, settle = ra._remote_op, ra._settle
    monkeypatch.setattr(ra, "_remote_op", lambda *args, **kw: (ask(args[0]), op(*args, **kw))[1])
    monkeypatch.setattr(ra, "_settle", lambda: (ask("quiet"), settle())[1])
    _hook(ra, monkeypatch, before=lambda n: n == 1 and _write(a, LAYOUT, "mine\n"))
    if how == "sync":
        assert ra.sync().ok and asked == ["fetch", "quiet", "push"]
    else:
        assert not ra.pull(recommit="Before pull")[0]         # both changed the layout
        assert asked == ["fetch", "quiet"] and _read(a, LAYOUT) == "mine\n"


def test_a_record_written_while_a_conflict_is_resolved_is_kept(pair, monkeypatch):
    """The merge conflicts on a record's layout (keep ours); the next record rewrites
    the file before "ours" is put back. Old code put the committed copy over it: the
    colleague's last edit was gone here, with the record noted as taken in."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    _write(a, LAYOUT, "record 1\n")
    _hook(ra, monkeypatch, after=lambda n: _write(a, LAYOUT, "record 2\n"))
    res = ra.sync()
    assert res.ok and "kept this copy" in res.message, res
    assert _read(a, LAYOUT) == "record 2\n"
    assert rb.sync().ok and _read(b, LAYOUT) == "record 2\n"


@pytest.mark.parametrize("crlf", ["true", "input", "false"])
def test_keep_ours_never_commits_conflict_markers(pair, monkeypatch, git_isolated, crlf):
    """Line endings (Windows' core.autocrlf, a CRLF file in the history) make a file
    compare unequal that nobody touched: ours is kept then too, never git's markers."""
    a, ra, b, rb = pair
    (b / "README.md").write_bytes(b"one\r\ntwo\r\n")
    assert rb.sync().ok and ra.sync().ok
    git_isolated.write_text(f"[core]\n\tautocrlf = {crlf}\n")
    (b / "README.md").write_bytes(b"one\r\ntheirs\r\n")
    assert rb.sync().ok
    (a / "README.md").write_bytes(b"one\r\nmine\r\n")
    res = ra.sync()
    assert res.ok and "kept this copy" in res.message, res
    assert (a / "README.md").read_bytes().split() == [b"one", b"mine"]
    assert _out(a, "show", "HEAD:README.md").split() == ["one", "mine"]
    assert not ra.is_dirty()


def test_a_file_with_conflict_markers_is_never_taken_for_an_edit(pair, monkeypatch):
    """Should a filter make the file compare unequal to what git says it wrote."""
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    _write(a, LAYOUT, "mine\n")
    real = ra._as_written
    monkeypatch.setattr(ra, "_as_written", lambda blob: (
        b"something else\n" if blob.startswith("AUTO_MERGE") else real(blob)))
    assert ra.sync().ok
    assert _read(a, LAYOUT) == "mine\n" and _out(a, "show", f"HEAD:{LAYOUT}") == "mine\n"


# -- a write next to a real conflict: the merge is undone, the write stays ---------------
# what the file is: (in the last common commit, ours, theirs, written after the merge)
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


def _get(folder, rel):
    return _read(folder, rel) if (folder / rel).exists() else None


def _conflict_beside(pair, rel, base, ours, theirs):
    """Both sides edit notes.txt (a real conflict) and have ``rel`` as given."""
    a, ra, b, rb = pair
    _put(a, rel, base)
    assert ra.sync().ok and rb.sync().ok
    _put(b, rel, theirs)
    _write(b, "notes.txt", "theirs\n")
    assert rb.sync().ok
    _put(a, rel, ours)
    _write(a, "notes.txt", "mine\n")


@pytest.mark.parametrize("how", ["sync", "pull"])
@pytest.mark.parametrize("what", list(BESIDE))
def test_a_write_next_to_a_conflict_leaves_no_merge_behind(pair, monkeypatch, what, how):
    """A record between the merge and its undo: git refused the undo, the folder stayed
    mid-merge with conflict markers in the user's notes, and every later sync and
    commit was refused until somebody used git by hand. Written on a file that itself
    conflicts, the undo threw the write away. Now: undone, the write stays."""
    rel = "layouts/Main [1].json"
    base, ours, theirs, late = BESIDE[what]
    _conflict_beside(pair, rel, base, ours, theirs)
    a, ra, b, rb = pair
    _hook(ra, monkeypatch, after=lambda n: _put(a, rel, late))
    if how == "sync":
        res = ra.sync()
        ok, msg = res.ok, res.message
    else:
        assert ra.commit("Before pull")
        ok, msg = ra.pull(recommit="Before pull")
    assert not ok and "notes.txt" in msg and "Nothing was changed" in msg, msg
    assert not ra.in_conflict() and _read(a, "notes.txt") == "mine\n"
    assert _get(a, rel) == late
    monkeypatch.undo()
    _write(a, "notes.txt", "theirs\n")                   # the user settles it: both agree
    assert ra.sync().ok and rb.sync().ok and _get(b, rel) == late


def test_a_write_next_to_a_conflict_is_kept_whatever_its_name(pair, monkeypatch):
    """git quotes such names in its plain listings."""
    a, ra, _b, _rb = pair
    rel = "layouts/Übersicht 3.json"
    _conflict_beside(pair, rel, "base\n", "mine\n", "theirs\n")
    _hook(ra, monkeypatch, after=lambda n: _write(a, rel, "late\n"))
    assert not ra.sync().ok and not ra.in_conflict()
    assert _read(a, rel) == "late\n" and _read(a, "notes.txt") == "mine\n"


def test_a_write_during_the_undo_is_kept_too(pair, monkeypatch):
    """Written again when everything is staged for the undo, just before git runs it, on
    a file that conflicts and on one that does not: git refuses, and it is done again."""
    _conflict_beside(pair, LAYOUT, "base\n", "mine\n", "theirs\n")
    a, ra, b, rb = pair
    _write(b, "project.json", '{"v": 2}\n')
    assert rb.sync().ok
    real, aborts = ra._git, []

    def spy(*args, **kw):
        if "--abort" in args:
            aborts.append(1)
            if len(aborts) < 3:
                _write(a, LAYOUT, f"late {len(aborts)}\n")
                _write(a, "project.json", f'{{"late": {len(aborts)}}}\n')
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", spy)
    res = ra.sync()
    assert not res.ok and len(aborts) == 3 and not ra.in_conflict(), res
    assert _read(a, LAYOUT) == "late 2\n" and _read(a, "project.json") == '{"late": 2}\n'
    assert _read(a, "notes.txt") == "mine\n"


def test_a_merge_that_cannot_be_undone_is_left_as_a_conflict(pair, monkeypatch):
    """git keeps refusing (a file another program holds open): reported as ever, and the
    files still conflict in the index, so a commit by hand cannot take the markers."""
    _conflict_beside(pair, LAYOUT, "base\n", "mine\n", "theirs\n")
    from ferrodac.core import projectgit
    monkeypatch.setattr(projectgit, "SETTLE_QUIET_S", 0.0)
    a, ra, _b, _rb = pair
    real = ra._git
    monkeypatch.setattr(ra, "_git", lambda *args, **kw: (
        subprocess.CompletedProcess(args, 128, "", "error: unable to unlink old")
        if "--abort" in args else real(*args, **kw)))
    res = ra.sync()
    assert not res.ok and "could not be undone automatically" in res.message, res
    assert sorted(ra.conflicted_files()) == [LAYOUT, "notes.txt"]
    monkeypatch.undo()
    _out(a, "merge", "--abort")
    assert _read(a, "notes.txt") == "mine\n" and _read(a, LAYOUT) == "mine\n"


@pytest.mark.parametrize("crlf", ["true", "input", "false"])
@pytest.mark.parametrize("how", ["sync", "pull"])
def test_an_undo_with_nothing_written_restores_the_last_commit(pair, git_isolated, how, crlf):
    """Every kind of conflict and of merged file, with Windows' line endings too: after
    the undo the folder is what `merge --abort` alone makes of it, nothing "put back"."""
    a, ra, b, rb = pair
    lines = "".join(f"line {i}\n" for i in range(40))
    for rel in ("moved.txt", "docs/gone.txt", "docs/ours_gone.txt", "merged.txt"):
        _write(a, rel, lines + rel)
    (a / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (a / "blob.bin").write_bytes(bytes(range(256)))
    assert ra.sync().ok and rb.sync().ok
    git_isolated.write_text(f"[core]\n\tautocrlf = {crlf}\n")
    for folder, who in ((b, "theirs"), (a, "mine")):
        _write(folder, "notes.txt", f"{who}\n")
        _write(folder, "docs/both new.txt", f"{who}\n")
        (folder / "crlf.txt").write_bytes(b"one\r\n" + who.encode() + b"\r\n")
        (folder / "blob.bin").write_bytes(bytes(range(255)) + who.encode())
        os.rename(folder / "moved.txt", folder / f"moved by {who}.txt")
    _write(b, "merged.txt", "theirs\n" + lines + "merged.txt")
    _write(a, "merged.txt", lines + "merged.txt mine\n")
    _write(b, "docs/from_b.txt", "b\n")
    (b / "docs/gone.txt").unlink()
    _write(a, "docs/gone.txt", "mine\n")
    _write(b, "docs/ours_gone.txt", "theirs\n")
    (a / "docs/ours_gone.txt").unlink()
    assert rb.sync().ok
    assert ra.commit("mine")

    def files():
        return {str(p.relative_to(a)): p.read_bytes() for p in a.rglob("*")
                if p.is_file() and ".git" not in p.parts}
    here, head = files(), ra.head()
    ok = ra.sync().ok if how == "sync" else ra.pull()[0]
    assert not ok and not ra.in_conflict() and ra.head() == head and not ra.is_dirty()
    now = files()
    if crlf != "false":                                 # git's own conversion of a checkout
        now, here = ({k: v.replace(b"\r\n", b"\n") for k, v in d.items()} for d in (now, here))
    assert now == here


# -- History > Pull --------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
def test_pull_merges_again_what_was_written_since_the_commit(pair, monkeypatch, kind):
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    _write(b, "from_b.txt", "b\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
    real, done = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "fetch" and not done:
            done.append(1)
            _write(a, "source_names.json", "{}\n")          # not in the way
            _write(a, "from_b.txt", "written here\n")       # in the way, both new
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    ra.commit("Before pull")
    ok, msg = ra.pull()                                      # a caller that commits nothing
    assert not ok and "would be overwritten" in msg and not ra.in_conflict()
    done.clear()
    os.remove(a / "from_b.txt")
    ok, msg = ra.pull(recommit="Before pull", author=("Ada", "ada@example.com"))
    # both sides added the file: a real conflict, reported as ever and undone
    assert not ok and "both edit from_b.txt" in msg, msg
    assert _read(a, "from_b.txt") == "written here\n" and not ra.in_conflict()


@pytest.mark.parametrize("kind", ["fast-forward", "real merge"])
def test_pull_succeeds_after_a_write_in_the_middle(pair, monkeypatch, kind):
    a, ra, b, rb = pair
    _write(b, "notes.txt", "base\ntheirs\n")
    assert rb.sync().ok
    if kind == "real merge":
        _write(a, "other.txt", "changed here\n")
    real, done = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "fetch" and not done:
            done.append(1)
            _write(a, "notes.txt", "base\ntheirs\n")        # the same edit, made here too
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    ra.commit("Before pull")
    ok, msg = ra.pull(recommit="Before pull", author=("Ada", "ada@example.com"))
    assert ok and not ra.in_conflict() and not ra.is_dirty(), msg
    assert "stopped before committing" not in msg
    assert "ferroDAC-Version:" in _out(a, "log", "-1", "--format=%B")
    assert "Ada" in _out(a, "log", "--format=%an %s")


def test_pull_says_when_the_folder_keeps_changing(pair, monkeypatch):
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    real, done = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "fetch" and not done:
            done.append(1)
            _write(a, LAYOUT, "mine 0\n")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    _hook(ra, monkeypatch, before=lambda n: _write(a, LAYOUT, f"mine {n}\n"))
    ok, msg = ra.pull(recommit="Before pull")
    assert not ok and msg == f"Not pulled: {LAYOUT} is still being written here."
    assert _read(a, LAYOUT) == "mine 3\n" and not ra.in_conflict()


@pytest.mark.parametrize("how", ["pull", "first sync"])
def test_a_merge_that_is_stopped_leaves_no_lock_behind(pair, tmp_path, monkeypatch, how):
    """Its time is up: the killed git leaves its index.lock, and then neither the undo nor
    a commit works for the 15 minutes until such a lock counts as stale."""
    from ferrodac.core.projectgit import ProjectRepo
    a, ra, b, rb = pair
    _write(b, LAYOUT, "theirs\n")
    assert rb.sync().ok
    if how == "first sync":
        a = tmp_path / "c"
        ra = ProjectRepo(str(a))
        ra.set_remote(str(tmp_path / "hub.git"))
    lock = a / ".git" / "index.lock"

    def stopped(_n):
        lock.write_text("")
        raise subprocess.TimeoutExpired("git", 120)
    _hook(ra, monkeypatch, before=stopped)
    ok, msg = ra.pull() if how == "pull" else (lambda r: (r.ok, r.message))(ra.sync())
    assert not ok and "timed out after 120 s" in msg and not lock.exists(), msg
    monkeypatch.undo()
    assert ra.sync().ok and _read(a, LAYOUT) == "theirs\n"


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
