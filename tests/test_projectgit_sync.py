"""ProjectRepo.sync — the one-call integrate-and-publish behind the automatic hub
project sync (DESIGN §8.2): commit pending, fetch, merge, push. What becomes of a file that
both sides have changed: core/gitmerge.py, and here what the user sees of it."""

import json
import os
import subprocess
import time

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


def test_both_benches_name_the_same_channel(tmp_path, git_isolated):
    """One name is in force, on both, and the other one is kept as a question: nobody's word is
    lost, and nothing waits for the answer. What only one of them named is simply there."""
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "source_names.json", '{"names": {"dev/p": "Chamber (b)", "dev/t": "Oven"}}\n')
    assert rb.sync().ok
    _write(a, "source_names.json", '{"names": {"dev/p": "Chamber (a)"}}\n')
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed and not res.copies, res
    [(rel, _what)] = res.asked
    text = (a / rel).read_text()
    assert rel == "source_names.json" and "Chamber (a)" in text and "Chamber (b)" in text
    names = json.loads(text)["names"]
    assert names["dev/p"] in ("Chamber (a)", "Chamber (b)") and names["dev/t"] == "Oven"
    res = rb.sync()
    assert res.ok and "source_names.json" in res.pulled and res.asked == [], res
    assert (b / "source_names.json").read_text() == text and ra.head() == rb.head()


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


