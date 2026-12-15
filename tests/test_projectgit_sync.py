"""ProjectRepo.sync — the one-call integrate-and-publish behind the automatic hub
project sync (DESIGN §8.2): commit pending, fetch, merge, push; hub-owned files
keep OUR copy in a conflict (so do procedure outputs under reports/), anything
else aborts and is reported."""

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


def _bare(tmp_path, name="remote.git"):
    bare = tmp_path / name
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _write(folder, rel, text):
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path, name, bare, files, message="init"):
    """A repo at tmp_path/name with `files` committed and origin = bare."""
    from ferrodac.core.projectgit import ProjectRepo
    d = tmp_path / name
    d.mkdir()
    for rel, text in files.items():
        _write(d, rel, text)
    r = ProjectRepo(str(d))
    assert r.commit(message)
    r.set_remote(str(bare))
    return d, r


def _clone(tmp_path, name, bare):
    from ferrodac.core.projectgit import ProjectRepo
    d = tmp_path / name
    ProjectRepo.clone(str(bare), str(d), allow_local=True)
    return d, ProjectRepo(str(d))


def test_hub_owned_names_the_record_files_the_layouts_and_every_document():
    from ferrodac.core.projectgit import hub_owned
    assert hub_owned("project.json") and hub_owned("./sources.json")
    assert hub_owned("layouts/Main.json") and hub_owned("README.md")
    assert hub_owned("docs/notes.md") and hub_owned("reports\\run_1\\report.md")
    assert not hub_owned("layouts/sub/x.json") and not hub_owned("data.csv")
    assert not hub_owned("reports/run_1/plot.png") and not hub_owned("media/p.jpg")
    assert not hub_owned("procedures/instances.json")


def test_keep_ours_adds_the_procedure_outputs_to_the_hub_owned_files():
    from ferrodac.core.projectgit import keep_ours
    assert keep_ours("project.json") and keep_ours("docs/notes.md")
    assert keep_ours("reports/procedures/inst-1/ev-1/plot.png")
    assert keep_ours(".\\reports\\run_1\\table.csv")
    assert not keep_ours("procedures/instances.json") and not keep_ours("notes.txt")
    assert not keep_ours("media/reports/x.png") and not keep_ours("data.csv")
    assert keep_ours("source_names.json") and keep_ours("./source_names.json")
    assert not keep_ours("docs/source_names.json")


def test_sync_keeps_our_channel_names_when_both_machines_renamed(tmp_path, git_isolated):
    """Two users relabel channels of the same project: source_names.json conflicts
    like a report does — kept ours, merge committed, the other side fast-forwards.
    A lost label is typed again; a blocked sync would stall every later change."""
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "source_names.json", '{"names": {"dev/p": "Chamber (b)"}}\n')
    assert rb.sync().ok
    _write(a, "source_names.json", '{"names": {"dev/p": "Chamber (a)"}}\n')
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed and "kept this copy" in res.message, res
    assert "(a)" in (a / "source_names.json").read_text()
    res = rb.sync()
    assert res.ok and "source_names.json" in res.pulled, res
    assert "(a)" in (b / "source_names.json").read_text() and ra.head() == rb.head()


def test_sync_pushes_pulls_and_lists_what_arrived(tmp_path, git_isolated):
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n", "README.md": "# a\n"})
    res = ra.sync()
    assert res.ok and res.pushed and res.pulled == [], res
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "reports/run_1/plot.png", "PNG\n")
    res = rb.sync()                                    # commits the pending file itself
    assert res.ok and res.pushed and res.pulled == []
    assert not rb.is_dirty()
    res = ra.sync()
    assert res.ok and not res.pushed and res.pulled == ["reports/run_1/plot.png"], res
    assert (a / "reports/run_1/plot.png").read_text() == "PNG\n"
    assert ra.head() == rb.head()
    again = ra.sync()
    assert again.ok and again.message == "Up to date." and not again.pushed \
        and again.pulled == []


