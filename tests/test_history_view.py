"""History dialog (project git, DESIGN §8.2): Pull records pending work as a
'Before pull' commit first, a refused checkpoint says why, and a busy git lane is
reported instead of leaving the label stuck on 'Pulling…'. Offscreen Qt, offline."""
import subprocess
import types

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui

BUSY = "Busy — another git operation is running."


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    """git with no user/system config (stock behaviour, no ~/.gitconfig surprises)."""
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


@pytest.fixture
def sync_tasks(monkeypatch):
    """No app TaskRunner → run_task runs the op synchronously (its documented
    fallback), so the dialog's result label is final when the call returns."""
    from ferrodac.ui import tasks
    monkeypatch.setattr(tasks, "_default_runner", None)


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def test_pull_takes_a_file_written_while_it_fetches(qapp, tmp_path, git_isolated,
                                                    sync_tasks, monkeypatch):
    """A hub record (or a document) written between 'Before pull' and the merge is
    committed too and the pull goes on. It said "Your local changes … would be
    overwritten by merge"."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "f.txt").write_text("one\n2\n3\n4\n5\n")
    assert ra.commit("first")
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    (b / "f.txt").write_text("one\n2\n3\n4\ntheirs\n")
    assert rb.commit("from b") and rb.push()[0]
    real, done = ra._remote_op, []

    def op(*args, **kw):
        if args[0] == "fetch" and not done:
            done.append(1)
            (a / "f.txt").write_text("mine\n2\n3\n4\n5\n")
        return real(*args, **kw)
    monkeypatch.setattr(ra, "_remote_op", op)
    dlg = HistoryDialog(ra, "P", None, author=("Ada Lovelace", "ada@example.com"))
    try:
        dlg._pull()
        assert dlg._result.text().startswith("✔"), dlg._result.text()
        assert (a / "f.txt").read_text() == "mine\n2\n3\n4\ntheirs\n"
        assert "Ada Lovelace" in _git(a, "log", "--format=%an %s", "--grep=Before pull")
    finally:
        dlg.close()


def test_the_first_pull_backs_the_project_up(qapp, tmp_path, git_isolated, sync_tasks):
    """A Pull merges like a sync, so it is not the first to do so without the backup
    (DESIGN §8.2, the backup floor). A backup that fails: nothing is pulled, and the
    dialog says why."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "f.txt").write_text("one\n")
    assert ra.commit("first")
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    (b / "g.txt").write_text("theirs\n")
    assert rb.commit("from b") and rb.push()[0]
    (a / "f.txt").write_text("not committed yet\n")
    data = tmp_path / "data"
    data.write_text("a file where the backup folder should be\n")
    dlg = HistoryDialog(ra, "P", None, backup={
        "backup_dir": str(data / "pre-1.5.0"), "backup_name": "P-p1"})
    try:
        dlg._pull()
        said = dlg._result.text()
        assert said.startswith("✕ Not pulled: the backup before this version's first sync "
                               "failed: cannot create "), said
        assert not (a / "g.txt").exists() and ra.backup_due()
        data.unlink()
        dlg._pull()
        said = dlg._result.text()
        [bundle] = (data / "pre-1.5.0").glob("P-p1-*.bundle")
        assert said.startswith("✔") and (a / "g.txt").exists(), said
        assert f"\nThe project was backed up before this version's first sync: {bundle};" \
            in said, said
        assert _git(a, "show", f"{ra.backup()['tag']}:f.txt") == "not committed yet"
        dlg._pull()                                     # once
        assert "backed up" not in dlg._result.text()
        assert len(list((data / "pre-1.5.0").iterdir())) == 1
    finally:
        dlg.close()


def test_pull_commits_pending_changes_first(qapp, tmp_path, git_isolated, sync_tasks):
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a = tmp_path / "a"
    a.mkdir()
    ra = ProjectRepo(str(a))
    (a / "f.txt").write_text("one\n")
    assert ra.commit("first")
    ra.set_remote(str(bare))
    assert ra.push()[0]
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    (b / "g.txt").write_text("two\n")
    assert rb.commit("from b")
    assert rb.push()[0]

    (a / "f.txt").write_text("edited, not committed yet\n")      # pending local work
    dlg = HistoryDialog(ra, "P", None, author=("Ada Lovelace", "ada@example.com"))
    try:
        dlg._pull()
        assert dlg._result.text().startswith("✔"), dlg._result.text()
        msgs = [h["message"] for h in ra.log()]
        assert "Before pull" in msgs and "from b" in msgs
        assert not ra.is_dirty()
        assert (a / "f.txt").read_text() == "edited, not committed yet\n"
        assert (a / "g.txt").read_text() == "two\n"
    finally:
        dlg.deleteLater()


