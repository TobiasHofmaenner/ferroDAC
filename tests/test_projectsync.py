"""ProjectSyncService — the automatic hub project sync (DESIGN §8.2): what triggers
a sync, how it coalesces, backs off and reports. Real git repos (a bare "hub" repo
and clones), the app's GitOpQueue over a fake TaskRunner the test completes."""

import json
import os
import subprocess
import time
import types

import pytest

from ferrodac.core.projectgit import SyncResult

pytest.importorskip("qtpy")
pytestmark = pytest.mark.ui


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


class FakeRunner:
    """Records run() calls; the test completes them (on the test thread)."""

    def __init__(self):
        self.calls = []

    def run(self, fn, *, title, why="", exclusive="", on_busy="supersede",
            on_done=None, on_error=None, **_kw):
        call = types.SimpleNamespace(fn=fn, title=title, on_done=on_done,
                                     on_error=on_error, ended=False)
        self.calls.append(call)
        return call

    def pending(self):
        return [c for c in self.calls if not c.ended]

    def complete_all(self):
        n = 0
        while self.pending():
            c = self.pending()[0]
            c.ended = True
            c.on_done(c.fn(None))
            n += 1
        return n

    def fail_next(self, msg):
        c = self.pending()[0]
        c.ended = True
        c.on_error(msg)


class FakeManager:
    def __init__(self):
        self._p = {}
        self._remote = {}
        self.active = None

    def add(self, pid, path, name, remote=""):
        p = types.SimpleNamespace(id=pid, path=str(path), name=name)
        self._p[pid] = p
        if remote:
            self._remote[pid] = remote
        return p

    def is_on_hub(self, pid):
        return pid in self._remote

    def hub_git_remote(self, pid):
        return self._remote.get(pid, "")

    def get(self, pid):
        return self._p.get(pid)

    def projects(self):
        return list(self._p.values())


class FakeHub:
    def __init__(self):
        self.asked = []

    def git_credential(self, pid):
        self.asked.append(pid)
        return None                                   # a local remote needs none


def _pump(qapp, cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _bare(tmp_path):
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _rig(qapp, tmp_path, monkeypatch, connected=True, backup_dir=""):
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.gitqueue import GitOpQueue
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "COMMIT_DEBOUNCE_MS", 20)
    monkeypatch.setattr(ProjectSyncService, "SPREAD_S", 0.0)    # (its own test has it)
    bare = _bare(tmp_path)
    folder = tmp_path / "proj"
    folder.mkdir()
    (folder / "project.json").write_text("{}\n")
    repo = ProjectRepo(str(folder))
    assert repo.commit("first")
    mgr = FakeManager()
    proj = mgr.add("p1", folder, "Project One", remote=str(bare))
    mgr.active = proj
    other = tmp_path / "other"                            # another machine's clone
    runner = FakeRunner()
    ops = GitOpQueue(runner)
    hub = FakeHub()
    statuses, notices, synced = [], [], []
    kw = {"backup_dir": str(backup_dir)} if backup_dir else {}
    if backup_dir:                       # the backup keeps the store's free-space
        from ferrodac.store import retention   # floor: not the runner's disk size
        monkeypatch.setattr(retention, "FLOOR_BYTES", 1)
    svc = ProjectSyncService(ops, mgr, hub, identity=lambda: ("Ada", "ada@example.com"),
                             allow_local=True, **kw)
    svc.status.connect(statuses.append)
    svc.notice.connect(notices.append)
    svc.synced.connect(lambda pid, files: synced.append((pid, list(files))))
    svc.set_connected(connected)
    runner.complete_all()                                 # the connect-time sync
    return types.SimpleNamespace(svc=svc, runner=runner, mgr=mgr, hub=hub, repo=repo,
                                 folder=folder, bare=bare, other=other, statuses=statuses,
                                 notices=notices, synced=synced, ProjectRepo=ProjectRepo)