def test_sync_keeps_our_copy_of_hub_owned_files_and_reports_other_conflicts(
        tmp_path, git_isolated):
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": '{"v": 1}\n', "README.md": "base\n",
                                        "notes.txt": "base\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    # both edit the record file and the document; b publishes first
    _write(b, "project.json", '{"v": 2, "by": "b"}\n')
    _write(b, "README.md", "b's text\n")
    assert rb.sync().ok
    _write(a, "project.json", '{"v": 2, "by": "a"}\n')
    _write(a, "README.md", "a's text\n")
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed, res
    assert "kept this copy" in res.message
    assert (a / "project.json").read_text() == '{"v": 2, "by": "a"}\n'
    assert (a / "README.md").read_text() == "a's text\n"
    assert not ra.in_conflict() and not ra.is_dirty()
    assert res.pulled == []                                      # nothing changed on disk here
    res = rb.sync()                                              # b fast-forwards to a's merge
    assert res.ok and (b / "README.md").read_text() == "a's text\n"
    assert "project.json" in res.pulled
    # a file nobody re-materialises: the merge is undone and the names reported
    _write(b, "notes.txt", "b notes\n")
    assert rb.sync().ok
    _write(a, "notes.txt", "a notes\n")
    res = ra.sync()
    assert not res.ok and "notes.txt" in res.message and "Nothing was changed" in res.message
    assert (a / "notes.txt").read_text() == "a notes\n"
    assert not ra.in_conflict() and not ra.is_dirty()           # (the edit was committed)
    assert ra.log()[0]["message"] == "Synced with hub"


def test_sync_keeps_our_copy_of_a_report_both_machines_produced(tmp_path, git_isolated):
    """Build report on two machines (or two users running the same instance on the
    same tag) writes the same reports/procedures/<instance>/<event>/ paths with
    different bytes: the sync keeps the local copy, commits the merge and the other
    machine fast-forwards to it — nothing blocks, both end with one copy."""
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "reports/procedures/inst-1/ev-1/plot.png", "PNG from b\n")
    _write(b, "reports/procedures/inst-1/ev-1/result.json", '{"by": "b"}\n')
    assert rb.sync().ok
    _write(a, "reports/procedures/inst-1/ev-1/plot.png", "PNG from a\n")
    _write(a, "reports/procedures/inst-1/ev-1/result.json", '{"by": "a"}\n')
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed and "kept this copy" in res.message, res
    assert (a / "reports/procedures/inst-1/ev-1/plot.png").read_text() == "PNG from a\n"
    assert not ra.in_conflict() and not ra.is_dirty()
    res = rb.sync()
    assert res.ok and not res.pushed, res
    assert (b / "reports/procedures/inst-1/ev-1/plot.png").read_text() == "PNG from a\n"
    assert "reports/procedures/inst-1/ev-1/plot.png" in res.pulled
    assert ra.head() == rb.head()


def test_sync_merges_a_folder_that_had_its_own_history_before_the_remote(
        tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": '{"by": "a"}\n', "README.md": "a\n",
                                        "reports/a/plot.png": "A\n"})
    assert ra.sync().ok
    c = tmp_path / "cache"                                       # a hub cache: local commits,
    c.mkdir()                                                    # no remote until now
    _write(c, "project.json", '{"by": "c"}\n')
    _write(c, "README.md", "c\n")
    _write(c, "reports/c/plot.png", "C\n")
    rc = ProjectRepo(str(c))
    assert rc.commit("Recorded run")
    rc.set_remote(str(bare))
    res = rc.sync()
    assert res.ok and res.pushed, res
    assert (c / "reports/a/plot.png").read_text() == "A\n"       # theirs arrived
    assert (c / "project.json").read_text() == '{"by": "c"}\n'   # ours kept
    assert "reports/a/plot.png" in res.pulled
    res = ra.sync()
    assert res.ok and "reports/c/plot.png" in res.pulled and not res.pushed
    assert (a / "reports/c/plot.png").read_text() == "C\n"


