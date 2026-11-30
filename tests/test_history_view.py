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
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui import history_view, tasks

    def no_lane(*_a, **_k):
        raise AssertionError("the run_task lane must not be used with a git queue")
    monkeypatch.setattr(tasks, "run_task", no_lane)
    monkeypatch.setattr(history_view.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Mine", True)))
    did = []
    worker_repo = types.SimpleNamespace(
        last_error=None, remote_url=lambda: "",
        push=lambda cred: (did.append("push") or (True, "Pushed.")),
        pull=lambda cred: (did.append("pull") or (True, "Up to date.")),
        commit=lambda msg, author=None: did.append(f"commit:{msg}") or "f" * 40)
    calls = []

    def run(path, fn, *, title, why="", on_done=None, on_error=None):
        calls.append(path)
        on_done(fn(worker_repo))                     # the queue hands fn a repo
    git_ops = types.SimpleNamespace(run=run)
    repo = ProjectRepo(str(tmp_path / "p"))
    dlg = history_view.HistoryDialog(repo, "P", None, git_ops=git_ops)
    try:
        dlg._push()
        assert dlg._result.text() == "✔ Pushed."
        dlg._pull()
        assert dlg._result.text() == "✔ Up to date."
        dlg._checkpoint()
        assert did == ["push", "pull", "commit:Mine"]
        assert calls == [repo.path] * 3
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
