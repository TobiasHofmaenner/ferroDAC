"""Local project git history (DESIGN §8.2). Qt-free, offline."""
import os
import subprocess
import time

import pytest


def test_projectrepo_lifecycle(tmp_path):
    from ferrodac.core.projectgit import ProjectRepo
    proj = tmp_path / "proj"
    proj.mkdir()
    repo = ProjectRepo(str(proj))
    assert not repo.is_repo()
    assert repo.log() == []                              # no repo → empty history

    # first commit inits the repo and records the current files
    (proj / "README.md").write_text("# Project\n")
    os.makedirs(proj / "reports" / "run1")
    (proj / "reports" / "run1" / "data.csv").write_text("t,v\n1,2\n")
    sha = repo.commit("Recorded run1")
    assert repo.is_repo() and sha and len(sha) == 40

    # nothing changed → no empty commit
    assert repo.commit("noop") is None

    # a change → a new commit, newest first in the log
    (proj / "README.md").write_text("# Project\n\nedited\n")
    assert repo.is_dirty()
    sha2 = repo.commit("Edited documents")
    assert sha2 and sha2 != sha
    hist = repo.log()
    assert [h["message"] for h in hist] == ["Edited documents", "Recorded run1"]
    assert all(len(h["sha"]) == 40 and h["time"] > 0 for h in hist)


def test_projectrepo_push_pull(tmp_path):
    """Set a remote, push, and pull — round-tripped through a local bare repo (offline)."""
    import subprocess
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "remote.git"                       # a bare repo = the "remote"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)

    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "f.txt").write_text("one\n")
    ra.commit("first")
    assert ra.remote_url() == ""
    ra.set_remote(str(bare))
    assert ra.remote_url() == str(bare)
    ok, msg = ra.push()
    assert ok, msg

    b = str(tmp_path / "b")                               # a second checkout of the remote
    ProjectRepo.clone(str(bare), b)
    rb = ProjectRepo(b)
    (tmp_path / "b" / "g.txt").write_text("two\n")
    assert rb.commit("second")
    assert rb.push()[0]

    assert ra.pull()[0]                                   # A pulls B's commit
    msgs = [h["message"] for h in ra.log()]
    assert "first" in msgs and "second" in msgs


def test_projectrepo_remote_op_without_remote(tmp_path):
    from ferrodac.core.projectgit import ProjectRepo
    r = ProjectRepo(str(tmp_path / "p"))
    ok, msg = r.push()
    assert not ok and "remote" in msg.lower()            # graceful, no crash


def test_projectrepo_is_defensive(tmp_path):
    """A commit never raises — a missing dir / odd state just returns None."""
    from ferrodac.core.projectgit import ProjectRepo
    repo = ProjectRepo(str(tmp_path / "does-not-exist-yet"))
    sha = repo.commit("create")                          # inits + commits the empty dir
    # an empty new dir has nothing to commit → None, and no exception
    assert sha is None or len(sha) == 40


def test_strip_credentials():
    from ferrodac.core.projectgit import strip_credentials
    assert strip_credentials("https://user:tok@git.example.com/o/r.git") \
        == "https://git.example.com/o/r.git"
    assert strip_credentials("https://git.example.com/o/r.git") \
        == "https://git.example.com/o/r.git"          # already clean → unchanged
    assert strip_credentials("git@github.com:o/r.git") == "git@github.com:o/r.git"  # SSH
    assert strip_credentials("") == ""


def test_set_remote_never_stores_a_token(tmp_path):
    """A `user:token@` credential in a remote URL is stripped before it touches
    .git/config — the leak fix (the token used to sit in config → backups → zips)."""
    from ferrodac.core.projectgit import ProjectRepo
    r = ProjectRepo(str(tmp_path / "p"))
    r.set_remote("https://ferrodac:SECRET@git.example.com/o/proj.git")
    assert r.remote_url() == "https://git.example.com/o/proj.git"
    cfg = (tmp_path / "p" / ".git" / "config").read_text()
    assert "SECRET" not in cfg


def test_sanitize_origin_scrubs_a_pre_fix_token(tmp_path):
    """Self-heal: an origin written with an embedded token before the fix gets
    scrubbed in place (idempotently)."""
    import subprocess
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    r = ProjectRepo(str(p))
    r.init()
    subprocess.run(["git", "-C", str(p), "remote", "add", "origin",
                    "https://u:TOKEN@git/o/proj.git"], check=True)
    assert "TOKEN" in (p / ".git" / "config").read_text()
    assert r.sanitize_origin() is True
    assert r.remote_url() == "https://git/o/proj.git"
    assert "TOKEN" not in (p / ".git" / "config").read_text()
    assert r.sanitize_origin() is False               # already clean → no-op