def test_both_edit_the_same_files(tmp_path, git_isolated):
    """The project's settings are merged value by value and a document by its lines. Where the
    same line or a file of no known kind was changed on both sides, this PC's version stays and
    the other one goes to conflicts/. Nothing stops the sync."""
    bare = _bare(tmp_path)
    doc = "# P\n\none\n\ntwo\n"
    a, ra = _repo(tmp_path, "a", bare, {"project.json": '{"name": "P"}\n', "README.md": doc,
                                        "docs/plan.md": "base\n", "notes.txt": "base\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "project.json", '{"name": "P", "description": "by b"}\n')
    _write(b, "README.md", doc.replace("one", "one, says b"))
    _write(b, "docs/plan.md", "b's plan\n")
    _write(b, "notes.txt", "b notes\n")
    assert rb.sync().ok
    _write(a, "project.json", '{"name": "P, says a"}\n')
    _write(a, "README.md", doc.replace("two", "two, says a"))
    _write(a, "docs/plan.md", "a's plan\n")
    _write(a, "notes.txt", "a notes\n")
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed and res.message == "Merged. Pushed." and not res.asked, res
    assert json.loads((a / "project.json").read_text()) == {
        "name": "P, says a", "description": "by b"}
    assert (a / "README.md").read_text() == "# P\n\none, says b\n\ntwo, says a\n"
    assert (a / "docs/plan.md").read_text() == "a's plan\n"
    assert (a / "notes.txt").read_text() == "a notes\n"
    assert {rel: (a / copy).read_text() for rel, copy, _whose in res.copies} == {
        "docs/plan.md": "b's plan\n", "notes.txt": "b notes\n"}
    assert not ra.in_conflict() and not ra.is_dirty()
    assert {"project.json", "README.md"} <= set(res.pulled) and "notes.txt" not in res.pulled
    # History shows what has become of it
    merge = ra.log()[0]
    assert merge["message"].startswith("Merge branch") and any(
        "notes.txt" in line for line in merge["notes"]), merge
    assert not any("Bench:" in line for line in merge["notes"])
    # b gets the same, and hears of nothing: it is no news there
    res = rb.sync()
    assert res.ok and not res.pushed and not res.copies and rb.head() == ra.head()
    assert (b / "notes.txt").read_text() == "a notes\n"
    # the next merges do not make the copies again
    _write(b, "more.txt", "b\n")
    _write(a, "other.txt", "a\n")
    assert rb.sync().ok
    res = ra.sync()
    assert res.ok and not res.copies and len(list((a / "conflicts").rglob("*.*"))) == 2


def test_a_report_that_both_machines_produced(tmp_path, git_isolated, monkeypatch):
    """Build report on two machines writes the same files with different bytes. They can be made
    again, so there are no copies: the newest is on both benches, whoever merges."""
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n"})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "b", bare)
    _write(b, "reports/procedures/inst-1/ev-1/plot.png", "PNG from b\n")
    _write(b, "reports/procedures/inst-1/ev-1/result.json", '{"by": "b"}\n')
    monkeypatch.setenv("GIT_COMMITTER_DATE", "1766000000 +0000")
    assert rb.sync().ok
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _write(a, "reports/procedures/inst-1/ev-1/plot.png", "PNG from a\n")
    _write(a, "reports/procedures/inst-1/ev-1/result.json", '{"by": "a"}\n')
    res = ra.sync(author=("Ada", "ada@example.com"))
    assert res.ok and res.pushed and not res.copies, res
    assert (a / "reports/procedures/inst-1/ev-1/plot.png").read_text() == "PNG from a\n"
    assert not ra.in_conflict() and not ra.is_dirty()
    res = rb.sync()
    assert res.ok and not res.pushed, res
    assert (b / "reports/procedures/inst-1/ev-1/plot.png").read_text() == "PNG from a\n"
    assert "reports/procedures/inst-1/ev-1/plot.png" in res.pulled
    assert ra.head() == rb.head()


def test_a_folder_that_had_its_own_history_before_the_remote(tmp_path, git_isolated):
    """Sharing a project that others have already, or a cache from before there was a repository:
    two histories with nothing in common. The team's files stay for all of them, and this PC's
    work comes along beside them."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": '{"name": "team"}\n', "README.md": "a\n",
                                        "reports/a/plot.png": "A\n"})
    assert ra.sync().ok
    c = tmp_path / "cache"
    c.mkdir()
    _write(c, "project.json", '{"name": "mine"}\n')
    _write(c, "README.md", "c\n")
    _write(c, "reports/c/plot.png", "C\n")
    rc = ProjectRepo(str(c))
    assert rc.commit("Recorded run")
    rc.set_remote(str(bare))
    res = rc.sync()
    assert res.ok and res.pushed, res
    assert (c / "reports/a/plot.png").read_text() == "A\n"       # theirs arrived
    assert json.loads((c / "project.json").read_text())["name"] == "team"
    assert (c / "README.md").read_text() == "a\n"
    assert {(rel, (c / copy).read_text()) for rel, copy, _whose in res.copies} == {
        ("project.json", '{"name": "mine"}\n'), ("README.md", "c\n")}
    assert "reports/a/plot.png" in res.pulled
    res = ra.sync()
    assert res.ok and "reports/c/plot.png" in res.pulled and not res.pushed
    assert (a / "reports/c/plot.png").read_text() == "C\n"
    assert (a / "README.md").read_text() == "a\n"


def test_a_repository_of_another_project_is_refused(tmp_path, git_isolated):
    """A wrong address: two projects would become one, for everybody."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    _a, ra = _repo(tmp_path, "a", bare, {"project.json": json.dumps({"id": "a" * 32, "name": "A"})})
    assert ra.sync().ok
    b = tmp_path / "b"
    _write(b, "project.json", json.dumps({"id": "b" * 32, "name": "B"}))
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    for res in (rb.sync(), rb.pull()):
        assert not res.ok and "another project" in res.message and not res.raced, res
    assert os.listdir(b / "conflicts") if (b / "conflicts").exists() else True
    assert json.loads((b / "project.json").read_text())["name"] == "B"
    assert _origin_file(bare, "project.json") == json.dumps({"id": "a" * 32, "name": "A"})


def test_a_clone_with_only_the_newest_part_of_the_history(tmp_path, git_isolated,
                                                          monkeypatch):
    """Somebody has made it with ``--depth 1``, and fetches like that, too: the two sides seem to
    have nothing in common, as in a first sync. The rest is fetched then."""
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"project.json": "{}\n", "data.csv": "1\n"})
    for n in range(2, 5):
        _write(a, "data.csv", f"{n}\n")
        assert ra.sync().ok
    c = tmp_path / "c"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{bare}", str(c)], check=True)
    _write(a, "data.csv", "5\n")
    assert ra.sync().ok
    subprocess.run(["git", "-C", str(c), "fetch", "-q", "--depth", "1", "origin", "main"], check=True)
    rc = ProjectRepo(str(c))
    _write(c, "more.txt", "c\n")
    real = rc._remote_op
    monkeypatch.setattr(rc, "_remote_op", lambda *args, **kw: real(*args, **kw)
                        if "--unshallow" not in args else (False, "the server is gone"))
    res = rc.sync()
    assert not res.ok and "only the newest part of the history" in res.message
    assert "the server is gone" in res.message and (c / "data.csv").read_text() == "4\n"
    monkeypatch.undo()
    res = rc.sync()
    assert res.ok and res.pushed and not res.copies and (c / "data.csv").read_text() == "5\n", res
    assert len(rc.log()) >= 6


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


