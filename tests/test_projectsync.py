"""ProjectSyncService — the automatic hub project sync (DESIGN §8.2): what triggers
a sync, how it coalesces, backs off and reports. Real git repos (a bare "hub" repo
and clones), the app's GitOpQueue over a fake TaskRunner the test completes."""

import subprocess
import time
import types

import pytest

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


def _rig(qapp, tmp_path, monkeypatch, connected=True):
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.gitqueue import GitOpQueue
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "COMMIT_DEBOUNCE_MS", 20)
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
    statuses, synced = [], []
    svc = ProjectSyncService(ops, mgr, hub, identity=lambda: ("Ada", "ada@example.com"),
                             allow_local=True)
    svc.status.connect(statuses.append)
    svc.synced.connect(lambda pid, files: synced.append((pid, list(files))))
    svc.set_connected(connected)
    runner.complete_all()                                 # the connect-time sync
    return types.SimpleNamespace(svc=svc, runner=runner, mgr=mgr, hub=hub, repo=repo,
                                 folder=folder, bare=bare, other=other, statuses=statuses,
                                 synced=synced, ProjectRepo=ProjectRepo)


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