def test_connect_syncs_the_active_project_and_sets_its_remote(qapp, tmp_path, monkeypatch,
                                                              git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    assert r.repo.remote_url() == str(r.bare)             # the folder became a clone
    assert r.hub.asked == ["p1"]                          # credential fetched on the worker
    out = subprocess.run(["git", "-C", str(r.bare), "log", "--oneline"],
                         capture_output=True, text=True).stdout
    assert "first" in out                                 # and its history is up
    assert r.statuses and "changes published" in r.statuses[-1]
    assert r.synced == []                                 # nothing arrived


def test_after_commit_debounces_into_one_sync_and_arrivals_are_announced(
        qapp, tmp_path, monkeypatch, git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    # the other machine publishes a plot
    r.ProjectRepo.clone(str(r.bare), str(r.other), allow_local=True)
    ro = r.ProjectRepo(str(r.other))
    (r.other / "reports").mkdir()
    (r.other / "reports" / "plot.png").write_text("PNG\n")
    assert ro.sync().ok
    # here: a boundary commit, asked for three times within the debounce
    (r.folder / "notes.md").write_text("# notes\n")
    assert r.repo.commit("Edited documents")
    for _ in range(3):
        r.svc.after_commit("p1")
    assert not r.runner.pending()
    assert _pump(qapp, lambda: bool(r.runner.pending()))
    assert len(r.runner.pending()) == 1
    r.runner.complete_all()
    assert r.synced == [("p1", ["reports/plot.png"])]
    assert (r.folder / "reports" / "plot.png").read_text() == "PNG\n"
    assert "1 file arrived" in r.statuses[-1] and "changes published" in r.statuses[-1]
    assert ro.sync().pulled == ["notes.md"]               # and ours reached them


def test_asset_missing_syncs_once_per_cooldown_and_idles_when_nothing_comes(
        qapp, tmp_path, monkeypatch, git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    assert r.svc.asset_missing("p1", "reports/x.png")
    assert not r.svc.asset_missing("p1", "reports/x.png")   # within the cooldown
    assert len(r.runner.pending()) == 1
    r.runner.complete_all()
    assert r.synced == []                                 # nothing arrived → long idle cooldown
    assert not r.svc.asset_missing("p1", "reports/x.png")
    r.svc._asset_until.clear()                            # time passes
    assert r.svc.asset_missing("p1", "reports/x.png")
    r.runner.complete_all()


def test_requests_while_in_flight_run_once_more_afterwards(qapp, tmp_path, monkeypatch,
                                                           git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    assert r.svc.touch("p1", "activate")
    assert r.svc.in_flight("p1")
    assert r.svc.touch("p1", "activate")                  # coalesced
    assert len(r.runner.pending()) == 1
    r.runner.complete_all()
    assert _pump(qapp, lambda: bool(r.runner.pending()))  # the follow-up sync
    r.runner.complete_all()
    assert not r.svc.in_flight("p1")
    # the cadence nudge respects the cooldown; activation does not
    assert not r.svc.touch("p1", "period")
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()


def test_the_sync_asked_for_again_ends_with_its_service(qapp, tmp_path, monkeypatch,
                                                        git_isolated):
    """The follow-up sync queued when an in-flight one ends belongs to its service:
    once the service is deleted (its window closed) it asks for nothing. It used to
    run anyway, on the deleted object, inside whatever processed events next: under
    pytest-xdist that was a later test on the same worker, failing with 'Signal
    source has been deleted'."""
    from qtpy.QtCore import QCoreApplication, QEvent
    r = _rig(qapp, tmp_path, monkeypatch)
    assert r.svc.touch("p1", "activate")
    assert r.svc.touch("p1", "activate")                  # asked for again in flight
    r.runner.complete_all()                               # the follow-up is now queued
    r.svc.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(5):
        qapp.processEvents()                              # raised RuntimeError before
    assert r.runner.pending() == []


def test_the_syncs_waiting_for_a_slot_end_with_their_service(qapp, tmp_path,
                                                             monkeypatch, git_isolated):
    """The syncs waiting for a free slot are started on the next event-loop turn: that
    call belongs to the service too. Deleted first (its window closed), nothing starts:
    it used to start a git op on the deleted service and then raise 'Signal source has
    been deleted' in whatever processed events next."""
    from qtpy.QtCore import QCoreApplication, QEvent
    r = _rig(qapp, tmp_path, monkeypatch)
    for pid in ("q1", "q2", "q3"):
        (tmp_path / pid).mkdir()
        r.mgr.add(pid, tmp_path / pid, pid, remote=str(r.bare))
        assert r.svc.touch(pid, "records")
    assert r.svc._waiting == ["q3"]                       # both slots taken
    r.runner.complete_all()                               # q1 + q2 done: q3 is queued
    calls = len(r.runner.calls)
    r.svc.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(5):
        qapp.processEvents()                              # raised RuntimeError before
    assert len(r.runner.calls) == calls                   # no git op on a deleted service


def test_nothing_happens_without_a_remote_or_a_link(qapp, tmp_path, monkeypatch,
                                                    git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch, connected=False)
    assert not r.runner.calls                             # no connect-time sync
    assert not r.svc.after_commit_path(str(r.folder)) and not r.runner.pending()
    assert not r.svc.touch("p1", "activate") and not r.svc.asset_missing("p1")
    local = r.mgr.add("p2", tmp_path / "local", "Local only")
    r.svc.set_connected(True)
    r.runner.complete_all()
    assert not r.svc.eligible("p2") and not r.svc.touch("p2", "activate")
    assert r.svc.project_id_for(str(r.folder)) == "p1" and r.svc.project_id_for("/nope") == ""
    assert local.id == "p2"


def test_a_failure_backs_off_is_reported_once_and_a_new_link_retries(
        qapp, tmp_path, monkeypatch, git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    r.mgr._remote["p1"] = str(tmp_path / "gone.git")      # the remote vanished
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    assert len(r.statuses) == 2 and r.statuses[-1].startswith("Project sync: ")
    assert not r.svc.touch("p1", "activate")              # backing off
    assert not r.svc.after_commit("p1") and not r.runner.pending()
    r.svc.set_connected(False)
    r.mgr._remote["p1"] = str(r.bare)
    r.svc.set_connected(True)                             # a fresh link forgets the failure
    assert len(r.runner.pending()) == 1
    r.runner.complete_all()
    assert not r.svc.in_flight("p1")
    # a worker-level failure (the queue's on_error) is handled the same way
    r.svc._fail_until.clear()
    assert r.svc.touch("p1", "activate")
    r.runner.fail_next("git exploded")
    assert r.statuses[-1] == "Project sync: git exploded"
    assert not r.svc.touch("p1", "activate")


def _colleague_pushes(r, rel, text):
    if not r.other.exists():
        r.ProjectRepo.clone(str(r.bare), str(r.other), allow_local=True)
    ro = r.ProjectRepo(str(r.other))
    (r.other / rel).write_text(text)
    assert ro.sync().ok


def test_a_write_during_a_sync_is_no_error_for_the_user(qapp, tmp_path, monkeypatch,
                                                        git_isolated, caplog):
    """A rename written while the sync merges: synced, nothing said but what a sync always
    says; the log has the retry."""
    from ferrodac.core.gitput import GitPut
    r = _rig(qapp, tmp_path, monkeypatch)
    _colleague_pushes(r, "project.json", '{"description": "theirs"}\n')
    put, wrote = GitPut.put, []

    def spy(self, plan, *a, **kw):
        if not wrote:
            wrote.append(1)
            (r.folder / "project.json").write_text('{"name": "mine"}\n')
        return put(self, plan, *a, **kw)
    monkeypatch.setattr(GitPut, "put", spy)
    r.statuses.clear()
    caplog.set_level("INFO", "ferrodac")
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    assert r.svc.synced_this_session("p1") and not r.svc.last_error("p1")
    assert r.svc.attention("p1") == ("", "") and not r.svc.deferred("p1")
    assert len(r.statuses) == 1 and "synced with the hub" in r.statuses[0], r.statuses
    assert r.notices == [] and "merged again 1 time" in caplog.text
    ro = r.ProjectRepo(str(r.other))
    assert ro.sync().ok
    for folder in (r.folder, r.other):
        assert json.loads((folder / "project.json").read_text()) == {
            "name": "mine", "description": "theirs"}


def test_a_sync_that_somebody_is_in_the_way_of_runs_again_in_seconds(
        qapp, tmp_path, monkeypatch, git_isolated):
    """Another git program is at work in the folder: no error and no back-off, the sync is
    armed again for a few seconds later and then succeeds. The user is told once when it
    happens three times in a row; it is still retried."""
    r = _rig(qapp, tmp_path, monkeypatch)
    _colleague_pushes(r, "project.json", '{"v": 2}\n')
    (r.folder / "mine.txt").write_text("x")
    lock = r.folder / ".git" / "index.lock"
    lock.write_text("")
    r.statuses.clear()
    r.svc._defer("p1", 25.0)                              # a nudge armed one for later
    assert r.svc.sync("p1", "test")
    r.svc._defer("p1", 25.0)                              # … and another meanwhile
    r.runner.complete_all()
    timer = r.svc._deferred["p1"]
    assert r.svc.deferred("p1") and 0 < timer.remainingTime() <= 5500   # (a coarse timer)
    assert r.statuses == [] and not r.svc.last_error("p1")
    assert r.svc.attention("p1") == ("", "")
    assert "runs again in a few seconds" in r.svc.describe("p1")
    for n in (2, 3, 4):
        timer.timeout.emit()                              # its time has come
        r.runner.complete_all()
        assert r.svc.deferred("p1"), n
        assert len(r.statuses) == (0 if n == 2 else 1), (n, r.statuses)
    assert r.statuses == ["Project sync: Not synced: another git program is working in this "
                          "folder"]
    assert 5500 < timer.remainingTime() <= 33000
    assert "another git program is working" in r.svc.attention("p1")[0]
    assert "Next try in a few seconds" in r.svc.describe("p1")
    lock.unlink()                                         # it has finished
    timer.timeout.emit()
    r.runner.complete_all()
    assert not r.svc.last_error("p1") and r.svc.attention("p1") == ("", "")
    assert not r.svc.deferred("p1") and "last synced at" in r.svc.describe("p1")


@pytest.mark.parametrize("end", ["outrun", "push fails"])
def test_a_sync_that_fails_after_a_merge_still_announces_the_files(
        qapp, tmp_path, monkeypatch, git_isolated, end):
    """The colleague's project.json was merged, then another git program was in the way, or the
    push failed: the app hears of the file all the same, once. It kept the old one in memory,
    and the next rename here wrote that back."""
    r = _rig(qapp, tmp_path, monkeypatch)
    _colleague_pushes(r, "project.json", '{"name": "renamed"}\n')
    (r.folder / "mine.md").write_text("x\n")
    op, lock = r.ProjectRepo._remote_op, r.folder / ".git" / "index.lock"

    def remote(repo, *args, **kw):
        if args[0] == "push" and repo.path == str(r.folder):
            if end == "push fails":
                return False, "fatal: unable to access the hub"
            if not lock.exists():
                _colleague_pushes(r, "shared.md", "2\n")
                (r.folder / "mine.md").write_text("y\n")
                lock.write_text("")
        return op(repo, *args, **kw)
    monkeypatch.setattr(r.ProjectRepo, "_remote_op", remote)
    r.synced.clear()
    # what the app does with the files asks for another sync: that one comes afterwards
    r.svc.synced.connect(lambda pid, _files: r.svc.touch(pid, "activate"))
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    assert r.synced == [("p1", ["project.json"])]
    assert (r.svc.in_flight("p1"), r.svc.deferred("p1"), bool(r.svc.last_error("p1"))) == \
        ((False, True, False) if end == "outrun" else (False, False, True))
    monkeypatch.undo()
    lock.unlink(missing_ok=True)
    r.svc._fail_until.clear()
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    assert not r.svc.last_error("p1")
    assert not any("project.json" in files for _pid, files in r.synced[1:])


def test_a_failure_after_an_outrun_sync_backs_off_as_ever(qapp, tmp_path, monkeypatch,
                                                          git_isolated):
    from ferrodac.core.projectgit import SyncResult
    r = _rig(qapp, tmp_path, monkeypatch)
    r.statuses.clear()
    assert r.svc.sync("p1", "test")
    call = r.runner.pending()[0]
    call.ended = True
    call.on_done(SyncResult(False, "Not synced: x is still being written here.",
                            backup="backed up first: x.bundle", raced=True, retried=3))
    assert r.statuses == ["Project One: backed up first: x.bundle"]    # said once
    assert r.svc.deferred("p1")
    assert r.svc.sync("p1", "test")                       # not backing off
    r.runner.fail_next("Not synced: no network")
    assert r.statuses[-1] == "Project sync: Not synced: no network"
    assert not r.svc.sync("p1", "test") and "Next try in 5 min" in r.svc.describe("p1")


def test_window_turns_a_hub_project_cache_into_a_clone_and_pulls_a_plot(
        qapp, make_window, tmp_path, git_isolated):
    """End to end through the real app: a hub project's cache folder gets the
    record's git remote, publishes its history, and a document's broken image makes
    it fetch the plot another machine committed — then the doc views reload."""
    from ferrodac.core.projectgit import ProjectRepo
    w = make_window()
    bare = _bare(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    ro = ProjectRepo(str(other))
    (other / "reports").mkdir()
    (other / "reports" / "plot.png").write_text("PNG\n")
    assert ro.commit("procedure Pump-down: plot")
    ro.set_remote(str(bare))
    assert ro.sync().ok
    mgr = w._project_mgr
    rec = {"id": "f" * 32, "name": "Shared", "version": 3, "git_remote": str(bare),
           "sources": [], "windows": [], "layouts": {}}
    hp = mgr.apply_hub_record(rec)
    assert hp is not None and mgr.is_on_hub(hp.id)
    w._project_sync._allow_local = True                   # a file:// "hub" repo
    w._on_hub_link("connected", "")                       # the link is up
    assert w._project_sync.connected
    arrived = []
    w._project_sync.synced.connect(lambda pid, files: arrived.append((pid, list(files))))
    w._switch_project(hp.id)                              # activation → sync
    assert _pump(qapp, lambda: not w._project_sync.in_flight(hp.id), 20.0)
    repo = ProjectRepo(hp.path)
    assert repo.remote_url() == str(bare)
    assert (pathlib_path(hp.path) / "reports" / "plot.png").read_text() == "PNG\n"
    assert arrived and arrived[0][0] == hp.id and "reports/plot.png" in arrived[0][1]
    # what arrives is shown: the document views reload their images
    reloaded = []
    saved_view = w._docs_view
    w._docs_view = types.SimpleNamespace(assets_changed=lambda: reloaded.append(1))
    try:
        w._on_project_synced(hp.id, ["reports/plot.png"])
    finally:
        w._docs_view = saved_view
    assert reloaded == [1]
    # the cache's own files went up, so the other machine gets them
    assert "project.json" in ro.sync().pulled
    # a broken image in a document asks for another sync (cooldown-limited)
    w._project_sync._asset_until.clear()
    assert w._doc_asset_missing("reports/later.png") is None
    assert w._project_sync.in_flight(hp.id)
    assert _pump(qapp, lambda: not w._project_sync.in_flight(hp.id), 20.0)
    w.close()


def pathlib_path(p):
    import pathlib
    return pathlib.Path(p)


# -- never silent (1.4.x): git missing, no credential, deferred nudges ----------------

def _no_git(monkeypatch, tmp_path):
    """This process can no longer find git (a lab PC without it)."""
    empty = tmp_path / "no-git-here"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))


def test_a_missing_git_turns_sync_off_with_the_reason_and_a_chip(
        qapp, tmp_path, monkeypatch, git_isolated):
    from ferrodac.core.gitbin import GIT_MISSING, GitProbe
    from ferrodac.ui.projectsync import ProjectSyncChip
    r = _rig(qapp, tmp_path, monkeypatch)
    chip = ProjectSyncChip(r.svc, lambda: "p1")
    assert chip.isHidden() and r.svc.eligible("p1")
    r.svc.set_git(GitProbe(False, error=GIT_MISSING))     # the startup probe's answer
    why = r.svc.eligible("p1")
    assert not why and why.reason == GIT_MISSING
    assert not r.svc.touch("p1", "activate") and not r.runner.pending()
    assert not chip.isHidden()
    assert chip.text() == "⚠ Project file sync is off: git is not installed"
    assert "need git" in chip.toolTip()
    assert r.svc.describe("p1") == ("Project history and the hub file sync are off: "
                                    "git is not installed.")
    r.svc.set_git(GitProbe(True, version="git version 2.99", path="/usr/bin/git"))
    assert chip.isHidden() and r.svc.eligible("p1")


def test_git_vanishing_mid_session_reports_git_is_not_installed(
        qapp, tmp_path, monkeypatch, git_isolated):
    """Not '[Errno 2] No such file or directory' (the lab PC's '[WinError 2]'), and
    the failure stays on the chip and in the History line until a sync succeeds."""
    from ferrodac.ui.projectsync import ProjectSyncChip
    r = _rig(qapp, tmp_path, monkeypatch)
    chip = ProjectSyncChip(r.svc, lambda: "p1")
    _no_git(monkeypatch, tmp_path)
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    assert r.statuses[-1] == "Project sync: git is not installed"
    assert r.svc.last_error("p1") == "git is not installed"
    assert chip.text() == "⚠ Project sync failing: git is not installed"
    assert r.svc.describe("p1").startswith(
        "Automatic sync with the hub: failing — git is not installed. Next try in 5 min")
    monkeypatch.undo()                                    # git is back …
    r.svc._fail_until.clear()                             # … and the backoff is over
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    assert not r.svc.last_error("p1") and chip.isHidden()
    assert r.svc.describe("p1").startswith("Automatic sync with the hub: on — last synced")


def test_a_hub_repo_is_never_synced_without_the_hub_credential(
        qapp, tmp_path, monkeypatch, git_isolated):
    """The hub link is up and the record names the hub's repo, but no credential
    came (the hub did not answer): skip and say so — git used to run without it
    and fail as a misleading 'could not read Username'."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import NO_CREDENTIAL
    r = _rig(qapp, tmp_path, monkeypatch)
    pid = "c5560ed5" + "0" * 24
    folder = tmp_path / "hubproj"
    folder.mkdir()
    r.mgr.add(pid, folder, "Hub", remote=f"https://hub.invalid/ferrodac/{pid}.git")
    ran = []
    monkeypatch.setattr(ProjectRepo, "sync", lambda self, *a, **k: ran.append(a))
    assert r.svc.touch(pid, "activate")
    r.runner.complete_all()
    assert ran == []                                      # git never went out
    assert r.hub.asked[-1] == pid
    assert r.svc.last_error(pid) == NO_CREDENTIAL
    assert r.statuses[-1] == f"Project sync: {NO_CREDENTIAL}"
    r.mgr.active = r.mgr.get(pid)                         # the chip shows the open project
    assert r.svc.attention(pid)[0] == ("Project sync failing: the hub did not hand out "
                                       "the git credential for this project's repo…")
    assert NO_CREDENTIAL in r.svc.attention(pid)[1]
    # a remote set by hand (not the hub's repo) still uses this machine's own git
    # credentials, as before
    other = "f" * 32
    (tmp_path / "native").mkdir()
    r.mgr.add(other, tmp_path / "native", "Native", remote="https://example.com/lab/data.git")
    assert r.svc.touch(other, "activate")
    r.runner.complete_all()
    assert ran == [(None,)]


def test_the_hub_credential_is_only_used_for_the_hubs_own_repo():
    """GetGitCredential hands out the hub's token for any project with a remote; a
    remote set by hand (another host) must not receive it."""
    from ferrodac.ui.projectsync import hub_credential_for
    pid = "ab" * 16
    hub_url = f"https://hub.example/ferrodac/{pid}.git"
    cred = (hub_url, "ferrodac", "TOKEN")
    assert hub_credential_for(hub_url, pid, cred) == ("ferrodac", "TOKEN")
    assert hub_credential_for(hub_url + "/", pid, cred) == ("ferrodac", "TOKEN")
    odd = ("http://git.lab:3000/team/shared.git", "ferrodac", "TOKEN")   # the URL it is for
    assert hub_credential_for("http://git.lab:3000/team/shared.git", pid, odd) == \
        ("ferrodac", "TOKEN")
    assert hub_credential_for("https://github.com/lab/data.git", pid, cred) is None
    assert hub_credential_for("git@github.com:lab/data.git", pid, cred) is None
    assert hub_credential_for(hub_url, pid, None) is None


def test_a_remote_set_by_hand_is_synced_without_the_hub_token(
        qapp, tmp_path, monkeypatch, git_isolated):
    from ferrodac.core.projectgit import ProjectRepo, SyncResult
    r = _rig(qapp, tmp_path, monkeypatch)
    pid = "c5560ed5" + "1" * 24
    hub_url = f"https://hub.invalid/ferrodac/{pid}.git"
    r.hub.git_credential = lambda p: (hub_url, "ferrodac", "TOKEN")
    ran = []
    monkeypatch.setattr(ProjectRepo, "sync", lambda self, *a, **k: ran.append(a) or SyncResult(True, "Pushed."))
    (tmp_path / "byhand").mkdir()
    r.mgr.add(pid, tmp_path / "byhand", "By hand", remote="https://example.com/lab/d.git")
    assert r.svc.touch(pid, "activate")
    r.runner.complete_all()
    assert ran == [(None,)]                               # this machine's own credentials
    r.mgr._remote[pid] = hub_url                          # the hub's repo: its token
    r.svc._fail_until.clear()
    assert r.svc.touch(pid, "activate")
    r.runner.complete_all()
    assert ran[-1] == (("ferrodac", "TOKEN"),)


def test_what_a_merge_has_to_say_is_said_once(qapp, tmp_path, monkeypatch, git_isolated):
    """Both have changed the same table: this PC's stays, and the user hears where the other
    one is. The next syncs have nothing to say about it."""
    from ferrodac.core import projectgit
    r = _rig(qapp, tmp_path, monkeypatch)
    _colleague_pushes(r, "table.csv", "a\n")
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    monkeypatch.setattr(projectgit, "bench_id", lambda: "ferrodac@lab-2")
    _colleague_pushes(r, "table.csv", "theirs\n")
    monkeypatch.undo()
    (r.folder / "table.csv").write_text("mine\n")
    r.statuses.clear()
    for _ in range(3):
        r.svc._last.clear()
        assert r.svc.sync("p1", "test")
        r.runner.complete_all()
        (r.folder / "more.txt").write_text(str(time.monotonic()))
    [copy] = (r.folder / "conflicts").iterdir()
    assert copy.read_text() == "theirs\n" and (r.folder / "table.csv").read_text() == "mine\n"
    assert r.notices == ["Project One: Both sides had changed table.csv. This PC's version stays; "
                         f"the one from lab-2 is in conflicts/{copy.name}."]
    assert not any("table.csv" in line for line in r.statuses)


# -- files that another program has open ----------------------------------------------

@pytest.fixture
def held(monkeypatch):
    """The paths in it cannot be replaced, as on Windows while a program has them open."""
    paths, replace = set(), os.replace

    def refuse(src, dst, **kw):
        if {str(src), str(dst)} & paths:
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return replace(src, dst, **kw)
    monkeypatch.setattr(os, "replace", refuse)
    return paths


def test_a_file_that_is_open_elsewhere_follows_when_it_is_closed(
        qapp, tmp_path, monkeypatch, git_isolated, held):
    """Everything else is synced, the user hears it once, and the file is tried again without
    a sync. So it also arrives when the hub is gone meanwhile."""
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "LATE_S", (0.02, 0.05))
    r = _rig(qapp, tmp_path, monkeypatch)
    _colleague_pushes(r, "table.csv", "1\n")
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    r.synced.clear()
    _colleague_pushes(r, "table.csv", "2\n")
    _colleague_pushes(r, "notes.txt", "n\n")
    held.add(str(r.folder / "table.csv"))
    for _ in range(2):                                    # the second time there is no news
        assert r.svc.sync("p1", "test")
        r.runner.complete_all()
    assert r.synced == [("p1", ["notes.txt"])] and not r.svc.last_error("p1")
    open_ = ("Project One: table.csv is open in another program, or write-protected. Everything "
             "else is synced; this file follows as soon as that is over.")
    assert r.notices == [open_]
    r.svc.set_connected(False)
    for _ in range(3):                                    # it is still open
        assert _pump(qapp, lambda: bool(r.runner.pending()))
        r.runner.complete_all()
    assert r.notices == [open_] and (r.folder / "table.csv").read_text() == "1\n"
    held.clear()
    assert _pump(qapp, lambda: bool(r.runner.pending()))
    r.runner.complete_all()
    assert (r.folder / "table.csv").read_text() == "2\n"
    assert r.synced[1:] == [("p1", ["table.csv"])]
    assert r.notices[1:] == ["Project One: table.csv is up to date now."]
    assert not _pump(qapp, lambda: bool(r.runner.pending()), 0.2)      # and that was it


def test_a_file_that_was_open_when_the_app_was_closed(qapp, tmp_path, monkeypatch, git_isolated,
                                                      held):
    """The next start looks for it, whether the hub can be reached or not. Where there is
    nothing to look for, no git job is started for the project."""
    r = _rig(qapp, tmp_path, monkeypatch)
    table = r.folder / "table.csv"
    _colleague_pushes(r, "table.csv", "1\n")
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    r.svc.look_for_rests()
    assert not r.runner.pending()
    _colleague_pushes(r, "table.csv", "2\n")
    held.add(str(table))
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    assert table.read_text() == "1\n"
    r.svc.set_connected(False)
    held.clear()                                          # (the app is closed, and so is it)
    r.svc.look_for_rests()
    r.runner.complete_all()
    assert table.read_text() == "2\n" and not r.repo.behind()


# -- files that were missing ------------------------------------------------------------

def _button(r):
    from ferrodac.ui.projectsync import PutBackButton
    return PutBackButton(r.svc, lambda: "p1")


def _answer(monkeypatch, text):
    """The next question of the app is answered with the button ``text``."""
    from qtpy.QtWidgets import QMessageBox
    asked = []

    def execute(box):
        asked.append(box.text())
        button = next(b for b in box.buttons() if b.text() == text)
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda _box: button)
    monkeypatch.setattr(QMessageBox, "exec", execute)
    return asked


@pytest.mark.parametrize("answer", ["Delete for everybody", "Keep them", "Later"])
def test_a_file_that_went_missing_comes_back_and_the_user_can_delete_it(
        qapp, tmp_path, monkeypatch, git_isolated, answer):
    r = _rig(qapp, tmp_path, monkeypatch)
    (r.folder / "layouts").mkdir()
    lost, theirs = (f / "layouts" / "Main.json" for f in (r.folder, r.other))
    lost.write_text("{}\n")
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    _colleague_pushes(r, "notes.txt", "n\n")
    button = _button(r)
    lost.unlink()                     # with the file manager
    r.synced.clear()
    assert button.isHidden() and r.svc.sync("p1", "test")
    r.runner.complete_all()
    assert lost.read_text() == "{}\n"
    assert [sorted(files) for _pid, files in r.synced] == [["layouts/Main.json", "notes.txt"]]
    assert r.notices == ["Project One: A file was missing in the project's folder, and nobody "
                         "deleted it in ferroDAC: layouts/Main.json. It is put back."]
    assert not button.isHidden() and button.text() == "1 missing file put back…"
    asked = _answer(monkeypatch, answer)
    button.click()
    assert len(asked) == 1 and "layouts/Main.json" in asked[0]
    assert button.isHidden() == (answer != "Later")
    r.runner.complete_all()
    deleted = answer == "Delete for everybody"
    assert lost.exists() != deleted
    r.svc.sync("p1", "test")                              # and it does not come back
    r.runner.complete_all()
    assert lost.exists() != deleted
    ro = r.ProjectRepo(str(r.other))
    assert ro.sync().ok and theirs.exists() != deleted
    if deleted:
        assert r.synced[1:] == [("p1", ["layouts/Main.json"])]
        assert r.notices[1:] == ["Project One: layouts/Main.json deleted for everybody."]


def test_what_cannot_be_deleted_for_everybody_is_said(qapp, tmp_path, monkeypatch, git_isolated):
    """One file is held by another program, and then git cannot store it: both are news."""
    r = _rig(qapp, tmp_path, monkeypatch)
    for name in "ab":
        (r.folder / f"{name}.csv").write_text("1\n")
    r.svc._put_back["p1"] = ["a.csv", "b.csv"]
    remove = os.remove

    def refuse(path, **kw):
        if str(path).endswith("b.csv"):
            raise PermissionError(13, "The process cannot access the file", str(path))
        return remove(path, **kw)
    monkeypatch.setattr(os, "remove", refuse)
    monkeypatch.setattr(r.ProjectRepo, "commit", lambda self, *a, **k: setattr(
        self, "last_error", "No space left on device"))
    r.svc.delete_put_back("p1")
    r.runner.complete_all()
    assert not (r.folder / "a.csv").exists() and (r.folder / "b.csv").exists()
    assert r.notices == ["Project One: b.csv cannot be deleted now, another program has it open. "
                         "Not published yet: No space left on device."]


# -- what came of a sync, whatever it was -------------------------------------------------

def _results(r, monkeypatch, *results):
    """The next syncs of the project end with these."""
    left = [SyncResult(ok, message, **more) for ok, message, more in results]
    monkeypatch.setattr(r.ProjectRepo, "sync", lambda self, *a, **k: left.pop(0))
    r.notices.clear()
    for _ in results:
        r.svc._last.clear()
        r.svc._fail_until.clear()
        assert r.svc.sync("p1", "test")
        r.runner.complete_all()


@pytest.mark.parametrize("raced", [True, False])
def test_a_sync_that_did_not_get_to_its_end_says_what_it_has_done(
        qapp, tmp_path, monkeypatch, git_isolated, raced):
    """Its merge is in the folder, and the next sync will not speak of the copy again."""
    r = _rig(qapp, tmp_path, monkeypatch)
    _results(r, monkeypatch, (False, "Not pushed: no route to host", {
        "raced": raced, "pulled": ["a.csv"], "copies": [("a.csv", "conflicts/a (Lab).csv", "Lab")]}))
    assert r.synced[-1] == ("p1", ["a.csv"])
    said = ("Project One: Both sides had changed a.csv. This PC's version stays; the one from Lab "
            "is in conflicts/a (Lab).csv.")
    assert r.notices == [said if raced else
                         f"{said} Then the sync failed: Not pushed: no route to host"]


def test_files_that_were_put_back_wait_together_for_an_answer(qapp, tmp_path, monkeypatch,
                                                              git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    button = _button(r)
    _results(r, monkeypatch, *((True, "Up to date.", {"missing": m}) for m in (["b"], [], ["a"])))
    assert r.svc.put_back("p1") == ["a", "b"] and button.text() == "2 missing files put back…"


@pytest.mark.parametrize("kind, again", [("name", False), ("twin", True), ("held", True)])
def test_what_can_never_go_into_the_folder_is_not_tried_again(
        qapp, tmp_path, monkeypatch, git_isolated, kind, again):
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "LATE_S", (0.02,))
    r = _rig(qapp, tmp_path, monkeypatch)
    _results(r, monkeypatch, (True, "Up to date.", {"behind": {"a:b": {"kind": kind, "why": ""}}}))
    assert len(r.notices) == 1
    assert _pump(qapp, lambda: bool(r.runner.pending()), 2.0 if again else 0.2) == again


def test_without_a_credential_an_open_file_is_still_waited_for(
        qapp, tmp_path, monkeypatch, git_isolated):
    """What is not in the folder yet has been fetched already: it does not take the hub."""
    from ferrodac.ui.projectsync import NO_CREDENTIAL, ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "LATE_S", (0.02,))
    r = _rig(qapp, tmp_path, monkeypatch)
    pid = "c5560ed5" + "0" * 24
    r.mgr._p[pid], r.mgr._remote[pid] = r.mgr.get("p1"), f"https://hub.invalid/f/{pid}.git"
    monkeypatch.setattr(r.ProjectRepo, "behind", lambda self: {"a.csv": {"kind": "held", "why": ""}})
    assert r.svc.sync(pid, "test")
    r.runner.complete_all()
    assert r.svc.last_error(pid) == NO_CREDENTIAL and "a.csv is open" in r.notices[-1]
    assert _pump(qapp, lambda: bool(r.runner.pending()))


def test_an_edit_of_a_file_that_was_still_the_old_one_goes_out(
        qapp, tmp_path, monkeypatch, git_isolated, held):
    """The new one is merged with it as soon as that is possible, and all of it is published."""
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "LATE_S", (0.02,))
    r = _rig(qapp, tmp_path, monkeypatch)
    plan = r.folder / "docs" / "plan.md"
    plan.parent.mkdir()
    plan.write_text("one\n\ntwo\n")
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    _colleague_pushes(r, "docs/plan.md", "one, says Bob\n\ntwo\n")
    held.add(str(plan))
    assert r.svc.sync("p1", "test")
    r.runner.complete_all()
    plan.write_text("one\n\ntwo, says Ada\n")
    held.clear()
    want = "one, says Bob\n\ntwo, says Ada\n"

    def there():
        r.runner.complete_all()
        return subprocess.run(["git", "-C", str(r.bare), "show", "main:docs/plan.md"],
                              capture_output=True, text=True).stdout == want
    assert _pump(qapp, there) and plan.read_text() == want
    assert "Merged with what others had changed" in [h["message"] for h in r.repo.log()]


def test_a_result_that_nobody_waits_for_any_more(qapp, tmp_path, monkeypatch, git_isolated):
    """The project was removed while git worked in it."""
    r = _rig(qapp, tmp_path, monkeypatch)
    r.synced.clear()
    r.mgr._p.clear()
    assert r.svc.took("p1", SyncResult(True, "Merged.", pulled=["a"], missing=["b"])) == []
    assert not r.synced and not r.svc.put_back("p1")


def test_questions_that_git_closed_are_noted_for_the_hub_s_record(qapp, tmp_path, monkeypatch,
                                                                  git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    closed = []
    r.svc.records = types.SimpleNamespace(
        sending=lambda pid: False, busy=lambda pid: False, problem=lambda pid: ("", ""),
        synced=lambda *a: None, closed=lambda *a: closed.append(a))
    gone = [("layouts/Main.json", "unit")]
    _results(r, monkeypatch, (True, "Merged.", {"gone": gone}), (True, "Up to date.", {}))
    assert closed == [("p1", gone)]


# -- not all at the same time, and the record first ---------------------------------------

def test_what_all_benches_hear_at_once_they_do_not_all_sync_at_once(
        qapp, tmp_path, monkeypatch, git_isolated):
    from ferrodac.ui import projectsync
    r = _rig(qapp, tmp_path, monkeypatch)
    r.svc.SPREAD_S, waits = 3.0, []
    monkeypatch.setattr(projectsync.random, "uniform", lambda a, b: waits.append((a, b)) or 2.0)
    r.svc._last.clear()
    assert r.svc.touch("p1", "records") and not r.runner.pending()
    assert waits == [(0, 3.0)] and 1000 < r.svc._deferred["p1"].remainingTime() <= 2200
    # what a person does here does not wait
    assert r.svc.touch("p1", "activate") and len(r.runner.pending()) == 1
    r.runner.complete_all()
    r.svc.after_commit("p1")
    assert _pump(qapp, lambda: bool(r.runner.pending()), 1.0) and len(waits) == 1
    r.runner.complete_all()
    r.svc.set_connected(False)
    r.svc.set_connected(True)                               # the hub is back, for all of them
    assert r.svc.deferred("p1") and not r.runner.pending() and len(waits) == 2


def test_an_edit_that_is_on_its_way_to_the_hub_goes_before_the_files(
        qapp, tmp_path, monkeypatch, git_isolated):
    """Else git's merge would not know that record yet. But not for ever: a hub that does not
    answer does not stop the files."""
    r = _rig(qapp, tmp_path, monkeypatch)
    r.svc.RECORD_WAIT_S, r.svc.RECORD_TRIES = 0.01, 3
    sending = [True]
    r.svc.records = types.SimpleNamespace(sending=lambda pid: sending[0], busy=lambda pid: False,
                                          problem=lambda pid: ("", ""), closed=lambda *a: None)
    assert r.svc.sync("p1", "test") and not r.runner.pending()
    sending[0] = False                                      # the hub has it
    assert _pump(qapp, lambda: len(r.runner.pending()) == 1)
    r.runner.complete_all()
    sending[0] = True
    n = len(r.runner.calls)
    assert r.svc.sync("p1", "test") and len(r.runner.calls) == n
    assert _pump(qapp, lambda: len(r.runner.calls) == n + 1)
    r.runner.complete_all()


def test_needs_hub_credential_only_for_the_hubs_own_repo():
    from ferrodac.ui.projectsync import needs_hub_credential
    pid = "ab" * 16
    assert needs_hub_credential(f"https://hub.example/ferrodac/{pid}.git", pid)
    assert needs_hub_credential(f"HTTP://hub.example:3000/git/org/{pid.upper()}.git/", pid)
    assert not needs_hub_credential("https://github.com/lab/data.git", pid)
    assert not needs_hub_credential(f"git@hub.example:ferrodac/{pid}.git", pid)
    assert not needs_hub_credential(f"/srv/git/{pid}.git", pid)
    assert not needs_hub_credential(f"https://hub.example/ferrodac/{pid}.git", "")


def test_a_nudge_inside_the_cooldown_arms_one_deferred_sync(
        qapp, tmp_path, monkeypatch, git_isolated):
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "TOUCH_COOLDOWN_S", 0.4)
    r = _rig(qapp, tmp_path, monkeypatch)                 # synced just now (connect)

    def cooling():                                        # a sync started just now (so
        r.svc._last["p1"] = time.monotonic()              # git's speed cannot let the
                                                          # cooldown run out first)
    cooling()
    assert r.svc.touch("p1", "records")                   # not dropped …
    assert r.svc.deferred("p1") and not r.runner.pending()   # … deferred
    t = r.svc._deferred["p1"]
    left = t.remainingTime()
    assert r.svc.touch("p1", "channel names")             # joins it: still ONE, not later
    assert r.svc.deferred("p1") and t.remainingTime() <= left
    assert not r.svc.touch("p1", "period")                # the cadence just waits
    assert _pump(qapp, lambda: bool(r.runner.pending()))  # the cooldown ended: it ran
    assert len(r.runner.pending()) == 1 and not r.svc.deferred("p1")
    r.runner.complete_all()
    qapp.processEvents()
    assert not r.runner.pending()
    # a sync that starts first covers the deferred nudge
    cooling()
    assert r.svc.touch("p1", "records") and r.svc.deferred("p1")
    assert r.svc.touch("p1", "activate")
    assert not r.svc.deferred("p1") and len(r.runner.pending()) == 1
    r.runner.complete_all()
    assert not _pump(qapp, lambda: bool(r.runner.pending()), 0.8)   # nothing extra ran
    # the link going down drops it
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    cooling()
    assert r.svc.touch("p1", "records") and r.svc.deferred("p1")
    r.svc.set_connected(False)
    assert not r.svc.deferred("p1")
    assert not _pump(qapp, lambda: bool(r.runner.pending()), 0.8)


def test_many_syncs_wait_for_a_free_slot_the_active_project_first(
        qapp, tmp_path, monkeypatch, git_isolated):
    r = _rig(qapp, tmp_path, monkeypatch)
    for pid in ("q1", "q2", "q3"):
        (tmp_path / pid).mkdir()
        r.mgr.add(pid, tmp_path / pid, pid, remote=str(r.bare))
    assert r.svc.MAX_PARALLEL == 2
    for pid in ("q1", "q2", "q3"):
        assert r.svc.touch(pid, "records")
    assert len(r.runner.pending()) == 2                   # two run, q3 waits its turn
    assert r.svc.in_flight("q3") and r.svc._waiting == ["q3"]
    assert r.svc.touch("p1", "activate")                  # the open project jumps the queue
    assert r.svc._waiting == ["p1", "q3"]
    assert r.svc.touch("q3", "records") and r.svc._waiting == ["p1", "q3"]   # no duplicate
    r.runner.complete_all()                               # q1 + q2 done → p1 + q3 start
    assert _pump(qapp, lambda: len(r.runner.pending()) == 2)
    assert not r.svc._waiting
    r.runner.complete_all()
    qapp.processEvents()
    assert not any(r.svc.in_flight(p) for p in ("p1", "q1", "q2", "q3"))


def test_a_record_nudges_the_open_project_only(qapp, make_window, monkeypatch):
    """A hub record arriving syncs the OPEN project when it is that project's record
    (its repo URL may just have arrived) — not a project nobody has open (the hub
    re-sends every record at each reconnect), and not the open one for another
    project's record."""
    w = make_window()
    active = w._project_mgr.active.id
    touched = []
    monkeypatch.setattr(w._project_sync, "touch",
                        lambda pid, reason="": touched.append((pid, reason)) or True)
    w._on_hub_projects_changed("e" * 32)                  # someone else's project
    assert touched == []
    w._on_hub_projects_changed(active)                    # the open project's record
    assert touched == [(active, "records")]
    w.close()


def test_a_sync_of_another_project_leaves_the_history_dialog_alone(qapp, make_window):
    """The History dialog shows the active project: a sync of another project must
    not re-run its git log on the GUI thread."""
    w = make_window()
    refreshed = []
    w._history_dialog = types.SimpleNamespace(refresh=lambda: refreshed.append(1))
    try:
        w._on_project_synced("e" * 32, ["notes.md"])
        assert refreshed == []
        w._on_project_synced(w._project_mgr.active.id, ["notes.md"])
        assert refreshed == [1]
    finally:
        w._history_dialog = None
        w.close()


def test_reconnect_records_never_republish_a_project_that_is_not_open(
        qapp, make_window, tmp_path, monkeypatch, git_isolated):
    """The sync study's revert: this bench holds a hub project only as a cache (it
    synced it once, when it was open). Another bench renames a chart in git and
    publishes it. At each reconnect the hub re-sends the same record, which
    rewrites the cache's layout from the record — syncing that would push the old
    layout back over the other bench's edit, for everyone. Records for a project
    that is not open sync nothing."""
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "TOUCH_COOLDOWN_S", 0.0)   # no deferral hides it
    w = make_window()
    bare = _bare(tmp_path)
    w._project_sync._allow_local = True                   # a file:// "hub" repo
    w._on_hub_link("connected", "")
    pid = "e" * 32
    rec = {"id": pid, "name": "Elsewhere", "version": 2, "git_remote": str(bare),
           "sources": [], "windows": [], "layouts": {"Default": '{"title": "base"}\n'}}
    hp = w._project_mgr.apply_hub_record(rec)             # the cache this bench holds
    assert hp is not None and w._project_mgr.active.id != pid
    ra = ProjectRepo(hp.path)                             # synced once, when it was open
    ra.set_remote(str(bare), allow_local=True)
    assert ra.sync(author=("A", "a@example.com")).ok
    c = tmp_path / "C"                                    # the other bench
    ProjectRepo.clone(str(bare), str(c), allow_local=True)
    (c / "layouts" / "Default.json").write_text('{"title": "C renamed the chart"}\n')
    assert ProjectRepo(str(c)).sync(author=("C", "c@example.com")).ok

    def origin(*args):
        return subprocess.run(["git", "-C", str(bare), *args], capture_output=True,
                              text=True, check=True).stdout.strip()
    head = origin("rev-parse", "main")
    for _ in range(2):                                    # two reconnects, same record,
        w.hub._on_project_gui(rec)                        # as the hub watch delivers it
        assert _pump(qapp, lambda: not (w._project_sync.in_flight(pid)
                                        or w._project_sync.deferred(pid)), 20.0)
    assert not w._project_sync.last_error(pid)
    assert origin("show", "main:layouts/Default.json") == '{"title": "C renamed the chart"}'
    assert origin("rev-parse", "main") == head            # nothing was pushed
    w.close()


def test_the_window_probes_git_and_keeps_the_chip_up_while_it_is_missing(
        qapp, make_window, monkeypatch):
    from ferrodac.core import gitbin
    monkeypatch.setattr(gitbin, "probe_git",
                        lambda timeout=10.0: gitbin.GitProbe(False, error=gitbin.GIT_MISSING))
    w = make_window()
    assert _pump(qapp, lambda: bool(w._project_sync.git_problem), 10.0)
    chip = w._sync_chip
    assert not chip.isHidden()
    assert chip.text() == "⚠ Project file sync is off: git is not installed"
    w._project_sync.set_git(gitbin.GitProbe(True, version="git version 2", path="/x/git"))
    assert chip.isHidden()
    w.close()


# -- the backup floor: the first sync of a clone backs it up first -------------

def _bundles(folder):
    import glob
    import os
    return sorted(glob.glob(os.path.join(str(folder), "*.bundle")))


def test_the_first_sync_backs_the_clone_up_and_says_so_once(qapp, tmp_path, monkeypatch,
                                                            git_isolated):
    backup_dir = tmp_path / "data" / "pre-1.5.0"
    r = _rig(qapp, tmp_path, monkeypatch, backup_dir=backup_dir)
    [bundle] = _bundles(backup_dir)                       # the connect-time sync
    assert bundle.endswith(".bundle") and "p1-" in bundle
    assert bundle.startswith(str(backup_dir / "Project-One-p1-"))      # a person's words
    state = json.loads((r.folder / ".git" / "ferrodac" / "backup.json").read_text())
    assert state["pre-1.5.0"]["bundle"] == bundle
    said = [m for m in r.statuses if "backed up before this version's first sync" in m]
    assert len(said) == 1 and said[0].startswith("Project One: synced with the hub "
                                                 "(changes published); backed up "), said
    assert bundle in said[0]
    assert r.svc.attention("p1") == ("", "")
    (r.folder / "notes.txt").write_text("more\n")
    r.svc._last.clear()
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    assert _bundles(backup_dir) == [bundle]               # once per clone
    assert len([m for m in r.statuses if "backed up" in m]) == 1


def test_a_failed_first_sync_backup_blocks_the_sync_and_the_chip_says_why(
        qapp, tmp_path, monkeypatch, git_isolated):
    from ferrodac.ui.projectsync import ProjectSyncChip
    blocker = tmp_path / "data"
    blocker.write_text("a file where the data root's backup folder should be\n")
    r = _rig(qapp, tmp_path, monkeypatch, backup_dir=blocker / "pre-1.5.0")
    out = subprocess.run(["git", "-C", str(r.bare), "rev-parse", "-q", "--verify", "main"],
                         capture_output=True, text=True)
    assert out.returncode != 0                            # nothing reached the hub
    why = r.svc.last_error("p1")
    assert why.startswith("Not synced: the backup before this version's first sync "
                          "failed: cannot create "), why
    chip = ProjectSyncChip(r.svc, lambda: "p1")
    chip.refresh()
    assert not chip.isHidden()
    assert chip.text().startswith("⚠ Project sync failing: the backup before this "
                                  "version's first sync")
    assert why in chip.toolTip()
    assert r.svc.describe("p1").startswith("Automatic sync with the hub: failing — "
                                            "Not synced: the backup before")
    assert r.statuses[-1] == f"Project sync: {why}"
    # the cause gone, the next sync (a fresh link) takes the backup and goes on
    blocker.unlink()
    r.svc.set_connected(False)
    r.svc.set_connected(True)
    r.runner.complete_all()
    assert len(_bundles(blocker / "pre-1.5.0")) == 1 and r.svc.last_error("p1") == ""
    assert chip.isHidden()
    out = subprocess.run(["git", "-C", str(r.bare), "rev-parse", "-q", "--verify", "main"],
                         capture_output=True, text=True)
    assert out.returncode == 0                            # published now


def test_the_window_backs_up_into_the_data_roots_pre_1_5_0_folder(qapp, make_window):
    import os
    w = make_window()
    assert w._project_sync._backup_dir == os.path.join(w._app_dir(), "pre-1.5.0")
    w.close()


def test_a_backup_taken_before_a_failing_sync_is_still_said_once(
        qapp, tmp_path, monkeypatch, git_isolated):
    """The backup went through, then the fetch failed: the chip keeps the failure,
    one status line says both (the backup was taken, then the sync failed — the
    failure is not overwritten by a second line), and the retry takes no second
    backup."""
    backup_dir = tmp_path / "data" / "pre-1.5.0"
    r = _rig(qapp, tmp_path, monkeypatch, connected=False, backup_dir=backup_dir)
    r.mgr._remote["p1"] = str(tmp_path / "gone.git")      # unreachable
    n = len(r.statuses)
    r.svc.set_connected(True)
    r.runner.complete_all()
    [bundle] = _bundles(backup_dir)
    why = r.svc.last_error("p1")
    assert why.startswith("Not synced: ")
    assert r.svc.attention("p1")[0].startswith("Project sync failing: ")
    [line] = r.statuses[n:]
    assert line.startswith("Project One: backed up before this version's first sync: ")
    assert bundle in line and line.endswith(f"; then the sync failed: {why}"), line
    r.mgr._remote["p1"] = str(r.bare)
    r.svc.set_connected(False)
    r.svc.set_connected(True)
    r.runner.complete_all()
    assert r.svc.last_error("p1") == "" and _bundles(backup_dir) == [bundle]
    assert len([m for m in r.statuses if "backed up" in m]) == 1


def test_the_first_sync_backup_keeps_the_stores_free_space_floor(
        qapp, tmp_path, monkeypatch, git_isolated):
    """The service hands the store writer's free-space floor to the backup: a disk
    too full for the bundle blocks the sync (with the reason on the chip) instead
    of pausing the data store."""
    from ferrodac.core import projectgit
    from ferrodac.store import retention
    seen = []

    def free(path):
        seen.append(path)
        return retention.FLOOR_BYTES               # (the rig sets it to 1 byte)
    monkeypatch.setattr(projectgit, "_free_bytes", free)
    backup_dir = tmp_path / "data" / "pre-1.5.0"
    r = _rig(qapp, tmp_path, monkeypatch, backup_dir=backup_dir)
    assert seen == [str(backup_dir)]
    assert r.svc.last_error("p1").startswith(
        "Not synced: the backup before this version's first sync failed: not enough "
        "free space"), r.svc.last_error("p1")
    assert _bundles(backup_dir) == []


def test_the_automatic_sync_merges_the_channel_colours(qapp, tmp_path, monkeypatch, git_isolated):
    """Both benches add channel colours (here: the file appears on both sides). Everybody gets
    all of them, and the status line says that the colours of the charts can change."""
    from ferrodac.core import channelcolors as cc
    r = _rig(qapp, tmp_path, monkeypatch)
    r.ProjectRepo.clone(str(r.bare), str(r.other), allow_local=True)
    assert cc.write(str(r.other), {"dev/a": "#4fc3f7", "dev/b": "#ff8a65"}).wrote
    assert r.ProjectRepo(str(r.other)).sync().ok
    assert cc.write(str(r.folder), {"dev/c": "#81c784"}, keep_existing=True).wrote
    assert r.svc.touch("p1", "activate")
    r.runner.complete_all()
    want = {"dev/a": "#4fc3f7", "dev/b": "#ff8a65", "dev/c": "#81c784"}
    origin = subprocess.run(["git", "-C", str(r.bare), "show", "main:source_colors.json"],
                            capture_output=True, text=True, check=True).stdout
    assert json.loads(origin)["colors"] == want
    assert cc.read(str(r.folder)).colors == want and not r.repo.is_dirty()
    assert r.synced == [("p1", ["source_colors.json"])] and r.notices == []
    assert r.statuses[-1] == ("Project One: synced with the hub (1 file arrived, channel colours "
                              "updated, changes published)")