def test_credential_helper_keeps_the_secret_out_of_argv():
    """The ephemeral credential is injected via a helper that reads the token from
    the ENV — so it never appears in argv (visible to `ps`) or on disk."""
    from ferrodac.core.projectgit import _credential_helper
    args, env = _credential_helper(("user", "SECRET"))
    assert "SECRET" not in " ".join(args)             # secret not in the command line
    assert env == {"FD_GIT_USER": "user", "FD_GIT_PASS": "SECRET"}
    assert _credential_helper(None) == ([], {})       # no cred → no injection
    assert _credential_helper(("u", "")) == ([], {})  # no password → no injection


def test_push_with_cred_does_not_persist_the_token(tmp_path):
    """Passing an ephemeral credential to push() must not write it to .git/config."""
    import subprocess
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "f.txt").write_text("one\n")
    ra.commit("first")
    ra.set_remote(str(bare))
    ok, msg = ra.push(cred=("user", "SECRET"))        # local remote ignores it — harmless
    assert ok, msg
    assert "SECRET" not in (a / ".git" / "config").read_text()


def test_commit_with_author(tmp_path):
    """A commit can be attributed to the real user (name + email)."""
    import subprocess
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    (p / "f.txt").write_text("x\n")
    repo = ProjectRepo(str(p))
    assert repo.commit("with author", author=("Ada Lovelace", "ada@example.com"))
    out = subprocess.run(["git", "-C", str(p), "log", "-1", "--format=%an|%ae"],
                         capture_output=True, text=True).stdout.strip()
    assert out == "Ada Lovelace|ada@example.com"


# -- pull policy, conflict safety, index.lock recovery (SP-7) ------------------------

@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    """Run git with NO user/system config — only what a test writes to the returned
    file (GIT_CONFIG_GLOBAL) — so the pull policy is tested against stock git, not
    whatever the developer's ~/.gitconfig says."""
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


def _git_out(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                          text=True).stdout.strip()


def _diverged(tmp_path, a_edit, b_edit):
    """A bare remote + two ProjectRepo checkouts that both committed after a shared
    base: B pushed first, A has not pulled yet. `a_edit`/`b_edit` are
    (filename, content, message)."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "working.json").write_text('{"view": "base"}\n')
    assert ra.commit("base")
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b))
    rb = ProjectRepo(str(b))
    name, content, msg = b_edit
    (b / name).write_text(content)
    assert rb.commit(msg)
    assert rb.push()[0]
    name, content, msg = a_edit
    (a / name).write_text(content)
    assert ra.commit(msg)
    return bare, a, ra


def test_pull_divergent_non_conflicting_merges(tmp_path, git_isolated):
    """Both sides committed different files: Pull merges (stock git refuses a
    divergent pull that names no strategy)."""
    _bare, _a, ra = _diverged(tmp_path, ("f.txt", "a\n", "from a"),
                              ("g.txt", "b\n", "from b"))
    ok, msg = ra.pull()
    assert ok is True, msg
    msgs = [h["message"] for h in ra.log()]
    assert "from a" in msgs and "from b" in msgs
    assert ra.in_conflict() is False


def test_pull_policy_overrides_user_config(tmp_path, git_isolated):
    """The explicit --no-rebase --ff flags win over a user's pull.rebase=true /
    pull.ff=only: the pull still MERGES (a two-parent commit), it neither rebases
    nor refuses."""
    git_isolated.write_text("[pull]\n\trebase = true\n\tff = only\n")
    _bare, a, ra = _diverged(tmp_path, ("f.txt", "a\n", "from a"),
                             ("g.txt", "b\n", "from b"))
    ok, msg = ra.pull()
    assert ok is True, msg
    msgs = [h["message"] for h in ra.log()]
    assert "from a" in msgs and "from b" in msgs
    assert len(_git_out(a, "log", "-1", "--format=%P").split()) == 2   # a merge


@pytest.mark.parametrize("user_cfg", ["", "[pull]\n\trebase = false\n"],
                         ids=["stock-git", "merge-configured-git"])
def test_pull_conflict_aborts_cleanly(tmp_path, git_isolated, user_cfg):
    """Both sides edit working.json differently: the pull is undone (merge --abort),
    the file is A's own version with no conflict markers, and the report names it."""
    git_isolated.write_text(user_cfg)
    _bare, a, ra = _diverged(tmp_path, ("working.json", '{"view": "A"}\n', "from a"),
                             ("working.json", '{"view": "B"}\n', "from b"))
    head = _git_out(a, "rev-parse", "HEAD")
    ok, msg = ra.pull()
    assert ok is False
    assert "working.json" in msg, msg
    text = (a / "working.json").read_text()
    assert text == '{"view": "A"}\n' and "<<<<<<<" not in text
    assert ra.in_conflict() is False
    assert not (a / ".git" / "MERGE_HEAD").exists()
    assert _git_out(a, "rev-parse", "HEAD") == head           # nothing was changed