def test_sync_with_an_empty_remote_publishes_and_an_empty_folder_waits(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    e = tmp_path / "empty"
    e.mkdir()
    re_ = ProjectRepo(str(e))
    re_.set_remote(str(bare))
    res = re_.sync()
    assert res.ok and not res.pushed and res.pulled == [] and "Nothing to sync" in res.message
    a, ra = _repo(tmp_path, "a", bare, {"f.txt": "one\n"})
    res = ra.sync()
    assert res.ok and res.pushed
    res = re_.sync()                                             # the empty folder fills up
    assert res.ok and "f.txt" in res.pulled and (e / "f.txt").read_text() == "one\n"


def test_sync_retries_the_push_once_when_origin_moved_meanwhile(tmp_path, git_isolated,
                                                                monkeypatch):
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"f.txt": "one\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(a, "from_a.txt", "a\n")
    orig = ra._remote_op
    pushes = []

    def op(*args, ok_msg="", cred=None, **kw):
        if args[0] == "push":
            pushes.append(1)
            if len(pushes) == 1:                                 # b slips in between
                _write(b, "from_b.txt", "b\n")
                assert rb.sync().ok
        return orig(*args, ok_msg=ok_msg, cred=cred, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    res = ra.sync()
    assert res.ok and res.pushed and len(pushes) == 2, res
    assert (a / "from_b.txt").read_text() == "b\n" and "from_b.txt" in res.pulled
    assert rb.sync().pulled == ["from_a.txt"]


def test_sync_refuses_without_a_remote_or_mid_merge(tmp_path, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo
    d = tmp_path / "p"
    d.mkdir()
    r = ProjectRepo(str(d))
    _write(d, "f.txt", "x\n")
    assert r.commit("one")
    res = r.sync()
    assert not res.ok and "No remote" in res.message
    os.makedirs(d / ".git" / "rebase-merge", exist_ok=True)      # an unfinished rebase
    res = r.sync()
    assert not res.ok and "Unresolved merge" in res.message


def test_sync_never_raises_when_git_is_missing(tmp_path, git_isolated, monkeypatch):
    """Its docstring promises 'Never raises': without git, in_conflict()/remote_url()
    used to run before the try, so a lab PC without git got FileNotFoundError
    ('[WinError 2]') out of the worker instead of a result saying why."""
    from ferrodac.core.gitbin import GIT_MISSING
    bare = _bare(tmp_path)
    d, r = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    empty = tmp_path / "no-git-here"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))                 # git is gone
    res = r.sync()
    assert not res.ok and res.message == GIT_MISSING
    assert res.pulled == [] and res.pushed is False


def test_sync_runs_unattended_no_credential_window(tmp_path, git_isolated, monkeypatch):
    """The automatic sync's network gits carry GCM_INTERACTIVE=never: Git Credential
    Manager (configured by Git for Windows and the bundled MinGit) must never open
    a sign-in window for a background sync."""
    from ferrodac.core import projectgit
    bare = _bare(tmp_path)
    d, r = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    seen = []
    real = projectgit.ProjectRepo._git

    def spy(self, *args, **kw):
        if any(a in ("fetch", "push", "pull") for a in args):
            seen.append(((kw.get("extra_env") or {}).get("GCM_INTERACTIVE"), args))
        return real(self, *args, **kw)

    monkeypatch.setattr(projectgit.ProjectRepo, "_git", spy)
    assert r.sync().ok
    assert seen and all(v == "never" for v, _ in seen), seen
    seen.clear()
    assert r.push()[0]                                    # a manual push may still ask
    assert seen and seen[0][0] is None


def _origin_file(bare, rel):
    return subprocess.run(["git", "-C", str(bare), "show", f"main:{rel}"],
                          capture_output=True, text=True, check=True).stdout


def test_a_first_sync_never_pushes_this_folders_copies_over_the_teams(
        tmp_path, git_isolated, monkeypatch):
    """A bench that never had git (or a cache folder that never had a remote) syncs
    for the first time against the team's repo: its starter README, an old channel
    label and a stale report must not replace the team's copies (keep-ours used to
    push them, and every other bench then fast-forwarded to them). Origin's copies
    win; this folder's are saved beside them and published, so nothing is lost —
    except the untouched starter README; the record files still keep ours."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    monkeypatch.setattr(projectgit, "_copy_stamp", lambda: "LAB-PC 2026-12-15")
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {
        "project.json": '{"by": "team"}\n', "README.md": "# P\n\nThe team's real notes.\n",
        "source_names.json": '{"k": "Chamber pressure"}\n', "reports/r.csv": "team,1\n",
        "docs/notes.md": "team notes\n"})
    assert ra.sync().ok
    b = tmp_path / "b"                                     # no .git: git was missing here
    _write(b, "project.json", '{"by": "bench"}\n')
    _write(b, "README.md", "# P\r\n\r\n_Describe this project — what, why, and what "
                           "you expect to see._\r\n")      # ensure_readme's (Windows)
    _write(b, "source_names.json", '{"k": "old label"}\n')
    _write(b, "reports/r.csv", "stale,0\n")
    _write(b, "docs/notes.md", "bench notes\n")
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    res = rb.sync(author=("B", "b@example.com"))
    assert res.ok and res.pushed, res
    copies = ["docs/notes (copy from LAB-PC 2026-12-15).md",
              "reports/r (copy from LAB-PC 2026-12-15).csv",
              "source_names (copy from LAB-PC 2026-12-15).json"]
    assert res.message == (
        "Merged (kept this copy of project.json; took the hub's copy of README.md, "
        "docs/notes.md, reports/r.csv, source_names.json; this PC's copy is saved as "
        + ", ".join(copies) + "). Pushed."), res.message
    # the team's copies stay on origin and land here
    assert _origin_file(bare, "README.md") == "# P\n\nThe team's real notes.\n"
    assert _origin_file(bare, "source_names.json") == '{"k": "Chamber pressure"}\n'
    assert _origin_file(bare, "reports/r.csv") == "team,1\n"
    assert _origin_file(bare, "docs/notes.md") == "team notes\n"
    assert (b / "source_names.json").read_text() == '{"k": "Chamber pressure"}\n'
    assert "source_names.json" in res.pulled and "README.md" in res.pulled
    # this bench's own work is kept beside them (the starter README is not)
    assert _origin_file(bare, copies[0]) == "bench notes\n"
    assert _origin_file(bare, copies[1]) == "stale,0\n"
    assert (b / copies[2]).read_text() == '{"k": "old label"}\n'
    assert not list(b.glob("README (copy*"))
    # the record file keeps ours (the record rewrites it anyway)
    assert _origin_file(bare, "project.json") == '{"by": "bench"}\n'
    assert not rb.in_conflict() and not rb.is_dirty()
    # from now on the folder shares history: the usual policy (keep ours) applies
    res = ra.sync()
    assert res.ok and (a / copies[1]).read_text() == "stale,0\n"
    _write(a, "source_names.json", '{"k": "Chamber (a)"}\n')
    assert ra.sync().ok
    _write(b, "source_names.json", '{"k": "Chamber (b)"}\n')
    res = rb.sync()
    assert res.ok and res.message == "Merged (kept this copy of source_names.json). Pushed."
    assert _origin_file(bare, "source_names.json") == '{"k": "Chamber (b)"}\n'


def test_a_first_sync_numbers_a_copy_whose_name_is_taken(tmp_path, git_isolated,
                                                        monkeypatch):
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    monkeypatch.setattr(projectgit, "_copy_stamp", lambda: "pc 2026-12-15")
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"notes.md": "team\n"})
    assert ra.sync().ok
    b = tmp_path / "b"
    _write(b, "notes.md", "bench\n")
    _write(b, "notes (copy from pc 2026-12-15).md", "an older copy\n")
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    res = rb.sync()
    assert res.ok, res
    assert (b / "notes.md").read_text() == "team\n"
    assert (b / "notes (copy from pc 2026-12-15).md").read_text() == "an older copy\n"
    assert (b / "notes (copy from pc 2026-12-15 2).md").read_text() == "bench\n"


def test_is_readme_starter_matches_only_the_untouched_starter(tmp_path):
    from ferrodac.core.projects import Project, is_readme_starter
    p = Project.create(str(tmp_path / "p"), "Vacuum test")
    with open(p.ensure_readme(), "rb") as fh:
        assert is_readme_starter(fh.read())
    hint = "_Describe this project — what, why, and what you expect to see._"
    assert is_readme_starter(f"# X\r\n\r\n{hint}\r\n".encode())
    assert not is_readme_starter(f"# X\n\n{hint}\n\nOur chamber runs at 1e-6 mbar.\n")
    assert not is_readme_starter("# X\n\nThe team's real notes.\n")


def test_a_first_sync_that_fails_midway_leaves_no_merge_behind(tmp_path, git_isolated,
                                                               monkeypatch):
    """Saving this folder's copy fails (a full disk): the merge is undone — the
    folder is back on its own commit, no half-written copy, and the next sync can
    run (a folder left mid-merge would refuse every later sync)."""
    from ferrodac.core import projectgit
    from ferrodac.core.projectgit import ProjectRepo
    monkeypatch.setattr(projectgit, "_copy_stamp", lambda: "pc 2026-12-15")
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"notes.md": "team\n"})
    assert ra.sync().ok
    b = tmp_path / "b"
    _write(b, "notes.md", "bench\n")
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    real_open = open

    tried = []

    def full_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        if "copy from" in str(path):                              # only the saved copy
            tried.append(path)

            def write(_data):
                raise OSError(28, "No space left on device")
            fh.write = write
        return fh
    monkeypatch.setattr("builtins.open", full_open)
    res = rb.sync()
    monkeypatch.undo()
    assert tried and not res.ok and "No space left" in res.message, res
    assert not rb.in_conflict()
    assert (b / "notes.md").read_text() == "bench\n"               # ours, as committed
    assert not list(b.glob("notes (copy*"))
    monkeypatch.setattr(projectgit, "_copy_stamp", lambda: "pc 2026-12-15")
    res = rb.sync()                                                 # and it can go on
    assert res.ok and (b / "notes (copy from pc 2026-12-15).md").read_text() == "bench\n"