def test_a_pull_says_what_has_become_of_a_file_and_the_history_too(
        qapp, tmp_path, git_isolated, sync_tasks):
    """Both have changed a table. Below the result stands what there is to know, also when a
    part of it failed, and the list has it below the merge."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    from ferrodac.ui.syncnews import news
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    (a / "table.csv").write_text("1\n")
    ra = ProjectRepo(str(a))
    ra.set_remote(str(bare))
    assert ra.sync().ok
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    (b / "table.csv").write_text("theirs\n")
    assert ProjectRepo(str(b)).sync().ok
    (a / "table.csv").write_text("mine\n")
    dlg = HistoryDialog(ra, "P", None, on_pulled=lambda res: news(res, str(a)))
    try:
        dlg._pull()
        [copy] = (a / "conflicts").iterdir()
        ok, said = dlg._result.text().split("\n")
        assert ok == "✔ Merged." and said.endswith(f"is in conflicts/{copy.name}.")
        first = dlg._list.item(0).text().split("\n")
        assert "Merge branch" in first[0] and any("table.csv" in line for line in first[1:])
        assert not any("ferroDAC-Version" in line for line in first)
        assert "\n" not in dlg._list.item(1).text()
        dlg._pull()                                     # once
        assert dlg._result.text() == "✔ Up to date."
        assert _git(bare, "log", "-1", "--format=%s") == "Synced with hub"  # nothing was pushed
        assert len(_git(bare, "log", "--format=%H").split()) == 2
    finally:
        dlg.deleteLater()


def test_checkpoint_refused_mid_merge_says_why(qapp, tmp_path, git_isolated,
                                               monkeypatch, sync_tasks):
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui import history_view
    p = tmp_path / "p"
    p.mkdir()
    repo = ProjectRepo(str(p))
    (p / "layout.json").write_text("base\n")
    assert repo.commit("base")
    _git(p, "checkout", "-q", "-b", "other")
    (p / "layout.json").write_text("other\n")
    assert repo.commit("other")
    _git(p, "checkout", "-q", "main")
    (p / "layout.json").write_text("mine\n")
    assert repo.commit("mine")
    subprocess.run(["git", "-C", str(p), "merge", "other"], capture_output=True)
    assert repo.in_conflict()
    head = _git(p, "rev-parse", "HEAD")

    monkeypatch.setattr(history_view.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Checkpoint", True)))
    dlg = history_view.HistoryDialog(repo, "P", None)
    try:
        dlg._checkpoint()
        assert dlg._result.text().startswith("✕") and "merge" in dlg._result.text()
        assert _git(p, "rev-parse", "HEAD") == head
    finally:
        dlg.deleteLater()


def test_busy_git_lane_is_reported(qapp, tmp_path, monkeypatch):
    """The exclusive 'project-git-sync' lane rejects a second op (run_task → None):
    the label says so instead of staying on 'Pulling…' forever."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui import history_view, tasks
    calls = []

    def busy_run(fn, **kw):
        calls.append(kw)
        return None                                  # on_busy="reject" → rejected
    monkeypatch.setattr(tasks, "_default_runner", types.SimpleNamespace(run=busy_run))
    monkeypatch.setattr(history_view.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Checkpoint", True)))
    dlg = history_view.HistoryDialog(ProjectRepo(str(tmp_path / "p")), "P", None)
    try:
        for op in (dlg._pull, dlg._push, dlg._checkpoint):
            dlg._result.setText("")
            op()
            assert dlg._result.text() == BUSY, op.__name__
        assert len(calls) == 3
        assert all(kw.get("exclusive") == "project-git-sync" for kw in calls)
    finally:
        dlg.deleteLater()


def test_dialog_routes_git_through_the_app_queue(qapp, tmp_path, monkeypatch):
    """Given the app's GitOpQueue, Push / Pull / Checkpoint queue on the project's repo
    (serialized with the app's own commits) instead of the 'project-git-sync' lane."""
    from ferrodac.core.projectgit import ProjectRepo, SyncResult
    from ferrodac.ui import history_view, tasks

    def no_lane(*_a, **_k):
        raise AssertionError("the run_task lane must not be used with a git queue")
    monkeypatch.setattr(tasks, "run_task", no_lane)
    monkeypatch.setattr(history_view.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Mine", True)))
    did = []
    worker_repo = types.SimpleNamespace(
        last_error=None, remote_url=lambda: "", did=SyncResult(True, "", pulled=["late.csv"]),
        push=lambda cred: (did.append("push") or (True, "Pushed.")),
        pull=lambda cred, **kw: (did.append("pull") or SyncResult(True, "Up to date.")),
        commit=lambda msg, author=None: did.append(f"commit:{msg}") or "f" * 40)
    calls = []

    def run(path, fn, *, title, why="", on_done=None, on_error=None):
        calls.append(path)
        on_done(fn(worker_repo))                     # the queue hands fn a repo
    git_ops = types.SimpleNamespace(run=run)
    repo = ProjectRepo(str(tmp_path / "p"))
    took = []
    dlg = history_view.HistoryDialog(repo, "P", None, git_ops=git_ops, on_pulled=took.append)
    try:
        dlg._push()
        assert dlg._result.text() == "✔ Pushed." and not took
        dlg._pull()
        assert dlg._result.text() == "✔ Up to date."
        dlg._checkpoint()
        assert did == ["push", "pull", "commit:Mine"]
        assert calls == [repo.path] * 3
        # the app hears what came: of a pull, and of a commit that has finished a merge
        assert [res.pulled for res in took] == [[], ["late.csv"]]
    finally:
        dlg.deleteLater()


def test_set_remote_refuses_an_invalid_url(qapp, tmp_path, monkeypatch, git_isolated):
    """'Set remote…' with an option/helper URL warns and changes nothing — not the
    repo's origin, not the (shared) project record; a local path is still allowed
    for a user-typed remote and is persisted as before."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui import history_view
    typed = {"url": "--upload-pack=touch pwned"}
    monkeypatch.setattr(history_view.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: (typed["url"], True)))
    warnings = []
    monkeypatch.setattr(history_view.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: warnings.append(a[1:3])))
    changed = []
    repo = ProjectRepo(str(tmp_path / "p"))
    dlg = history_view.HistoryDialog(repo, "P", None, on_remote_changed=changed.append)
    try:
        dlg._set_remote()
        assert len(warnings) == 1 and warnings[0][0] == "Invalid remote"
        assert warnings[0][1]                            # the reason is shown
        assert changed == [] and repo.remote_url() == ""

        typed["url"] = str(tmp_path / "remote.git")      # a local path: allowed here
        dlg._set_remote()
        assert len(warnings) == 1
        assert changed == [typed["url"]] and repo.remote_url() == typed["url"]
    finally:
        dlg.deleteLater()


def test_dialog_shows_the_automatic_sync_line_and_follows_it(qapp, tmp_path, git_isolated):
    """Never silent: why a project does not sync (or fails to) is on the History
    dialog, re-read when the sync state changes."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    p = tmp_path / "p"
    p.mkdir()
    line = ["Automatic sync with the hub: failing — Not synced: the hub did not hand "
            "out the git credential. Next try in 5 min."]
    dlg = HistoryDialog(ProjectRepo(str(p)), "P", None, sync_status=lambda: line[0])
    try:
        assert not dlg._sync_lbl.isHidden() and dlg._sync_lbl.text() == line[0]
        line[0] = "Automatic sync with the hub: on — last synced at 14:02: Up to date."
        dlg.refresh_sync()
        assert dlg._sync_lbl.text() == line[0]
        line[0] = ""
        dlg.refresh_sync()
        assert dlg._sync_lbl.isHidden()
    finally:
        dlg.deleteLater()


def test_dialog_opens_without_git(qapp, tmp_path, monkeypatch):
    """A PC without git: the dialog opens and says so (it used to raise
    FileNotFoundError out of refresh())."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    p = tmp_path / "p"
    (p / ".git").mkdir(parents=True)                      # a repo from when git was there
    empty = tmp_path / "no-git-here"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    dlg = HistoryDialog(ProjectRepo(str(p)), "P", None,
                        sync_status=lambda: "Project history and the hub file sync are "
                                            "off: git is not installed.")
    try:
        assert dlg._remote_lbl.text() == "Remote: unknown — git does not run here"
        assert "git is not installed" in dlg._sync_lbl.text()
    finally:
        dlg.deleteLater()


def test_app_history_dialog_carries_the_sync_line_and_opens_without_git(
        qapp, make_window, tmp_path, monkeypatch):
    import time

    from ferrodac.core.gitbin import GIT_MISSING, GitProbe
    w = make_window()
    end = time.monotonic() + 10                           # the startup probe lands first
    while w._project_sync._git is None and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.01)
    assert w._project_sync._git is not None and w._project_sync._git.ok
    w._project_sync.set_git(GitProbe(False, error=GIT_MISSING))
    empty = tmp_path / "no-git-here"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    w._open_history()                                     # no FileNotFoundError
    dlg = w._history_dialog
    assert dlg is not None
    assert dlg._sync_lbl.text() == ("Project history and the hub file sync are off: "
                                    "git is not installed.")
    w._project_sync.set_git(GitProbe(True, version="git version 2", path="/x/git"))
    assert dlg._sync_lbl.text() == ("Automatic sync with the hub: off — not a hub "
                                    "project.")
    dlg.close()
    w.close()


def test_app_history_dialog_sends_the_hub_token_only_to_the_hubs_repo(
        qapp, make_window, monkeypatch, git_isolated):
    """A manual push/pull of a remote set by hand (another host) uses this machine's
    own git credentials — the hub's token is never handed to it."""
    w = make_window()
    pid = w._project_mgr.active.id
    hub_url = f"https://hub.invalid/ferrodac/{pid}.git"
    monkeypatch.setattr(w.hub, "git_credential", lambda p: (hub_url, "ferrodac", "TOKEN"))
    repo = w._project_repo()
    repo.init()
    repo.set_remote("https://example.com/lab/data.git")
    w._open_history()
    dlg = w._history_dialog
    assert dlg is not None
    try:
        assert dlg._git_cred() is None                    # a remote set by hand
        repo.set_remote(hub_url)
        assert dlg._git_cred() == ("ferrodac", "TOKEN")   # the hub's own repo
    finally:
        dlg.close()
        w.close()
