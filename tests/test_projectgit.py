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
    ProjectRepo.clone(str(bare), b, allow_local=True)    # a local path: opt in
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
    (a / "layout.json").write_text('{"view": "base"}\n')
    assert ra.commit("base")
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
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
    """Both sides edit layout.json differently: the pull is undone (merge --abort),
    the file is A's own version with no conflict markers, and the report names it."""
    git_isolated.write_text(user_cfg)
    _bare, a, ra = _diverged(tmp_path, ("layout.json", '{"view": "A"}\n', "from a"),
                             ("layout.json", '{"view": "B"}\n', "from b"))
    head = _git_out(a, "rev-parse", "HEAD")
    ok, msg = ra.pull()
    assert ok is False
    assert "layout.json" in msg, msg
    text = (a / "layout.json").read_text()
    assert text == '{"view": "A"}\n' and "<<<<<<<" not in text
    assert ra.in_conflict() is False
    assert not (a / ".git" / "MERGE_HEAD").exists()
    assert _git_out(a, "rev-parse", "HEAD") == head           # nothing was changed


def test_pull_reports_when_abort_fails(tmp_path, git_isolated, monkeypatch):
    """If `merge --abort` cannot clean up, Pull says so instead of claiming nothing
    changed."""
    _bare, _a, ra = _diverged(tmp_path, ("layout.json", '{"view": "A"}\n', "from a"),
                              ("layout.json", '{"view": "B"}\n', "from b"))
    real = ra._git

    def no_abort(*args, **kw):
        if args[:2] == ("merge", "--abort"):
            return subprocess.CompletedProcess(args, 1, "", "abort failed")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_git", no_abort)
    ok, msg = ra.pull()
    assert ok is False
    assert "could not be undone" in msg and "layout.json" in msg, msg
    assert ra.in_conflict() is True


def _raw_conflict(p):
    """Leave `p` mid-merge with a conflict in layout.json, via plain git."""
    from ferrodac.core.projectgit import ProjectRepo
    repo = ProjectRepo(str(p))
    (p / "layout.json").write_text('{"view": "base"}\n')
    assert repo.commit("base")
    subprocess.run(["git", "-C", str(p), "checkout", "-q", "-b", "other"], check=True)
    (p / "layout.json").write_text('{"view": "other"}\n')
    assert repo.commit("other")
    subprocess.run(["git", "-C", str(p), "checkout", "-q", "main"], check=True)
    (p / "layout.json").write_text('{"view": "mine"}\n')
    assert repo.commit("mine")
    r = subprocess.run(["git", "-C", str(p), "merge", "other"], capture_output=True)
    assert r.returncode != 0 and (p / ".git" / "MERGE_HEAD").exists()
    assert "<<<<<<<" in (p / "layout.json").read_text()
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
    assert repo.conflicted_files() == ["layout.json"]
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


# -- managed .gitignore: bulk video + per-machine files (SP-9) ------------------------

_MANAGED = ("*.tmp", "media/*.mp4", "media/*.mov", "media/*.webm", "media/*.mkv",
            "reports/*/media/*.mp4", "reports/*/media/*.mov", "/working.json",
            "/procedures/local.json", "/procedures/local.json.*")


def _plain_commit(p, msg="pre-fix"):
    """Commit everything with plain git, the way a pre-SP-9 client did (no ignore
    block) — to stage a project that already tracks clips / working.json."""
    from ferrodac.core.projectgit import ProjectRepo
    ProjectRepo(str(p)).init()
    subprocess.run(["git", "-C", str(p), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(p), "commit", "-q", "-m", msg], check=True)


def _tracked(p):
    return set(_git_out(p, "ls-files").splitlines())


