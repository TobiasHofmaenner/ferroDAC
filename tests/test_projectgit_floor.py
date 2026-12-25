"""The backup floor in ProjectRepo (DESIGN §8.2; R0 items 13 and 15 plus the
commit trailers): the first sync of a clone by this version backs it up first (tag
+ verified bundle + the files git does not hold, a watermark in .git/ferrodac/), also
where 1.4.1 took its own, a failed backup stops the sync with the reason, every sync
removes a newer version's .git/info/attributes block, and every commit the app makes
carries the version and bench trailers. Going back with a backup gives the project as
it was. Qt-free, offline (a bare repo stands in for the hub's)."""

import glob
import json
import os
import subprocess

import pytest


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


@pytest.fixture
def bench(monkeypatch):
    """A known version and host name for the trailers."""
    import socket

    import ferrodac
    monkeypatch.setattr(ferrodac, "__version__", "1.4.1+test")
    monkeypatch.setattr(socket, "gethostname", lambda: "bench-7")
    return "1.4.1+test", "ferrodac@bench-7"


def _git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=check).stdout.strip()


def _bare(tmp_path, name="hub.git"):
    bare = tmp_path / name
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _write(folder, rel, text):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _published(tmp_path, bare, files):
    """Another machine's clone that published `files` to `bare`."""
    from ferrodac.core.projectgit import ProjectRepo
    d = tmp_path / "other"
    d.mkdir()
    for rel, text in files.items():
        _write(d, rel, text)
    r = ProjectRepo(str(d))
    assert r.commit("from the other bench")
    r.set_remote(str(bare))
    assert r.sync().ok
    return d, r


def _trailers(cwd, rev="HEAD"):
    """{key: value} of `rev`'s trailers, as `git interpret-trailers` parses them."""
    msg = _git(cwd, "log", "-1", "--format=%B", rev)
    out = subprocess.run(["git", "interpret-trailers", "--parse"], input=msg,
                         capture_output=True, text=True, check=True).stdout
    return dict(ln.split(": ", 1) for ln in out.splitlines() if ": " in ln)


# -- commit trailers -------------------------------------------------------------

def test_with_trailers_appends_a_parsable_trailer_block(bench):
    from ferrodac.core.projectgit import with_trailers
    msg = with_trailers("Recorded run 7 (12:03-12:45)\n")
    assert msg == ("Recorded run 7 (12:03-12:45)\n\n"
                   "ferroDAC-Version: 1.4.1+test\nBench: ferrodac@bench-7")
    assert with_trailers("").startswith("checkpoint\n\n")


def test_every_commit_and_merge_commit_carries_the_trailers(tmp_path, git_isolated,
                                                            bench):
    from ferrodac.core.projectgit import ProjectRepo
    version, bench_id = bench
    want = {"ferroDAC-Version": version, "Bench": bench_id}
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n',
                                            "notes.txt": "base\n"})
    assert _trailers(other) == want                       # commit()
    assert _git(other, "log", "-1", "--format=%s") == "from the other bench"
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    # a clean merge in a sync: both sides changed different files
    _write(other, "b.txt", "b\n")
    assert ro.sync().ok
    _write(a, "a.txt", "a\n")
    res = ra.sync()
    assert res.ok and res.pushed, res
    assert len(_git(a, "log", "-1", "--format=%P").split()) == 2   # a merge commit
    assert _trailers(a) == want
    assert _git(a, "log", "-1", "--format=%s").startswith("Merge branch 'main' of ")
    assert _trailers(a, "HEAD^1") == want                 # the sync's own commit
    # a merge whose conflict the sync resolved (keep ours on the record file)
    _write(other, "project.json", '{"v": 2, "by": "other"}\n')
    assert ro.sync().ok
    _write(a, "project.json", '{"v": 2, "by": "a"}\n')
    res = ra.sync()
    assert res.ok and "kept this copy of project.json" in res.message, res
    assert len(_git(a, "log", "-1", "--format=%P").split()) == 2
    assert _trailers(a) == want
    body = _git(a, "log", "-1", "--format=%B")
    assert "Merged (kept this copy of project.json)." in body and "# Conflicts" not in body
    assert _git(a, "log", "-1", "--format=%(trailers:key=Bench,valueonly)") == bench_id
    # the History dialog's pull: its merge commit too
    _write(other, "c.txt", "c\n")
    assert ro.sync().ok
    _write(a, "d.txt", "d\n")
    assert ra.commit("Checkpoint")
    ok, msg = ra.pull()
    assert ok, msg
    assert len(_git(a, "log", "-1", "--format=%P").split()) == 2
    assert _trailers(a) == want
    assert not ra.in_conflict() and (a / "c.txt").exists()
    # the app made the merge commit: git's "--no-commit" status line is not shown,
    # the fetch lines are (as before), and the message says the merge was made
    assert "stopped before committing" not in msg and "Automatic merge" not in msg
    assert msg.startswith("From ") and msg.splitlines()[-1] == "Merged the remote's changes."