def test_pull_reports_when_abort_fails(tmp_path, git_isolated, monkeypatch):
    """If `merge --abort` cannot clean up, Pull says so instead of claiming nothing
    changed."""
    _bare, _a, ra = _diverged(tmp_path, ("working.json", '{"view": "A"}\n', "from a"),
                              ("working.json", '{"view": "B"}\n', "from b"))
    real = ra._git

    def no_abort(*args, **kw):
        if args[:2] == ("merge", "--abort"):
            return subprocess.CompletedProcess(args, 1, "", "abort failed")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", no_abort)
    ok, msg = ra.pull()
    assert ok is False
    assert "could not be undone" in msg and "working.json" in msg, msg
    assert ra.in_conflict() is True


def _raw_conflict(p):
    """Leave `p` mid-merge with a conflict in working.json, via plain git."""
    from ferrodac.core.projectgit import ProjectRepo
    repo = ProjectRepo(str(p))
    (p / "working.json").write_text('{"view": "base"}\n')
    assert repo.commit("base")
    subprocess.run(["git", "-C", str(p), "checkout", "-q", "-b", "other"], check=True)
    (p / "working.json").write_text('{"view": "other"}\n')
    assert repo.commit("other")
    subprocess.run(["git", "-C", str(p), "checkout", "-q", "main"], check=True)
    (p / "working.json").write_text('{"view": "mine"}\n')
    assert repo.commit("mine")
    r = subprocess.run(["git", "-C", str(p), "merge", "other"], capture_output=True)
    assert r.returncode != 0 and (p / ".git" / "MERGE_HEAD").exists()
    assert "<<<<<<<" in (p / "working.json").read_text()
    return repo


def test_commit_refuses_in_conflict_state(tmp_path, git_isolated):
    """Mid-merge, a boundary commit must NOT `add -A` the marker-laden files, and
    push/pull refuse without touching the remote or the user's merge."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    p = tmp_path / "p"
    p.mkdir()
    repo = _raw_conflict(p)
    repo.set_remote(str(bare))
    assert repo.in_conflict() is True
    assert repo.conflicted_files() == ["working.json"]
    head = _git_out(p, "rev-parse", "HEAD")
    (p / "notes.md").write_text("new\n")
    assert repo.commit("Recorded run") is None
    assert _git_out(p, "rev-parse", "HEAD") == head
    assert "merge" in (repo.last_error or "")
    ok, msg = repo.push()
    assert ok is False and "nothing pushed" in msg.lower()
    assert _git_out(bare, "rev-parse", "--verify", "-q", "refs/heads/main") == ""
    ok, msg = repo.pull()
    assert ok is False
    assert (p / ".git" / "MERGE_HEAD").exists()                # the user's merge is kept


def test_stale_index_lock_recovered(tmp_path, git_isolated):
    """An index.lock older than the stale threshold (a crashed/killed git) is removed,
    so commits don't fail forever."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    repo = ProjectRepo(str(p))
    (p / "f.txt").write_text("1\n")
    assert repo.commit("first")
    lock = p / ".git" / "index.lock"
    lock.write_text("")
    old = time.time() - 3600
    os.utime(lock, (old, old))
    (p / "f.txt").write_text("2\n")
    sha = repo.commit("second")
    assert sha and len(sha) == 40, repo.last_error
    assert not lock.exists()


def test_fresh_index_lock_not_stolen(tmp_path, git_isolated):
    """A FRESH index.lock may belong to a live git (a terminal, another app): the
    commit fails and leaves it alone."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    repo = ProjectRepo(str(p))
    (p / "f.txt").write_text("1\n")
    assert repo.commit("first")
    lock = p / ".git" / "index.lock"
    lock.write_text("")
    (p / "f.txt").write_text("2\n")
    assert repo.commit("second") is None
    assert lock.exists()
    assert repo.last_error


def test_timeout_removes_own_lock(tmp_path, git_isolated, monkeypatch):
    """A git killed by our timeout leaves its index.lock behind; commit removes it
    (it is ours: created after the commit started) and reports the failure."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    repo = ProjectRepo(str(p))
    (p / "f.txt").write_text("1\n")
    assert repo.commit("first")
    (p / "f.txt").write_text("2\n")
    lock = p / ".git" / "index.lock"
    real = repo._git

    def slow_add(*args, **kw):
        if args and args[0] == "add":
            lock.write_text("")                     # the killed git's leftover lock
            raise subprocess.TimeoutExpired(["git", *args], kw.get("timeout", 30))
        return real(*args, **kw)
    monkeypatch.setattr(repo, "_git", slow_add)
    assert repo.commit("second") is None
    assert not lock.exists()
    assert repo.last_error
    monkeypatch.setattr(repo, "_git", real)
    assert repo.commit("second")                    # the repo is usable again