def test_ensure_ignore_writes_managed_block_preserving_user_lines(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    (p / ".gitignore").write_text("build/\n")
    repo = ProjectRepo(str(p))
    repo.init()
    assert repo.ensure_ignore() is True
    text = (p / ".gitignore").read_text()
    lines = text.splitlines()
    assert lines[0] == "build/"                          # the user's line is kept
    begin = [i for i, ln in enumerate(lines) if ln.startswith("# >>> ferroDAC managed")]
    end = [i for i, ln in enumerate(lines) if ln == "# <<< ferroDAC managed <<<"]
    assert len(begin) == 1 and len(end) == 1 and begin[0] < end[0]
    assert set(_MANAGED) <= set(lines[begin[0] + 1:end[0]])
    before = (p / ".gitignore").read_bytes()
    assert repo.ensure_ignore() is False                 # current → no rewrite
    assert (p / ".gitignore").read_bytes() == before

    # an older block is replaced IN PLACE; user lines on both sides survive
    (p / ".gitignore").write_text("build/\n# >>> ferroDAC managed (v0) >>>\nold-pattern\n"
                                  "# <<< ferroDAC managed <<<\ndist/\n")
    assert repo.ensure_ignore() is True
    lines = (p / ".gitignore").read_text().splitlines()
    assert lines[0] == "build/" and lines[-1] == "dist/"
    assert "old-pattern" not in lines and set(_MANAGED) <= set(lines)
    assert not [f for f in os.listdir(p) if f.endswith(".tmp")]   # atomic, no leftovers


_STRAY_END = "# <<< ferroDAC managed <<<\n"


@pytest.mark.parametrize("text", [
    "build/\n*.tmp\nmedia/*.mp4\n" + _STRAY_END,         # the block's begin line deleted
    _STRAY_END + "build/\n",                               # a stray end before any block
    _STRAY_END + "build/\n\n# >>> ferroDAC managed (v0) >>>\nold-pattern\n"
    + _STRAY_END,                                          # ... and before a real block
    "# >>> ferroDAC managed (v0) >>>\nbuild/\n",          # an orphan begin, no end
], ids=["begin-deleted", "stray-end-first", "stray-end-then-block", "orphan-begin"])
def test_ensure_ignore_stable_with_unpaired_markers(tmp_path, git_isolated, text):
    """A hand-damaged block must not make every call append another one: an end marker
    with no begin line before it is ignored (the block is paired begin→end), and a
    begin line with no end after it keeps the user lines below it. Whatever the first
    call writes, the second leaves the .gitignore byte-identical."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    (p / ".gitignore").write_text(text)
    repo = ProjectRepo(str(p))
    repo.init()
    repo.ensure_ignore()                                 # may append / replace
    before = (p / ".gitignore").read_bytes()
    lines = before.decode().splitlines()
    assert "build/" in lines and set(_MANAGED) <= set(lines)
    assert "old-pattern" not in lines
    assert repo.ensure_ignore() is False
    assert (p / ".gitignore").read_bytes() == before


def test_new_clips_not_committed_old_clips_stay_tracked(tmp_path, git_isolated):
    """New video in media/ (and run-bundle copies) is never committed; a clip an older
    version already committed stays tracked, so the ignore block never makes a pull
    delete a collaborator's file. Photos are still versioned."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    (p / "media").mkdir(parents=True)
    (p / "media" / "a.mp4").write_bytes(b"old clip")
    _plain_commit(p)
    repo = ProjectRepo(str(p))
    repo.ensure_ignore()
    (p / "media" / "b.mp4").write_bytes(b"new clip")
    (p / "media" / "p.png").write_bytes(b"photo")
    (p / "reports" / "run_1" / "media").mkdir(parents=True)
    (p / "reports" / "run_1" / "media" / "b.mp4").write_bytes(b"bundle copy")
    assert repo.commit("Recorded run_1"), repo.last_error
    files = _tracked(p)
    assert "media/a.mp4" in files and "media/p.png" in files and ".gitignore" in files
    assert "media/b.mp4" not in files
    assert "reports/run_1/media/b.mp4" not in files
    assert (p / "media" / "b.mp4").exists()


def test_procedure_run_log_untracked_but_kept_on_disk(tmp_path, git_isolated):
    """The per-machine procedure run log (DESIGN §18.4) leaves the index at the next
    commit and stays on disk; the procedure files beside it stay versioned."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    (p / "procedures").mkdir(parents=True)
    (p / "procedures" / "local.json").write_text('{"enabled": {"a": true}}\n')
    (p / "procedures" / "pumpdown.py").write_text("ID = 'pumpdown'\n")
    _plain_commit(p)
    assert "procedures/local.json" in _tracked(p)
    repo = ProjectRepo(str(p))
    assert repo.commit("checkpoint"), repo.last_error
    files = _tracked(p)
    assert "procedures/local.json" not in files and "procedures/pumpdown.py" in files
    assert (p / "procedures" / "local.json").exists()


def test_working_json_untracked_but_kept_on_disk(tmp_path, git_isolated):
    """The per-machine session file (and *.tmp leftovers) leave the index at the next
    commit; the files stay on disk. Only the project-root working.json is affected."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    (p / "sub").mkdir(parents=True)
    (p / "working.json").write_text('{"view": "mine"}\n')
    (p / "sub" / "working.json").write_text("user data\n")
    (p / "project.json.tmp").write_text("half-written\n")
    (p / "notes.md").write_text("n\n")
    _plain_commit(p)
    assert {"working.json", "project.json.tmp"} <= _tracked(p)
    repo = ProjectRepo(str(p))
    assert repo.commit("checkpoint"), repo.last_error
    files = _tracked(p)
    assert "working.json" not in files and "project.json.tmp" not in files
    assert "sub/working.json" in files and "notes.md" in files
    assert "working.json" not in _git_out(p, "ls-tree", "--name-only", "HEAD").split()
    assert (p / "working.json").read_text() == '{"view": "mine"}\n'
    assert (p / "project.json.tmp").exists()
    assert repo.ensure_ignore() is False and repo.commit("again") is None   # settled


def test_untrack_forced_when_staged_content_differs(tmp_path, git_isolated):
    """A commit stopped after `add -A` (timeout, hook failure, killed app) followed by
    an autosave leaves working.json staged with content that matches neither HEAD nor
    the working tree. The untrack must still drop the index entry (forced; --cached
    keeps the file), or every later commit()/pull() fails on it."""
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    (p / "working.json").write_text("v1")
    _plain_commit(p)
    (p / "working.json").write_text("v2")
    subprocess.run(["git", "-C", str(p), "add", "-A"], check=True)
    (p / "working.json").write_text("v3")
    repo = ProjectRepo(str(p))
    assert repo.commit("checkpoint"), repo.last_error
    assert "working.json" not in _tracked(p)
    assert (p / "working.json").read_text() == "v3"


@pytest.mark.parametrize("names", [
    ("layouts/Übersicht.json.tmp",),           # cp1252 mis-decodes it: no pathspec match
    ("docs/Ángulo.md.tmp",),                   # byte 0x81 is undefined in cp1252
    ("layouts/Übersicht.json.tmp", "docs/Ángulo.md.tmp"),
], ids=["misdecoded", "undecodable", "both"])
def test_untrack_non_ascii_tmp_under_ansi_code_page(tmp_path, git_isolated, monkeypatch,
                                                    names):
    """The Windows .exe runs without UTF-8 mode, so text=True output is decoded with
    the ANSI code page. git lists index paths as UTF-8: decoding a tracked non-ASCII
    *.tmp that way either garbles it (`git rm --cached` then fails, 'pathspec did not
    match') or raises UnicodeDecodeError, and every later commit()/pull() fails. The
    untrack must still drop such files from the index and keep them on disk."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    p = tmp_path / "p"
    p.mkdir()
    for n in names:
        (p / n).parent.mkdir(parents=True, exist_ok=True)
        (p / n).write_text("half-written\n")
    (p / "notes.md").write_text("n\n")
    _plain_commit(p)                                 # tracked by a pre-fix client

    def utf8_ls_files():
        out = subprocess.run(["git", "-C", str(p), "ls-files", "-z"], check=True,
                             capture_output=True, encoding="utf-8").stdout
        return {f for f in out.split("\0") if f}
    assert set(names) <= utf8_ls_files()

    real = subprocess.run

    def ansi_run(*args, **kw):                       # simulate an ANSI-code-page locale
        if kw.get("text") and kw.get("encoding") is None:
            kw["encoding"] = "cp1252"
        return real(*args, **kw)
    monkeypatch.setattr(projectgit.subprocess, "run", ansi_run)
    repo = ProjectRepo(str(p))
    assert repo.commit("checkpoint"), repo.last_error
    monkeypatch.setattr(projectgit.subprocess, "run", real)

    tracked = utf8_ls_files()
    assert not set(names) & tracked and "notes.md" in tracked
    for n in names:
        assert (p / n).read_text() == "half-written\n"   # untracked, kept on disk


def test_pull_after_remote_untrack_keeps_local_working_json(tmp_path, git_isolated):
    """B (this version) commits + pushes the working.json untrack. A pulls: pull()
    un-versions A's own copy first, so merging B's removal cannot delete A's file."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    (a / "working.json").write_text('{"view": "A"}\n')
    (a / "notes.md").write_text("shared\n")
    _plain_commit(a, "base")                         # a project from before the fix
    ra = ProjectRepo(str(a))
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    assert rb.commit("Edited documents"), rb.last_error   # untracks working.json
    assert "working.json" not in _tracked(b)
    assert rb.push()[0]

    ok, msg = ra.pull()
    assert ok is True, msg
    assert (a / "working.json").read_text() == '{"view": "A"}\n'
    assert "working.json" not in _tracked(a)
    assert "Stop versioning per-machine files" in [h["message"] for h in ra.log()]
    assert ra.in_conflict() is False and not ra.is_dirty()


# -- remote-URL hygiene (HY-2): no option/helper URLs, '--' before every URL ----------

_REJECTED_ALWAYS = ["--upload-pack=x", "-u", "ext::sh -c x", "fd::3",
                    "ssh://-oProxyCommand=x/y", "ssh://-oProxyCommand=x@h/y",
                    "https://", "", "a\nb", "https://h/o\r.git", "/srv/r\0.git",
                    "git://h/o/r.git",
                    # git percent-decodes ssh-family URLs before it parses the host
                    "ssh://%2DoProxyCommand=x/y", "git+ssh://%2Do@h/y",
                    # git's helper/scheme names may start with a digit
                    "0x::foo", "9p::x", "1ext::sh -c x", "0x://foo",
                    "ssh://h%0A/y", "ssh://g%00@h/y",
                    # git strips the [IPv6] brackets from the decoded host, and
                    # reads '[host]:path' as scp-like with the bracketed host
                    "ssh://%5B-oProxyCommand=x%5D/y",
                    "git+ssh://%5B-oProxyCommand=x%5D:22/y",
                    "ssh://%5B%2DoProxyCommand=x%5D/y",
                    "ssh://%5B-oProxyCommand=x%5D@h/y",
                    "[-oProxyCommand=x]:path"]


def test_check_remote_url_strict_accepts_network_forms():
    from ferrodac.core.wirecheck import check_remote_url
    for url in ("https://h/o/r.git", "http://h:3000/o/r.git", "ssh://git@h:22/o/r.git",
                "git@h:o/r.git", "git+ssh://git@h/o/r.git", "ssh+git://h/o/r.git",
                "HTTPS://git.example.com/o/r.git", "gitea.local:o/r.git",
                "192.168.1.10:o/r.git", "git@10.0.0.5:o/r.git",
                "ssh://git@h/o%20r.git",
                "ssh://[::1]/y", "ssh://git@[::1]:22/y"):
        assert check_remote_url(url) == url
        assert check_remote_url(url, allow_local=True) == url


@pytest.mark.parametrize("url", _REJECTED_ALWAYS)
def test_check_remote_url_rejects_option_and_helper_forms(url):
    from ferrodac.core.wirecheck import check_remote_url
    with pytest.raises(ValueError):
        check_remote_url(url)
    with pytest.raises(ValueError):
        check_remote_url(url, allow_local=True)


def test_check_remote_url_local_paths_need_allow_local():
    from ferrodac.core.wirecheck import check_remote_url
    for url in ("/srv/r.git", "file:///srv/r.git", r"C:\r", "C:/repos/r.git",
                "../sibling.git", r"\\nas\share\r.git"):
        with pytest.raises(ValueError):
            check_remote_url(url)
        assert check_remote_url(url, allow_local=True) == url


def test_clone_rejects_dash_url_without_running_git(tmp_path, monkeypatch):
    """An option-shaped or helper URL is refused BEFORE any git runs — whatever the
    installed git would make of it — and set_remote refuses it before creating a
    repo."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo

    def no_git(*a, **k):
        raise AssertionError(f"git ran: {a!r}")
    monkeypatch.setattr(projectgit.subprocess, "Popen", no_git)   # (run() uses it, too)
    dest = tmp_path / "dest"
    for url in ("--upload-pack=touch pwned", "ext::sh -c x"):
        with pytest.raises(ValueError):
            ProjectRepo.clone(url, str(dest))
        with pytest.raises(ValueError):
            ProjectRepo.clone(url, str(dest), allow_local=True)
        with pytest.raises(ValueError):
            ProjectRepo(str(tmp_path / "p")).set_remote(url)
    with pytest.raises(ValueError):                     # strict: a local path is refused
        ProjectRepo.clone(str(tmp_path / "remote.git"), str(dest))
    assert not dest.exists() and not (tmp_path / "p").exists()


def test_clone_and_set_remote_put_double_dash_before_url(tmp_path, monkeypatch):
    """Every git argv that carries a URL has '--' before it (so no URL can be read as
    an option, whatever the git version), and the URL still round-trips."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    real = subprocess.Popen
    argvs = []

    def recording(argv, *a, **k):
        argvs.append(list(argv))
        return real(argv, *a, **k)
    monkeypatch.setattr(projectgit.subprocess, "Popen", recording)  # (run() uses it, too)

    def argv_with(*words):
        hits = [a for a in argvs if all(w in a for w in words)]
        assert hits, (words, argvs)
        return hits[-1]

    r = ProjectRepo(str(tmp_path / "p"))
    url = "https://git.example.com/o/r.git"
    r.set_remote(url)                                       # no origin yet → add
    argv = argv_with("remote", "add", url)
    assert "--" in argv and argv.index("--") < argv.index("origin") < argv.index(url)
    assert r.remote_url() == url

    url2 = "ssh://git@git.example.com:22/o/r.git"
    r.set_remote(url2)                                      # origin exists → set-url
    argv = argv_with("remote", "set-url", url2)
    assert "--" in argv and argv.index("--") < argv.index("origin") < argv.index(url2)
    assert r.remote_url() == url2

    subprocess.run(["git", "-C", str(tmp_path / "p"), "remote", "set-url", "origin",
                    "https://u:TOKEN@git.example.com/o/r.git"], check=True)
    assert r.sanitize_origin() is True                      # self-heal also uses '--'
    clean = "https://git.example.com/o/r.git"
    argv = argv_with("remote", "set-url", clean)
    assert "--" in argv and argv.index("--") < argv.index("origin") < argv.index(clean)
    assert r.remote_url() == clean

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    dest = str(tmp_path / "clone")
    assert ProjectRepo.clone(str(bare), dest, allow_local=True) == dest
    argv = argv_with("clone", str(bare))
    assert argv.index("clone") < argv.index("--") < argv.index(str(bare)) \
        < argv.index(dest)
    assert ProjectRepo(dest).remote_url() == str(bare)


def test_a_pull_that_is_stopped_leaves_no_lock_behind(tmp_path, monkeypatch):
    """Stopped (its time is up, or the app was closed) while it merges: on Windows git is
    killed and leaves its index.lock, and then neither the undo nor a commit works for
    the 15 minutes until such a lock counts as stale. A fetch takes no such lock: one
    that is there belongs to somebody else."""
    from ferrodac.core.projectgit import ProjectRepo
    repo = ProjectRepo(str(tmp_path / "p"))
    repo.set_remote("https://git.example.com/o/r.git")
    lock = tmp_path / "p" / ".git" / "index.lock"
    real = repo._git

    def stopped(*args, **kw):
        if not {"pull", "fetch"} & set(args):
            return real(*args, **kw)
        lock.write_text("")
        raise subprocess.TimeoutExpired(args, 5)
    monkeypatch.setattr(repo, "_git", stopped)
    ok, msg = repo._remote_op("fetch", "origin")
    assert not ok and "Timed out" in msg and lock.exists()
    ok, msg = repo._remote_op("pull", "origin", "main")
    assert not ok and "Timed out" in msg and not lock.exists()