def test_a_pull_whose_merge_commit_fails_is_undone(tmp_path, git_isolated, monkeypatch):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"f.txt": "f\n"})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(other, "b.txt", "b\n")
    assert ro.sync().ok
    _write(a, "a.txt", "a\n")
    assert ra.commit("mine")
    head = ra.head()
    real = ra._git

    def no_commit(*args, **kw):
        if args[:1] == ("commit",):
            return subprocess.CompletedProcess(args, 1, "", "error: disk full")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", no_commit)
    ok, msg = ra.pull()
    assert not ok and "disk full" in msg and "Nothing was changed" in msg, msg
    assert ra.head() == head and not ra.in_conflict() and not (a / "b.txt").exists()



def test_a_pull_whose_merge_commit_times_out_is_undone_and_leaves_no_lock(
        tmp_path, git_isolated, monkeypatch):
    """The merge commit gets the 120 s a network op gets (it ran inside `git pull`
    before), and a commit that still times out leaves no index.lock behind: the
    killed git's lock is dropped first, so `merge --abort` works, the clone is not
    left mid-merge and later commits and syncs go on."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"f.txt": "f\n"})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(other, "b.txt", "b\n")
    assert ro.sync().ok
    _write(a, "a.txt", "a\n")
    assert ra.commit("mine")
    head = ra.head()
    real = ra._git
    timeouts = []

    def slow_commit(*args, **kw):
        if args[:1] == ("commit",):
            timeouts.append(kw.get("timeout"))
            (a / ".git" / "index.lock").write_text("")     # what a killed git leaves
            raise subprocess.TimeoutExpired(["git", "commit"], kw.get("timeout") or 30)
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", slow_commit)
    ok, msg = ra.pull()
    assert timeouts == [120]
    assert not ok and "timed out" in msg and "Nothing was changed" in msg, msg
    assert not (a / ".git" / "index.lock").exists()
    assert not ra.in_conflict() and ra.head() == head and not (a / "b.txt").exists()
    monkeypatch.setattr(ra, "_git", real)
    _write(a, "later.txt", "later\n")
    assert ra.commit("later") and ra.sync().ok

# -- F1: the first-sync backup -------------------------------------------------------

def _bundles(backup_dir):
    return sorted(glob.glob(os.path.join(str(backup_dir), "*.bundle")))


def test_first_sync_of_a_folder_without_git_backs_it_up_once(tmp_path, git_isolated,
                                                             bench, caplog):
    """A bench folder that never had git (#53's MinGit turns its sync on): the first
    sync commits what is there (the residue), tags it, bundles every ref into the
    backup folder and verifies the bundle before anything is fetched; the bundle
    restores that state. The second sync takes no second backup."""
    import logging

    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n', "README.md": "# team\n"})
    folder = tmp_path / "bench"
    folder.mkdir()
    _write(folder, "project.json", '{"v": 0}\n')
    _write(folder, "README.md", "# my own notes\n")
    _write(folder, "reports/run_1/data.csv", "t,v\n1,2\n")
    repo = ProjectRepo(str(folder))
    repo.set_remote(str(bare), allow_local=True)          # what the sync service does
    backup_dir = tmp_path / "data" / "pre-1.5.0"
    caplog.set_level(logging.INFO, logger="ferrodac.core.projectgit")
    res = repo.sync(backup_dir=str(backup_dir), backup_name="p1")
    assert res.ok, res
    assert res.backup.startswith("backed up before this version's first sync: ")
    assert "4 files not committed before went into one commit first" in res.backup
    [bundle] = _bundles(backup_dir)
    assert os.path.basename(bundle).startswith("p1-") and bundle in res.backup
    assert subprocess.run(["git", "-C", str(folder), "bundle", "verify", bundle],
                          capture_output=True).returncode == 0
    # the watermark: in .git/ferrodac/ (never tracked), with the residue
    state = json.loads((folder / ".git" / "ferrodac" / "backup.json").read_text())
    note = state["pre-1.5.0"]
    assert note["bundle"] == bundle and note["release"] == "1.5.0"
    assert note["version"] == "1.4.1+test"
    assert sorted(note["residue"]["files"]) == ["A\t.gitignore", "A\tREADME.md",
                                              "A\tproject.json",
                                              "A\treports/run_1/data.csv"]
    assert "reports/run_1/data.csv" in caplog.text and "first sync of" in caplog.text
    # the tag marks the residue commit; it stays local
    tag = note["tag"]
    assert tag.startswith("ferrodac-pre-1.5.0-")
    assert _git(folder, "rev-parse", f"{tag}^{{commit}}") == note["head"] \
        == note["residue"]["commit"]
    assert _git(bare, "tag", "--list") == ""
    assert "ferrodac" not in _git(folder, "ls-files")
    # restore: a clone of the bundle is the folder as it was before the merge
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", bundle, str(restored)], check=True,
                   capture_output=True)
    assert _git(restored, "rev-parse", "HEAD") == note["head"]
    assert (restored / "README.md").read_text() == "# my own notes\n"
    assert (restored / "reports/run_1/data.csv").read_text() == "t,v\n1,2\n"
    assert tag in _git(restored, "tag", "--list")
    # once per clone
    _write(folder, "notes.txt", "later\n")
    again = repo.sync(backup_dir=str(backup_dir), backup_name="p1")
    assert again.ok and again.backup == "" and _bundles(backup_dir) == [bundle], again


def test_first_sync_of_a_dirty_clone_backs_up_its_residue_commit(tmp_path,
                                                                git_isolated):
    """A hub copy a 1.4.0 bench left dirty (11 of 11 on the dev machine): the residue
    commit is the sync's commit of pending work, and the backup holds it."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, _ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(a, "project.json", '{"v": 1, "re-applied": true}\n')   # never committed
    before = ra.head()
    res = ra.sync(backup_dir=str(tmp_path / "bk"), backup_name="p2")
    assert res.ok and res.pushed, res
    note = ra.backup()
    assert note["residue"]["files"] == ["M\tproject.json"] and note["residue"]["count"] == 1
    assert _git(a, "rev-parse", f"{note['residue']['commit']}^") == before
    assert "1 file not committed before" in res.backup
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", note["bundle"], str(restored)], check=True,
                   capture_output=True)
    assert "re-applied" in (restored / "project.json").read_text()