def test_what_a_sync_refuses(tmp_path, git_isolated):
    """Each with what the user can do about it."""
    from ferrodac.core.projectgit import ProjectRepo
    d = tmp_path / "p"
    d.mkdir()
    r = ProjectRepo(str(d))
    _write(d, "f.txt", "x\n")
    assert r.commit("one")
    assert r.sync().message == "Not synced: no remote is set, add one first"
    r.set_remote(str(_bare(tmp_path)))
    subprocess.run(["git", "-C", str(d), "checkout", "-q", "--detach"], check=True)
    assert "is not on a branch" in r.sync().message and "git checkout main" in r.pull().message
    subprocess.run(["git", "-C", str(d), "checkout", "-q", "main"], check=True)
    os.makedirs(d / ".git" / "rebase-merge", exist_ok=True)      # an unfinished rebase
    res = r.sync()
    assert not res.ok and "unresolved merge" in res.message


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


def test_a_first_sync_never_pushes_this_folders_files_over_the_teams(tmp_path, git_isolated):
    """A bench that never had git syncs for the first time against the team's repo: its starter
    README, an old channel label and a stale report must not replace the team's. The team's
    files win; this folder's are saved beside them and published, so nothing is lost, except the
    untouched starter README."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.syncnews import news
    bare = _bare(tmp_path)
    team = {"project.json": '{"name": "team"}\n', "README.md": "# P\n\nThe team's real notes.\n",
            "source_names.json": '{"names": {"k": "Chamber pressure"}}\n',
            "reports/r.csv": "team,1\n", "docs/notes.md": "team notes\n"}
    a, ra = _repo(tmp_path, "a", bare, team)
    assert ra.sync().ok
    b = tmp_path / "b"                                     # no .git: git was missing here
    mine = {"project.json": '{"name": "bench"}\n',
            "source_names.json": '{"names": {"k": "old label"}}\n', "reports/r.csv": "stale,0\n",
            "docs/notes.md": "bench notes\n"}
    for rel, text in mine.items():
        _write(b, rel, text)
    _write(b, "README.md", "# P\r\n\r\n_Describe this project — what, why, and what "
                           "you expect to see._\r\n")      # ensure_readme's (Windows)
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    res = rb.sync(author=("B", "b@example.com"))
    assert res.ok and res.pushed and res.message == "Merged. Pushed.", res
    for rel, text in team.items():                        # on origin, and here
        assert _origin_file(bare, rel) == text and (b / rel).read_text() == text
    assert {rel: _origin_file(bare, copy) for rel, copy, _whose in res.copies} == mine
    assert set(res.pulled) >= team.keys()
    assert news(res, str(b))[0].startswith(
        "There was another version of project.json already. It stays; this PC's is in conflicts/")
    assert not rb.in_conflict() and not rb.is_dirty()
    # from now on the folder shares history: what it changes is a change like any other
    res = ra.sync()
    assert res.ok and not res.copies and not res.pushed
    _write(b, "source_names.json", '{"names": {"k": "Chamber (b)"}}\n')
    assert rb.sync().message == "Pushed." and ra.sync().pulled == ["source_names.json"]


def test_is_readme_starter_matches_only_the_untouched_starter(tmp_path):
    from ferrodac.core.projects import Project, is_readme_starter
    p = Project.create(str(tmp_path / "p"), "Vacuum test")
    with open(p.ensure_readme(), "rb") as fh:
        assert is_readme_starter(fh.read())
    hint = "_Describe this project — what, why, and what you expect to see._"
    assert is_readme_starter(f"# X\r\n\r\n{hint}\r\n".encode())
    assert not is_readme_starter(f"# X\n\n{hint}\n\nOur chamber runs at 1e-6 mbar.\n")
    assert not is_readme_starter("# X\n\nThe team's real notes.\n")


def test_a_first_sync_that_fails_midway_changes_nothing(tmp_path, git_isolated, monkeypatch):
    """The disk is full: the folder is as it was, and the next sync can run."""
    from ferrodac.core import gitput
    from ferrodac.core.projectgit import ProjectRepo
    bare = _bare(tmp_path)
    a, ra = _repo(tmp_path, "a", bare, {"notes.md": "team\n"})
    assert ra.sync().ok
    b = tmp_path / "b"
    _write(b, "notes.md", "bench\n")
    rb = ProjectRepo(str(b))
    rb.set_remote(str(bare))
    monkeypatch.setattr(gitput.shutil, "disk_usage", lambda _p: type("U", (), {"free": 1000})())
    res = rb.sync()
    monkeypatch.undo()
    assert not res.ok and not res.raced
    assert "there is not enough room on the disk of the project" in res.message, res
    assert not rb.in_conflict() and sorted(os.listdir(b)) == [".git", ".gitignore", "notes.md"]
    assert (b / "notes.md").read_text() == "bench\n"
    res = rb.sync()                                                 # and it can go on
    [(_rel, copy, _whose)] = res.copies
    assert res.ok and (b / copy).read_text() == "bench\n"
    assert (b / "notes.md").read_text() == "team\n"


def test_what_a_sync_costs(tmp_path, git_isolated, monkeypatch, record_property):
    """How many git processes, and how long: a process takes 2 ms on Linux and 20 to 50 on
    Windows, where every bench syncs every two minutes. The time is only printed (at the end of
    the test run), as it says more about the machine."""
    started, real = [], subprocess.Popen.__init__

    def popen(self, args, *more, **kw):
        started.append(args)
        real(self, args, *more, **kw)

    def sync(repo, what, at_most):
        del started[:]
        t = time.perf_counter()
        res = repo.sync()
        took = time.perf_counter() - t
        assert res.ok, res.message
        record_property("measured", f"a sync {what}: {took:.2f} s, {len(started)} git processes")
        assert len(started) <= at_most, started
        return res
    bare = _bare(tmp_path)
    notes = {f"docs/{i}.md": f"{i}\n" * 20 for i in range(50)}
    a, ra = _repo(tmp_path, "A", bare, {"project.json": "{}\n", "docs/both.md": "1\n2\n3\n4\n5\n",
                                        **notes})
    assert ra.sync().ok
    b, rb = _clone(tmp_path, "B", bare)
    assert rb.sync().ok
    monkeypatch.setattr(subprocess.Popen, "__init__", popen)
    sync(rb, "with nothing to do", 14)
    _write(a, "docs/1.md", "new\n")
    sync(ra, "that publishes a file", 28)
    assert sync(rb, "that brings a file", 28).pulled == ["docs/1.md"]
    _write(a, "docs/both.md", "A\n2\n3\n4\n5\n")
    assert ra.sync().ok
    _write(b, "docs/both.md", "1\n2\n3\n4\nB\n")
    sync(rb, "after which a file has the changes of both sides", 48)
    assert (b / "docs" / "both.md").read_text(encoding="utf-8") == "A\n2\n3\n4\nB\n"