def test_a_clean_clone_is_backed_up_without_a_residue(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    res = ra.sync(backup_dir=str(tmp_path / "bk"), backup_name="p3")
    assert res.ok and res.backup.endswith(".bundle."), res
    note = ra.backup()
    assert "residue" not in note and note["head"] == ra.head() and os.path.isfile(note["bundle"])


def test_without_a_backup_dir_a_sync_takes_no_backup(tmp_path, git_isolated):
    """The History dialog's and older callers' path: nothing changes for them."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    res = ra.sync()
    assert res.ok and res.backup == "" and ra.backup() == {}
    assert not (a / ".git" / "ferrodac").exists()


def test_a_failed_backup_stops_the_sync_and_the_next_sync_retries(tmp_path,
                                                                  git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(other, "theirs.txt", "new on the hub\n")
    assert ro.sync().ok
    hub_head = _git(bare, "rev-parse", "main")
    _write(a, "mine.txt", "mine\n")
    blocker = tmp_path / "data"
    blocker.write_text("a file where the backup folder should be\n")
    res = ra.sync(backup_dir=str(blocker / "pre-1.5.0"), backup_name="p4")
    assert not res.ok and not res.pushed and res.pulled == [], res
    assert res.message.startswith("Not synced: the backup before this version's first "
                                  "sync failed: cannot create "), res.message
    assert "nothing was fetched or pushed" in res.message
    assert not (a / "theirs.txt").exists()                # nothing merged
    assert _git(bare, "rev-parse", "main") == hub_head    # nothing published
    assert ra.backup() == {} and _git(a, "tag", "--list") == ""
    # a bundle git cannot write: no tag and no partial bundle stay behind
    blocker.unlink()
    real = ra._git

    def bad_bundle(*args, **kw):
        if args[:2] == ("bundle", "create"):
            if args[2] != "-":                            # (that is stdout)
                open(args[2], "wb").close()               # a partial file
            return subprocess.CompletedProcess(args, 128, "", "fatal: write error")
        return real(*args, **kw)
    ra._git = bad_bundle
    res = ra.sync(backup_dir=str(blocker / "pre-1.5.0"), backup_name="p4")
    assert not res.ok and "fatal: write error" in res.message, res
    assert _bundles(blocker / "pre-1.5.0") == [] and _git(a, "tag", "--list") == ""
    assert ra.backup() == {} and not (a / "theirs.txt").exists()
    # a bundle that does not verify is not a backup either
    def bad_verify(*args, **kw):
        if args[:2] == ("bundle", "verify"):
            return subprocess.CompletedProcess(args, 1, "", "error: bad bundle")
        return real(*args, **kw)
    ra._git = bad_verify
    res = ra.sync(backup_dir=str(blocker / "pre-1.5.0"), backup_name="p4")
    assert not res.ok and "does not verify" in res.message, res
    assert _bundles(blocker / "pre-1.5.0") == [] and ra.backup() == {}
    # the next sync takes the backup and goes on
    ra._git = real
    res = ra.sync(backup_dir=str(blocker / "pre-1.5.0"), backup_name="p4")
    assert res.ok and res.pushed and res.backup, res
    assert (a / "theirs.txt").exists() and len(_bundles(blocker / "pre-1.5.0")) == 1
    assert ra.backup()["residue"]["files"] == ["A\tmine.txt"]   # the 1st attempt's
    assert "1 file not committed before" in res.backup
    state = json.loads((a / ".git" / "ferrodac" / "backup.json").read_text())
    assert set(state) == {"pre-1.5.0"}


def test_an_empty_folder_needs_no_backup(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    folder = tmp_path / "empty"
    repo = ProjectRepo(str(folder))
    repo.set_remote(str(bare), allow_local=True)
    res = repo.sync(backup_dir=str(tmp_path / "bk"), backup_name="p5")
    assert res.ok and res.backup == "" and (folder / "project.json").exists(), res
    assert repo.backup()["head"] == "" and not (tmp_path / "bk").exists()



def test_the_residue_is_listed_whatever_the_users_log_config(tmp_path, git_isolated):
    """`log.showRoot=false` makes porcelain `git show` print nothing for a root
    commit, which the residue commit of a folder without .git is: the residue list
    comes from plumbing that ignores log.* config."""
    from ferrodac.core.projectgit import ProjectRepo
    git_isolated.write_text("[log]\n\tshowRoot = false\n")
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    folder = tmp_path / "bench"
    folder.mkdir()
    _write(folder, "mine.txt", "mine\n")
    _write(folder, "sub dir/ü.txt", "x\n")
    repo = ProjectRepo(str(folder))
    repo.set_remote(str(bare), allow_local=True)
    res = repo.sync(backup_dir=str(tmp_path / "bk"), backup_name="p7")
    assert res.ok, res
    assert sorted(repo.backup()["residue"]["files"]) == [
        "A\t.gitignore", "A\tmine.txt", "A\tsub dir/ü.txt"]
    assert "3 files not committed before" in res.backup


@pytest.mark.parametrize("step", ["create", "verify"])
def test_a_backup_that_times_out_says_so_and_leaves_nothing(tmp_path, git_isolated,
                                                            step):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    real = ra._git

    def slow(*args, **kw):
        if args[:2] == ("bundle", step):
            if step == "create":
                open(args[2], "wb").close()               # a partial bundle
                open(args[2] + ".lock", "wb").close()
            raise subprocess.TimeoutExpired(["git", *args], kw.get("timeout") or 30)
        return real(*args, **kw)
    ra._git = slow
    bk = tmp_path / "bk"
    res = ra.sync(backup_dir=str(bk), backup_name="p8")
    assert not res.ok, res
    assert res.message.startswith("Not synced: the backup before this version's "
                                  "first sync failed: git timed out "), res.message
    assert os.listdir(bk) == [] and _git(a, "tag", "--list") == ""
    assert ra.backup() == {}


def test_a_retry_keeps_the_first_attempts_residue(tmp_path, git_isolated):
    """The residue is what the first sync by this version found uncommitted. A retry
    after a failed backup that commits more pending work (this version's own) logs
    that commit, but the watermark keeps the first attempt's list."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(a, "left-by-1.4.0.txt", "residue\n")
    blocker = tmp_path / "data"
    blocker.write_text("not a folder\n")
    assert not ra.sync(backup_dir=str(blocker / "bk"), backup_name="p9").ok
    first = ra._backup_state()["pre-1.5.0 residue"]
    assert first["files"] == ["A\tleft-by-1.4.0.txt"]
    blocker.unlink()
    _write(a, "new-in-1.4.1.txt", "mine\n")
    res = ra.sync(backup_dir=str(blocker / "bk"), backup_name="p9")
    assert res.ok and res.backup, res
    assert ra.backup()["residue"] == first
    assert "1 file not committed before" in res.backup


def test_every_corrupt_watermark_is_set_aside_under_its_own_name(tmp_path,
                                                                git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    a = tmp_path / "a"
    ra = ProjectRepo(str(a))
    ra.init()
    state = a / ".git" / "ferrodac" / "backup.json"
    state.parent.mkdir()
    kept = []
    for bad in ("{not json", "[1, 2]", "{also not json"):
        state.write_text(bad)
        ra._update_backup_state(x=1)
        assert json.loads(state.read_text()) == {"x": 1}
        kept.append(bad)
        aside = sorted(state.parent.glob("backup.json.corrupt*"))
        assert sorted(p.read_text() for p in aside) == sorted(kept)


def test_a_backup_that_would_eat_the_stores_free_space_floor_blocks_the_sync(
        tmp_path, git_isolated, monkeypatch):
    """The bundles go to the data root, the disk of store.zarr: a backup that would
    leave less free than the store writer's floor is not taken (the writer would
    pause and lose measurement data), and the sync waits with the reason."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    _write(other, "theirs.txt", "t\n")
    assert ro.sync().ok
    floor = 2_000_000_000
    monkeypatch.setattr(projectgit, "_free_bytes", lambda path: floor + 10)
    bk = tmp_path / "bk"
    res = ra.sync(backup_dir=str(bk), backup_name="p10", backup_keep_free=floor)
    assert not res.ok, res
    assert res.message.startswith("Not synced: the backup before this version's "
                                  "first sync failed: not enough free space"), res
    assert _bundles(bk) == [] and _git(a, "tag", "--list") == ""
    assert ra.backup() == {} and not (a / "theirs.txt").exists()
    monkeypatch.setattr(projectgit, "_free_bytes", lambda path: floor + 10**9)
    res = ra.sync(backup_dir=str(bk), backup_name="p10", backup_keep_free=floor)
    assert res.ok and res.backup and len(_bundles(bk)) == 1, res

# -- the backup of 1.5.0: beside 1.4.1's, with the files git does not hold -------------

def _tree(folder, *without):
    """{path: bytes} of a project folder, its .git and the paths ``without`` left out."""
    return {rel: p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()
            and (rel := p.relative_to(folder).as_posix()) not in without
            and not rel.startswith(".git/")}


def _bench_and_colleague(tmp_path, files):
    """A bench's clone "a" of a project the colleague published, and the colleague's."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, files)
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    return a, ProjectRepo(str(a)), other, ro


def test_a_clone_that_141_backed_up_gets_a_backup_of_this_release_too(
        tmp_path, git_isolated, monkeypatch):
    """1.5.0 merges what 1.4.x replaced, so the 1.4.1 backup does not count for it. What
    1.4.1 left (its entry, a retry's note, tag and bundle) stays as it is: a 1.4.x that
    opens the clone again finds its watermark and takes no second backup. And the
    release after this one does not back everything up again."""
    import ferrodac
    a, ra, other, ro = _bench_and_colleague(tmp_path, {"project.json": '{"v": 1}\n'})
    head = ra.head()
    old = tmp_path / "pre-1.4.1" / "p1-20261216T101010Z.bundle"
    old.parent.mkdir()
    old.write_bytes(b"1.4.1's bundle\n")
    _git(a, "tag", "ferrodac-pre-1.4.1-20261216T101010Z")
    f1 = {"release": "1.4.1", "version": "1.4.6", "at": "2026-12-16T10:10:10Z",
          "head": head, "tag": "ferrodac-pre-1.4.1-20261216T101010Z", "bundle": str(old)}
    state = a / ".git" / "ferrodac" / "backup.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"f1": f1, "f1_residue": {"commit": "x"}}))
    assert ra.backup_due()
    bk = tmp_path / "pre-1.5.0"
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert res.ok and res.backup and len(_bundles(bk)) == 1, res
    data = json.loads(state.read_text())
    assert data.pop("pre-1.5.0")["release"] == "1.5.0"
    assert data == {"f1": f1, "f1_residue": {"commit": "x"}}
    assert old.read_bytes() == b"1.4.1's bundle\n"
    tags = _git(a, "tag", "--list").split()
    assert len(tags) == 2 and _git(a, "rev-parse", f1["tag"]) == head
    monkeypatch.setattr(ferrodac, "__version__", "1.5.1")
    assert not ra.backup_due()
    assert ra.sync(backup_dir=str(bk), backup_name="p1").backup == ""
    assert len(_bundles(bk)) == 1 and _git(a, "tag", "--list").split() == tags


def test_the_files_git_does_not_hold_are_copied_beside_the_bundle(tmp_path, git_isolated):
    a, ra, _other, _ro = _bench_and_colleague(tmp_path, {"project.json": '{"v": 1}\n'})
    _write(a, "working.json", '{"layout": {}}')
    _write(a, "procedures/local.json", '{"enabled": {"leak": true}}')
    _write(a, "procedures/local.json.corrupt-1", "not one of the two")
    bk = tmp_path / "bk"
    assert ra.sync(backup_dir=str(bk), backup_name="Bake-out: cell 3-p1").ok
    [bundle] = _bundles(bk)
    copies = bk / os.path.basename(bundle).removesuffix(".bundle")
    assert copies.name.startswith("Bake-out-cell-3-p1-")      # whose they are
    assert _tree(copies) == {"working.json": b'{"layout": {}}',
                             "procedures/local.json": b'{"enabled": {"leak": true}}'}
    note = ra.backup()
    assert note["copies"] == str(copies)
    assert note["copied"] == ["working.json", "procedures/local.json"]


def test_a_copy_that_fails_leaves_nothing_and_stops_the_sync(tmp_path, git_isolated,
                                                              monkeypatch):
    from ferrodac.core import projectgit
    a, ra, other, ro = _bench_and_colleague(tmp_path, {"project.json": '{"v": 1}\n'})
    _write(other, "theirs.txt", "t\n")
    assert ro.sync().ok
    _write(a, "working.json", "{}")
    _write(a, "procedures/local.json", "{}")
    real = projectgit.shutil.copyfile

    def refused(src, dst):
        if src.endswith("local.json"):
            raise PermissionError(13, "used by another program")
        return real(src, dst)
    monkeypatch.setattr(projectgit.shutil, "copyfile", refused)
    bk = tmp_path / "bk"
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert not res.ok and "cannot copy procedures/local.json" in res.message, res
    assert os.listdir(bk) == [] and _git(a, "tag", "--list") == ""
    assert ra.backup_due() and not (a / "theirs.txt").exists()
    monkeypatch.setattr(projectgit.shutil, "copyfile", real)
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert res.ok and res.backup and (a / "theirs.txt").exists(), res


def test_the_backup_can_be_taken_without_a_sync(tmp_path, git_isolated, monkeypatch):
    """A hub record is merged into the files before any sync ran: whoever does that asks
    ``backup_due`` (on the GUI thread, so without git) and calls ``back_up`` first."""
    from ferrodac.core.projectgit import ProjectRepo
    bk = tmp_path / "bk"
    assert not ProjectRepo(str(tmp_path / "not there")).backup_due()
    assert ProjectRepo(str(tmp_path / "not there")).back_up(str(bk)) == (True, "")
    assert not (tmp_path / "not there").exists()
    (tmp_path / "empty").mkdir()
    assert ProjectRepo(str(tmp_path / "empty")).back_up(str(bk)) == (True, "")
    assert os.listdir(tmp_path / "empty") == []

    folder = tmp_path / "hub copy"                 # what records made: never a git folder
    _write(folder, "project.json", '{"v": 1}\n')
    repo = ProjectRepo(str(folder))
    with monkeypatch.context() as m:
        m.setattr(repo, "_git", None)
        assert repo.backup_due()
    ok, line = repo.back_up(str(bk), "p1", author=("Ada", "ada@example.com"))
    assert ok and line.startswith("backed up before this version's first sync: "), line
    [bundle] = _bundles(bk)
    assert _git(folder, "show", "HEAD:project.json") == '{"v": 1}'
    assert _git(folder, "log", "-1", "--format=%an %s") == "Ada Before ferroDAC 1.5.0"
    with monkeypatch.context() as m:
        m.setattr(repo, "_git", None)
        assert not repo.backup_due()
        assert repo.back_up(str(bk), "p1") == (True, "")
    assert _bundles(bk) == [bundle]


def test_the_backup_says_why_it_cannot_be_taken_and_never_raises(tmp_path, git_isolated,
                                                                 monkeypatch):
    from ferrodac.core.projectgit import GIT_MISSING
    a, ra, other, ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    _write(other, "f.txt", "theirs\n")
    assert ro.sync().ok
    _write(a, "f.txt", "mine\n")
    assert ra.commit("mine")
    _git(a, "fetch", "-q", "origin")
    _git(a, "merge", "origin/main", check=False)          # stopped on the conflict
    assert ra.back_up(str(tmp_path / "bk")) == (
        False, "unresolved merge — resolve it with git first")
    _git(a, "merge", "--abort")

    def gone(*args, **kw):
        raise FileNotFoundError(2, "git")
    with monkeypatch.context() as m:
        m.setattr(ra, "_git", gone)
        assert ra.back_up(str(tmp_path / "bk")) == (False, GIT_MISSING)
    assert ra.backup_due() and not (tmp_path / "bk").exists()


def test_no_backup_without_what_git_could_not_look_for(tmp_path, git_isolated,
                                                       monkeypatch):
    """A folder git does not answer for in time (a slow network drive) is not one without
    pending work: a backup taken then would lack it, and count for ever."""
    a, ra, _other, _ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    _write(a, "f.txt", "never committed\n")
    bk, real = tmp_path / "bk", ra._git

    def slow(*args, **kw):
        if "status" in args:
            raise subprocess.TimeoutExpired("git status", 30)
        return real(*args, **kw)
    with monkeypatch.context() as m:
        m.setattr(ra, "_git", slow)
        assert ra.back_up(str(bk)) == (False, "git timed out during the backup.")
    assert ra.backup_due() and not bk.exists()
    assert ra.back_up(str(bk))[0]
    assert _git(a, "show", f"{ra.backup()['tag']}:f.txt") == "never committed"


def test_the_backup_is_on_the_disk_before_it_counts(tmp_path, git_isolated, monkeypatch):
    """The PC may crash right after: then what says that there is a backup must not have
    outlived the backup, which was still in the system's cache. And backup.json itself is
    flushed before it takes the old one's place: 1.4.1's entry is in there, too."""
    from ferrodac.core import projectgit
    a, ra, _other, _ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    _write(a, "working.json", "{}")
    flushed, real, fsync, replace = [], projectgit._on_disk, os.fsync, os.replace
    done = []

    def note_flush(fd):
        fsync(fd)
        done.append("flushed")

    def note_replace(src, dst):
        replace(src, dst)
        done.append(os.path.basename(dst))
    monkeypatch.setattr(projectgit.os, "fsync", note_flush)
    monkeypatch.setattr(projectgit.os, "replace", note_replace)

    def on_disk(path):
        real(path)
        assert ra.backup_due()
        flushed.append(path)
    monkeypatch.setattr(projectgit, "_on_disk", on_disk)
    assert ra.back_up(str(tmp_path / "bk"))[0]
    note = ra.backup()
    assert sorted(flushed) == sorted([
        note["bundle"], os.path.join(note["copies"], "working.json")])
    assert done[-4:] == ["flushed", "flushed", "flushed", "backup.json"]


def test_a_backup_that_damage_prevents_says_who_can_help(tmp_path, git_isolated):
    """An object that a crash left empty stops every try from now on, though 1.4.6 went on
    with it: git's words about an object file alone help nobody."""
    a, ra, other, ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    _write(a, "f.txt", "2\n")
    assert ra.commit("second") and ra.sync().ok
    _write(other, "theirs.txt", "t\n")
    assert ro.sync().ok
    sha = _git(a, "rev-parse", "HEAD~1:f.txt")
    lost = a / ".git" / "objects" / sha[:2] / sha[2:]
    if not lost.exists():                                 # (git cloned it in a pack)
        pack = next((a / ".git" / "objects" / "pack").glob("*.pack"))
        data = pack.read_bytes()
        for f in pack.parent.iterdir():
            f.chmod(0o644)
            f.unlink()
        subprocess.run(["git", "-C", str(a), "unpack-objects", "-q"], input=data, check=True)
    lost.chmod(0o644)
    lost.write_bytes(b"")
    bk = tmp_path / "bk"
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert not res.ok and not (a / "theirs.txt").exists(), res
    assert "failed: git could not write " in res.message and "is empty" in res.message
    assert res.message.endswith(
        "; nothing was fetched or pushed. Part of the project's history is damaged on this "
        f"PC. Ask somebody who knows git to repair it: git fsck in {a} lists what is "
        "damaged."), res.message
    # where the commit before the backup fails already
    (a / ".git" / "refs" / "heads" / "main").write_bytes(b"\0" * 41)
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert not res.ok and "'refs/heads/main'" in res.message, res
    assert ". Part of the project's history is damaged on this PC. " in res.message
    assert ra.backup_due() and os.listdir(bk) == []


def test_a_backup_that_fails_for_another_reason_blames_no_history(tmp_path, git_isolated,
                                                                 monkeypatch):
    a, ra, _other, _ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    real = ra._git

    def full(*args, **kw):
        if args[:2] == ("bundle", "create") and args[2] != "-":
            return subprocess.CompletedProcess(args, 128, "", "fatal: No space left on device")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", full)
    ok, line = ra.back_up(str(tmp_path / "bk"), "p1")
    assert not ok and line.endswith("(fatal: No space left on device); nothing was fetched "
                                    "or pushed."), line


def test_a_damaged_index_is_reported_in_gits_words(tmp_path, git_isolated):
    a, ra, _other, _ro = _bench_and_colleague(tmp_path, {"f.txt": "1\n"})
    (a / ".git" / "index").write_bytes(b"\0" * 300)
    res = ra.sync(backup_dir=str(tmp_path / "bk"), backup_name="p1")
    assert not res.ok and res.message.startswith("Not synced: the backup failed: "), res
    assert res.message.endswith("fatal: index file corrupt"), res.message


def test_the_line_says_when_the_bundle_alone_is_not_enough(tmp_path, git_isolated):
    """A folder somebody made with ``git clone --depth 1``: git writes and verifies the
    bundle, but nobody can clone it."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"f.txt": "1\n"})
    _write(other, "f.txt", "2\n")
    assert ro.sync().ok
    a = tmp_path / "a"
    subprocess.run(["git", "clone", "-q", "--depth", "1", bare.as_uri(), str(a)], check=True)
    ra = ProjectRepo(str(a))
    ok, line = ra.back_up(str(tmp_path / "bk"), "p1")
    assert ok and line.endswith("(a shallow clone), so the bundle is of use only in this "
                                "folder."), line
    assert subprocess.run(["git", "clone", "-q", ra.backup()["bundle"], str(tmp_path / "c")],
                          capture_output=True).returncode != 0
    assert "shallow" not in ro.back_up(str(tmp_path / "bk"), "p2")[1]


def test_going_back_gives_the_project_as_it_was(tmp_path, git_isolated):
    """DESIGN §8.2, "How to go back": the state before 1.5.0's first sync, uncommitted work
    and the files git does not hold included, from the bundle alone and in the folder
    itself; and there the next sync publishes it instead of undoing it."""
    import shutil
    clip = b"\x00clip"
    a, ra, other, ro = _bench_and_colleague(tmp_path, {
        "project.json": '{"v": 1}\n', "layouts/Main.json": '{"panels": []}',
        "docs/notes.md": "# Notes\n", "docs/old.md": "old\n", "README.md": "# P\n"})
    # the bench as 1.4.6 left it: changed, new, deleted and ignored files
    _write(a, "layouts/Main.json", '{"panels": [1]}')
    _write(a, "docs/Prüfbericht.md", "mine, never committed\n")
    (a / "docs/old.md").unlink()
    _write(a, "working.json", '{"mine": 1}')
    _write(a, "procedures/local.json", '{"enabled": {}}')
    (a / "media").mkdir()
    (a / "media" / "run.mp4").write_bytes(clip)
    before = _tree(a)
    # a colleague's work arrives, and 1.5.0 goes on writing
    _write(other, "docs/notes.md", "# Theirs\n")
    _write(other, "docs/new.md", "new\n")
    assert ro.sync().ok
    bk = tmp_path / "bk"
    res = ra.sync(backup_dir=str(bk), backup_name="p1")
    assert res.ok and res.backup and "docs/new.md" in res.pulled, res
    _write(a, "layouts/Main.json", '{"panels": [1, 2], "_conflicts": []}')
    _write(a, "working.json", '{"format": "1.5.0"}')
    _write(a, "procedures/local.json", '{"format": "1.5.0"}')
    assert ra.sync(backup_dir=str(bk)).ok and _tree(a) != before
    note = ra.backup()

    # the folder is lost: the bundle, and the copies laid over it (no video clips)
    new = tmp_path / "new"
    subprocess.run(["git", "clone", "-q", note["bundle"], str(new)], check=True,
                   capture_output=True)
    shutil.copytree(note["copies"], new, dirs_exist_ok=True)
    assert _tree(new) == {k: v for k, v in before.items() if k != "media/run.mp4"}

    # the folder is there: its files as they were, the clip untouched, and what nobody
    # had committed yet in the history
    _write(a, "docs/notes.md", "# Since then\n")
    _write(a, "docs/idea.md", "since then\n")
    assert _git(a, "tag", "-l", "ferrodac-pre-1.5.0-*") == note["tag"]
    _git(a, "add", "-A")
    _git(a, "commit", "-m", "Before going back")
    _git(a, "restore", f"--source={note['tag']}", "--staged", "--worktree", ":/")
    shutil.copytree(note["copies"], a, dirs_exist_ok=True)
    assert _tree(a) == before and _git(a, "show", "HEAD:docs/idea.md") == "since then"
    res = ra.sync(backup_dir=str(bk))
    assert res.ok and res.pushed and not res.backup and _tree(a) == before, res
    assert ro.sync().ok                                    # … and so it is for everybody
    assert _tree(other) == {k: v for k, v in before.items() if k not in (
        "media/run.mp4", "working.json", "procedures/local.json")}


# -- item 15: a newer version's .git/info/attributes block ----------------------------

_BLOCK = b"# ferrodac begin\n*.json merge=ferrodac\nlayouts/*.json -merge\n# ferrodac end\n"


@pytest.mark.parametrize("before, after", [
    (b"*.png binary\n" + _BLOCK + b"*.csv text eol=lf\n",
     b"*.png binary\n*.csv text eol=lf\n"),
    (b"*.png binary\r\n" + _BLOCK.replace(b"\n", b"\r\n") + b"# mine\r\n*.csv -diff",
     b"*.png binary\r\n# mine\r\n*.csv -diff"),          # CRLF, no final newline kept
    (_BLOCK + b"x -text\n" + _BLOCK, b"x -text\n"),      # every block
    (b"a -diff\n# ferrodac begin\nb -merge\n", None),    # no end marker: not a block
    (b"a -diff\n", None),
], ids=["lf", "crlf", "two-blocks", "unterminated", "no-block"])
def test_without_attributes_block_keeps_every_other_byte(before, after):
    from ferrodac.core.projectgit import without_attributes_block
    assert without_attributes_block(before) == after


def test_sync_and_pull_remove_the_block_and_keep_the_rest(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    attrs = a / ".git" / "info" / "attributes"
    attrs.parent.mkdir(exist_ok=True)
    mine = b"# my own rules\r\n*.png binary\r\n"
    attrs.write_bytes(mine + _BLOCK)
    assert ra.sync().ok
    assert attrs.read_bytes() == mine
    attrs.write_bytes(_BLOCK)                             # nothing else: the file goes
    assert ra.pull()[0]
    assert not attrs.exists()
    assert ra.sync().ok and not attrs.exists()            # no file: nothing to do


def test_the_block_no_longer_blocks_a_sync(tmp_path, git_isolated):
    """Why it matters: a rolled-back bench with the newer version's `-merge` rule
    left behind turns every two-sided change into a conflict, and a conflict
    outside the keep-ours files aborts the sync. Without the block, this version's
    ordinary merge goes through."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"data.txt": "1\n2\n3\n4\n5\n6\n"})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    (a / ".git" / "info").mkdir(exist_ok=True)
    (a / ".git" / "info" / "attributes").write_bytes(
        b"# ferrodac begin\n* -merge\n# ferrodac end\n")
    _write(other, "data.txt", "one\n2\n3\n4\n5\n6\n")
    assert ro.sync().ok
    _write(a, "data.txt", "1\n2\n3\n4\n5\nsix\n")
    res = ra.sync()
    assert res.ok, res
    assert (a / "data.txt").read_text() == "one\n2\n3\n4\n5\nsix\n"


@pytest.mark.parametrize("content, kept", [
    ('{"later": {"x": 1}}\n', {"later": {"x": 1}}),       # another step's entry stays
    ("{not json", {}),                                    # unreadable: taken again
], ids=["other-entry", "corrupt"])
def test_the_watermark_file_keeps_other_entries_and_never_loses_a_corrupt_one(
        tmp_path, git_isolated, content, kept):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    state = a / ".git" / "ferrodac" / "backup.json"
    state.parent.mkdir()
    state.write_text(content)
    res = ra.sync(backup_dir=str(tmp_path / "bk"), backup_name="p6")
    assert res.ok and res.backup, res
    data = json.loads(state.read_text())
    assert set(data) == {"pre-1.5.0", *kept} and all(data[k] == v for k, v in kept.items())
    if not kept:
        [aside] = state.parent.glob("backup.json.corrupt*")
        assert aside.read_text() == content


def test_an_unreadable_attributes_file_does_not_block_a_sync(tmp_path, git_isolated):
    """git itself skips an info/attributes it cannot read (with a warning), so no
    newer version's rules are in effect: the sync goes on as it did before."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    other, ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})
    a = tmp_path / "a"
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    ra = ProjectRepo(str(a))
    (a / ".git" / "info").mkdir(exist_ok=True)
    (a / ".git" / "info" / "attributes").mkdir()        # open() fails: not a file
    assert ra.drop_attributes_block() is False
    _write(other, "b.txt", "b\n")
    assert ro.sync().ok
    _write(a, "a.txt", "a\n")
    res = ra.sync()
    assert res.ok and res.pushed and (a / "b.txt").exists(), res
    _write(other, "c.txt", "c\n")
    assert ro.sync().ok
    ok, msg = ra.pull()
    assert ok and (a / "c.txt").exists(), msg


def test_the_bundle_estimate_is_never_below_a_mebibyte(tmp_path, git_isolated, monkeypatch):
    """count-objects reports whole KiB and, on Windows, a small repo's loose objects at
    their file size: a tiny repo read as 0 KiB there and the free-space check never
    refused (CI, data plane on Windows). The estimate is at least 1 MiB on every OS."""
    from ferrodac.core.projectgit import _MIN_BUNDLE_ESTIMATE
    bare = _bare(tmp_path)
    _other, ro = _published(tmp_path, bare, {"project.json": '{"v": 1}\n'})

    class _R:
        stdout = "count: 1\nsize: 0\nin-pack: 0\npacks: 0\nsize-pack: 0\n"
        returncode = 0

    monkeypatch.setattr(ro, "_git", lambda *a, **k: _R())
    assert ro._bundle_estimate() == _MIN_BUNDLE_ESTIMATE == 1 << 20
