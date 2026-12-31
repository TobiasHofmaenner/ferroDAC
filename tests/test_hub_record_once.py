"""A hub record is applied once per version (R0 item 12, DESIGN §8.2).

The hub re-sends every project record at each (re)connect. 1.4.0 skipped only an
OLDER one, so every snapshot re-applied the record at the version this bench already
had: the record's project.json, sources.json and layouts went back over the git edits
made since — a colleague's chart name (bug #20) — and the git sync pushed that revert
to everyone. Now each machine notes the last record it took in (``<id>.applied``
beside the cache folder): a record at or below that version that brings nothing new
is not applied; a git_remote the hub sets at the same version (the deployed hub's
create/share echo and its late Gitea URL) is still taken; the app's own optimistic
apply does not count; and applying a record never deletes a layout file that changed
here since the last record arrived. A project.json a git pull brought is read into
the copy, so this bench's next edit does not put what it had loaded back.
"""

import json
import os
import subprocess

import pytest

from ferrodac.core.projects import HubProject, Project, ProjectManager

PID = "h1"
BASE = '{"layout": {"panels": [{"id": "p1", "title": "Chamber pressure"}]}}\n'
EDITED = '{"layout": {"panels": [{"id": "p1", "title": "Chamber pressure (A)"}]}}\n'


def _rec(version=2, name="Shared", layouts=None, git_remote="", sources=("mg/ch1",)):
    return {"id": PID, "name": name, "version": version, "deleted": False,
            "sources": list(sources), "windows": [], "git_remote": git_remote,
            "layouts": {"Overview": BASE} if layouts is None else dict(layouts)}


def _mgr(tmp_path):
    return ProjectManager(str(tmp_path / "projects.json"),
                          hub_cache_dir=str(tmp_path / "hub_cache"))


def _read(path) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _git_edit(hp, name="Overview", blob=EDITED):
    """What a git pull of a colleague's commit does: it rewrites the file."""
    with open(hp.layout_path(name), "w", encoding="utf-8", newline="") as fh:
        fh.write(blob)


# -- the same version, again --------------------------------------------------
def test_a_resent_record_leaves_a_git_edit_alone(tmp_path):
    """The revert: the hub re-sends the record this bench took in; a colleague's
    chart name, pulled by git since, stays — no file is written — also after a
    restart, and a re-send OLDER than the note is not applied either."""
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec())
    assert mgr.applied_record(PID)[0] == 2
    _git_edit(hp)
    meta = os.path.join(hp.path, "project.json")
    before = (os.stat(meta).st_mtime_ns, os.stat(hp.layout_path("Overview")).st_mtime_ns)
    assert mgr.apply_hub_record(_rec()) is hp             # the reconnect's snapshot
    assert _read(hp.layout_path("Overview")) == EDITED
    assert (os.stat(meta).st_mtime_ns,
            os.stat(hp.layout_path("Overview")).st_mtime_ns) == before
    assert mgr.is_on_hub(PID)

    mgr2 = _mgr(tmp_path)                                  # restart: the note persists
    h2 = mgr2.get(PID)
    assert mgr2.apply_hub_record(_rec()) is h2
    assert _read(h2.layout_path("Overview")) == EDITED and mgr2.is_on_hub(PID)


def test_a_resent_record_never_leaves_the_copy_below_the_hubs_version(tmp_path):
    """A git pull can bring an older project.json version: the skipped record still
    lifts the copy's version (in memory: nothing is written), so the next local
    edit publishes above the hub's version instead of being refused as stale."""
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(version=5))
    _git_edit(hp)
    hp.meta["version"] = 3                                 # (as loaded after the pull)
    assert mgr.apply_hub_record(_rec(version=5)) is hp
    assert hp.version == 5 and _read(hp.layout_path("Overview")) == EDITED
    assert hp.bump()["version"] == 6


def test_news_at_the_same_version_is_applied(tmp_path):
    """Only a re-send is skipped: a record of the same version that differs from
    the one taken in (the hub changed the project) is applied, as before."""
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec())
    _git_edit(hp)
    rec = _rec()
    for change in ({"name": "Renamed on the hub"}, {"sources": ["mg/ch1", "x/y"]},
                   {"layouts": {"Overview": BASE, "New": "{}"}}):
        rec = {**rec, **change}
        assert mgr.apply_hub_record(rec) is hp
    assert hp.name == "Renamed on the hub" and hp.source_keys() == {"mg/ch1", "x/y"}
    assert _read(hp.layout_path("Overview")) == BASE and "New" in hp.layouts()


def test_a_newer_version_applies(tmp_path):
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec())
    _git_edit(hp)
    assert mgr.apply_hub_record(_rec(version=3, name="v3")) is hp
    assert hp.name == "v3" and hp.version == 3
    assert _read(hp.layout_path("Overview")) == BASE        # the hub's version wins
    assert mgr.applied_record(PID)[0] == 3


# -- git_remote -----------------------------------------------------------------
def test_the_same_version_echo_with_a_new_git_remote_is_taken(tmp_path):
    """The deployed hub sends the Gitea URL it made at the SAME version (the echo
    of a create or share; ``_late_git_remote`` when Gitea answers after 8 s). It is
    taken — a version-only rule would leave the project without sync for good —
    and only it: the folder's other content stays."""
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(version=1))
    _git_edit(hp)
    url = "https://git.example/org/h1.git"
    assert mgr.apply_hub_record(_rec(version=1, git_remote=url)) is hp
    assert hp.git_remote == url == mgr.hub_git_remote(PID)
    assert Project(hp.path).git_remote == url               # in project.json too
    assert _read(hp.layout_path("Overview")) == EDITED
    assert mgr.applied_record(PID)[1]["git_remote"] == url
    assert mgr.apply_hub_record(_rec(version=1, git_remote=url)) is hp   # re-sent
    assert _read(hp.layout_path("Overview")) == EDITED


def test_an_empty_git_remote_here_always_takes_the_hubs(tmp_path):
    """The note says the hub's URL was taken in, but project.json lost it (a git
    merge took a copy without it): the hub's re-send puts it back, nothing else."""
    url = "https://git.example/org/h1.git"
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(git_remote=url))
    _git_edit(hp)
    meta = os.path.join(hp.path, "project.json")
    with open(meta, encoding="utf-8") as fh:
        on_disk = json.load(fh)
    on_disk.update(git_remote="", name="Renamed in git")    # what the pull brought
    with open(meta, "w", encoding="utf-8") as fh:
        json.dump(on_disk, fh)
    hp.meta["git_remote"] = ""
    assert mgr.apply_hub_record(_rec(git_remote=url)) is hp
    assert hp.git_remote == url
    again = Project(hp.path)
    assert again.git_remote == url and again.name == "Renamed in git"
    assert _read(hp.layout_path("Overview")) == EDITED


def test_an_empty_git_remote_from_the_hub_is_never_taken_at_the_same_version(
        tmp_path):
    """"" means "no URL known" to the hub too (a stale hub, one without Gitea): a
    same-version record without a URL must not blank this copy's and stop its git
    sync — after a record that carried one, and at the first contact (no note)."""
    url = "https://git.example/org/h1.git"
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(git_remote=url))
    _git_edit(hp)
    assert mgr.apply_hub_record(_rec(git_remote="")) is hp
    assert hp.git_remote == url and Project(hp.path).git_remote == url
    assert _read(hp.layout_path("Overview")) == EDITED
    assert mgr.applied_record(PID)[1]["git_remote"] == url

    cache = tmp_path / "upgraded" / "hub_cache"           # what 1.4.0 left, no note
    Project(str(cache / PID)).apply_record(_rec(git_remote=url))
    mgr2 = ProjectManager(str(tmp_path / "upgraded" / "projects.json"),
                          hub_cache_dir=str(cache))
    h2 = mgr2.get(PID)
    assert mgr2.apply_hub_record(_rec(git_remote="")) is h2
    assert h2.git_remote == url and Project(h2.path).git_remote == url


# -- project.json as pulled ----------------------------------------------------------
def _pull_meta(hp, **fields):
    """What a git pull of a colleague's project.json does: it rewrites the file."""
    meta = os.path.join(hp.path, "project.json")
    with open(meta, encoding="utf-8") as fh:
        disk = json.load(fh)
    disk.update(fields)
    with open(meta, "w", encoding="utf-8") as fh:
        json.dump(disk, fh)


def test_a_skipped_record_reads_project_json_as_pulled(tmp_path):
    """A colleague renamed the project and set a bookmark, by git only. The
    re-sent record is skipped, but the copy still held what it had loaded: this
    bench's next edit saved that over the file and published it at a NEWER
    version, so the colleague's name and bookmark were reverted for everyone. The
    version and git_remote stay this machine's (the hub's records own them)."""
    url = "https://git.example/org/h1.git"
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(name="Bakeout", git_remote=url))
    bm = [{"name": "leak test", "t0": 10.0, "t1": 20.0}]
    _pull_meta(hp, name="Bakeout 2 (A)", favorites={"sources": [], "windows": bm},
               version=1, git_remote="https://elsewhere.example/x.git")
    assert mgr.apply_hub_record(_rec(name="Bakeout", git_remote=url)) is hp
    assert hp.name == "Bakeout 2 (A)" and hp.windows() == bm
    assert hp.version == 2 and hp.git_remote == url
    hp.add_window("mine", 30.0, 40.0)                     # this bench's next edit
    out = mgr.bump_hub(hp)
    assert out["name"] == "Bakeout 2 (A)" and out["version"] == 3
    assert [w["name"] for w in out["windows"]] == ["leak test", "mine"]
    assert Project(hp.path).name == "Bakeout 2 (A)"


def test_reread_meta_reads_a_pulled_project_json_and_never_a_foreign_one(tmp_path):
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(name="Bakeout"))
    _pull_meta(hp, name="From git")
    mgr.reread_meta(PID)
    assert hp.name == "From git" and hp.version == 2
    for junk in ('{"id": "other", "name": "Foreign"}', "{half", "[]"):
        with open(os.path.join(hp.path, "project.json"), "w", encoding="utf-8") as fh:
            fh.write(junk)
        mgr.reread_meta(PID)
        assert hp.name == "From git" and hp.id == PID
    mgr.reread_meta("nope")                                # unknown: nothing happens


@pytest.mark.ui
def test_the_apps_sync_and_manual_pull_read_a_pulled_project_json(
        qapp, make_window, monkeypatch, git_isolated):
    """The automatic sync (``synced``: project.json among the pulled paths) and the
    History dialog's Pull read it into the project before anything else."""
    w = make_window()
    mgr = w._project_mgr
    hp = mgr.apply_hub_record(_rec(name="Bakeout"))
    _pull_meta(hp, name="Renamed by A")
    w._on_project_synced(PID, ["layouts/Overview.json"])
    assert hp.name == "Bakeout"                            # project.json not pulled
    w._on_project_synced(PID, ["project.json"])
    assert hp.name == "Renamed by A"

    from ferrodac.core.projectgit import SyncResult
    from ferrodac.ui import history_view
    made = {}

    class Dialog:
        def __init__(self, *a, **k):
            made.update(k)

        finished = type("S", (), {"connect": lambda self, f: None})()

        def show(self):
            pass
    monkeypatch.setattr(history_view, "HistoryDialog", Dialog)
    w._switch_project(PID)
    w._open_history()
    _pull_meta(hp, name="Pulled by hand")
    made["on_pulled"](SyncResult(True, "Merged.", pulled=["project.json"]))
    assert hp.name == "Pulled by hand"


@pytest.mark.ui
def test_the_history_dialogs_pull_hands_on_what_it_has_done(qapp, tmp_path, git_isolated):
    """Also when it fails: what it had put into the folder by then no later one names again. A
    push does nothing in the folder."""
    import types

    from ferrodac.core.projectgit import ProjectRepo, SyncResult
    from ferrodac.ui.history_view import HistoryDialog
    (tmp_path / "p").mkdir()
    took, results = [], [SyncResult(True, "Merged.", pulled=["a"]),
                         SyncResult(False, "Not pulled: the disk is full", pulled=["b"])]
    wanted = list(results)

    def run(path, fn, *, title, why="", on_done=None, on_error=None):
        on_done(fn(types.SimpleNamespace(
            last_error=None, remote_url=lambda: "",
            pull=lambda cred, **kw: results.pop(0),
            push=lambda cred: (True, "Pushed."))))
    dlg = HistoryDialog(ProjectRepo(str(tmp_path / "p")), "P", None,
                        git_ops=types.SimpleNamespace(run=run),
                        on_pulled=lambda res: took.append(res) or [])
    try:
        dlg._push()
        dlg._pull()
        dlg._pull()
        assert took == wanted
        assert "the disk is full" in dlg._result.text()
    finally:
        dlg.deleteLater()


# -- the app's own optimistic apply -------------------------------------------------
def test_an_optimistic_apply_does_not_count_as_taken_in(tmp_path):
    """Create and share render the app's own record before the hub answers. That
    is not the hub's record: the hub's next one is applied whatever it holds — the
    echo with its Gitea URL, or the hub's own (different) copy at that version."""
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(version=1), optimistic=True)
    assert mgr.applied_record(PID) == (0, {})
    url = "https://git.example/org/h1.git"
    assert mgr.apply_hub_record(_rec(version=1, git_remote=url)) is hp
    assert hp.git_remote == url and mgr.applied_record(PID)[0] == 1

    # sharing over a hub copy this machine took in at v3: the hub keeps ITS v3
    mgr.apply_hub_record(_rec(version=3, name="The hub's"))
    mgr.apply_hub_record(_rec(version=3, name="Ours", layouts={"Overview": EDITED}),
                         optimistic=True)
    assert hp.name == "Ours"
    assert mgr.apply_hub_record(_rec(version=3, name="The hub's")) is hp
    assert hp.name == "The hub's" and _read(hp.layout_path("Overview")) == BASE


@pytest.mark.ui
def test_the_apps_create_and_share_are_optimistic(qapp, make_window, monkeypatch,
                                                  tmp_path):
    """The two places the app renders its own record before the hub answers (☁ New
    hub project, ☁ Share) do not count it as the hub's: the echo is applied."""
    import time
    import types

    from qtpy.QtWidgets import QInputDialog
    w = make_window()
    mgr = w._project_mgr
    w.hub._viewer = types.SimpleNamespace(request_stop=lambda: None,
                                          join_worker=lambda timeout=None: True)
    pushed = []
    w.hub.publish_project = pushed.append
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Made here", True))
    w._add_project_hub()
    made = pushed[-1]["id"]
    assert mgr.applied_record(made) == (0, {})
    url = f"https://git.example/org/{made}.git"
    assert mgr.apply_hub_record({**pushed[-1], "git_remote": url}).git_remote == url

    local = mgr.track(str(tmp_path / "loc"), "To share")
    w._share_project(local.id)
    end = time.monotonic() + 10.0                         # the commit runs off-thread
    while time.monotonic() < end and (w._tasks.active() or w._git_ops.busy()
                                      or mgr.hub_copy(local.id) is None):
        qapp.processEvents()
        time.sleep(0.01)
    assert mgr.hub_copy(local.id) is not None
    assert mgr.applied_record(local.id) == (0, {})


# -- layouts a record does not list -------------------------------------------------
def test_a_layout_changed_here_since_the_last_record_is_never_deleted(tmp_path):
    """apply_record deletes the layouts a record does not list. A newer record that
    merely lacks one (its publisher never had it) kept deleting a colleague's
    git-only layout here, and the git sync pushed that deletion to everyone. Now a
    layout whose content changed or that appeared here after the last record
    arrived stays, byte for byte; one that record wrote and whose layout is
    unchanged — this bench's own devices and window state aside — is the hub's to
    delete (a colleague deleted it)."""
    def session(title, devices=(), dock="AAAA", geometry="g1"):
        return json.dumps({"version": 1, "devices": list(devices), "layout": {
            "panels": [{"id": "g", "kind": "group", "state": {"dock": dock}},
                       {"id": "c", "kind": "chart", "title": title, "group": "g"}]},
            "dock": {"geometry": geometry}}, indent=2) + "\n"

    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(layouts={
        "Overview": BASE, "Gone": "{}\n", "Edited": "{}\n",
        "Arranged": session("T"), "Renamed": session("T")}))
    _git_edit(hp, "Edited", '{"edited": true}\r\n')       # CRLF from a Windows bench
    _git_edit(hp, "FromGit", '{"new": true}\n')            # a colleague's, via git
    # this bench's autosave: its own devices and window state, the same layout
    _git_edit(hp, "Arranged", session("T", devices=[{"id": "d1"}], dock="BBBB",
                                      geometry="g2"))
    _git_edit(hp, "Renamed", session("T (renamed in git)"))
    raw = {n: open(hp.layout_path(n), "rb").read()
           for n in ("Edited", "FromGit", "Renamed")}
    assert mgr.apply_hub_record(_rec(version=3, layouts={"Overview": EDITED})) is hp
    assert sorted(hp.layouts()) == ["Edited", "FromGit", "Overview", "Renamed"]
    assert {n: open(hp.layout_path(n), "rb").read() for n in raw} == raw
    assert _read(hp.layout_path("Overview")) == EDITED     # listed: the hub's wins
    assert mgr.kept_layouts(PID) == ["Edited", "FromGit", "Renamed"]
    assert set(mgr.applied_record(PID)[1]["layouts"]) == {"Overview"}   # the hub's record
    # the next record that lacks them keeps them as well (still not the hub's)
    assert mgr.apply_hub_record(_rec(version=4, layouts={})) is hp
    assert sorted(hp.layouts()) == ["Edited", "FromGit", "Renamed"]
    assert mgr.apply_hub_record(_rec(version=5, layouts={"Overview": BASE})) is hp
    assert mgr.kept_layouts(PID) == ["Edited", "FromGit", "Renamed"]


def test_a_layout_file_that_is_no_readable_layout_is_kept_not_a_crash(tmp_path):
    """A layout file that is JSON but not a layout the comparison reads (a hand
    edit, a foreign or future tool: ``"panels": 5``; nesting too deep to parse)
    made the arrival of every record that lacks it raise on the GUI thread: the
    project stopped updating here. It is compared as text: changed here → kept,
    byte for byte; still what the last record wrote → the hub's to delete."""
    bad = '{"layout": {"panels": 5}}\n'
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec(layouts={"Overview": BASE, "Bad": BASE,
                                            "Deep": BASE, "Theirs": bad}))
    _git_edit(hp, "Bad", bad)                              # git brought these
    _git_edit(hp, "Deep", "[" * 100000 + "]" * 100000)
    raw = {n: open(hp.layout_path(n), "rb").read() for n in ("Bad", "Deep")}
    assert mgr.apply_hub_record(_rec(version=3)) is hp     # lists only Overview
    assert hp.version == 3 and mgr.applied_record(PID)[0] == 3
    assert sorted(hp.layouts()) == ["Bad", "Deep", "Overview"]   # "Theirs" deleted
    assert {n: open(hp.layout_path(n), "rb").read() for n in raw} == raw
    assert mgr.kept_layouts(PID) == ["Bad", "Deep"]


# -- before any note (an upgrade from 1.4.0), and an unreadable note ---------------
def test_a_copy_from_before_the_note_keeps_its_git_edits(tmp_path):
    """A cache folder 1.4.0 left (no note): at its own version it is what 1.4.0
    applied at every connect, plus what git brought since — that stays, and the
    record is noted as taken in; a git_remote the hub has and the copy lacks is
    taken. A newer version applies."""
    cache = tmp_path / "hub_cache"
    Project(str(cache / PID)).apply_record(_rec())        # what 1.4.0 left
    mgr = _mgr(tmp_path)
    hp = mgr.get(PID)
    assert isinstance(hp, HubProject) and mgr.applied_record(PID) is None
    _git_edit(hp)
    assert mgr.apply_hub_record(_rec()) is hp
    assert _read(hp.layout_path("Overview")) == EDITED
    assert mgr.applied_record(PID)[0] == 2
    url = "https://git.example/org/h1.git"
    assert mgr.apply_hub_record(_rec(git_remote=url)) is hp
    assert hp.git_remote == url and _read(hp.layout_path("Overview")) == EDITED
    assert mgr.apply_hub_record(_rec(version=3, name="v3")) is hp
    assert hp.name == "v3" and _read(hp.layout_path("Overview")) == BASE


def test_without_a_note_a_newer_record_keeps_unlisted_layouts_of_a_git_project(
        tmp_path):
    """The first record after the upgrade is often newer (colleagues published
    while this bench was down) and the record before it is unknown. In a project
    that syncs by git, a layout the record does not list may be a colleague's
    git-only one: it stays (git carries a real deletion itself). Without git the
    records are its only way in: the record's list stands, as in 1.4.0."""
    url = "https://git.example/org/h1.git"
    for remote, survives in ((url, True), ("", False)):
        root = tmp_path / ("git" if remote else "nogit")
        cache = root / "hub_cache"
        Project(str(cache / PID)).apply_record(_rec(version=5, git_remote=remote))
        mgr = ProjectManager(str(root / "projects.json"), hub_cache_dir=str(cache))
        hp = mgr.get(PID)
        _git_edit(hp, "FromGit", '{"new": true}\n')
        assert mgr.apply_hub_record(_rec(version=6, name="v6", git_remote=remote)) is hp
        assert hp.name == "v6" and _read(hp.layout_path("Overview")) == BASE
        assert ("FromGit" in hp.layouts()) is survives, remote
        assert mgr.kept_layouts(PID) == (["FromGit"] if survives else [])


def test_an_unreadable_note_is_absent(tmp_path, caplog):
    mgr = _mgr(tmp_path)
    hp = mgr.apply_hub_record(_rec())
    _git_edit(hp)
    for junk in ("{not json", '{"version": 2, "record": []}',
                 '{"version": 2, "record": {"layouts": "x"}}', "[]",
                 '{"version": 2, "record": {"sources": 5}}',
                 '{"version": 2, "record": {"windows": 5}}',
                 '{"version": 2, "record": ' + "[" * 100000 + "]" * 100000 + "}"):
        with open(os.path.join(str(tmp_path / "hub_cache"), PID + ".applied"), "w",
                  encoding="utf-8") as fh:
            fh.write(junk)
        assert mgr.applied_record(PID) is None
        assert mgr.apply_hub_record(_rec()) is hp          # no crash; as with no note
        assert _read(hp.layout_path("Overview")) == EDITED
        assert mgr.applied_record(PID)[0] == 2             # written anew
    assert "applied-note read" in caplog.text


def test_the_note_is_never_adopted_as_a_project(tmp_path):
    mgr = _mgr(tmp_path)
    mgr.apply_hub_record(_rec())
    assert sorted(os.listdir(tmp_path / "hub_cache")) == ["h1", "h1.applied"]
    assert [p.id for p in _mgr(tmp_path).projects()] == [PID]


# -- end to end: the in-process hub (= the deployed v1.2.1 for projects) ----------
def _hub_records(hub):
    from ferrodac.net.convert import project_from_proto
    return [project_from_proto(p) for p in hub.project_snapshot()]


def _pump(qapp, cond, timeout=20.0) -> bool:
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


@pytest.mark.ui
def test_a_reconnect_no_longer_reverts_a_colleagues_chart_name(
        qapp, make_window, tmp_path, monkeypatch, git_isolated):
    """Bug #20 end to end. Bench B has the shared project open; bench A renames a
    chart (and the project) through git only (a local clone: no new record). B's
    sync pulls it. B reconnects: the hub sends its snapshot, the record at the SAME
    version, and B syncs the open project. 1.4.0 re-applied that record (the old
    chart name back in B's folder) and pushed it over A's edit, for everyone. The
    name stays — and B's next edit publishes A's project name, not the one B had
    loaded before the pull."""
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from hub.core import Hub
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import ProjectSyncService
    monkeypatch.setattr(ProjectSyncService, "TOUCH_COOLDOWN_S", 0.0)
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)

    def origin(*args):
        return subprocess.run(["git", "-C", str(bare), *args], capture_output=True,
                              text=True, check=True).stdout

    pid = "e" * 32
    hub = Hub(projects_dir=str(tmp_path / "hub_data"))
    shared = pb.Project(id=pid, name="Bakeout", version=2, git_remote=str(bare))
    shared.layouts["Overview"] = BASE
    assert hub.publish_project(shared)

    w = make_window()                                      # bench B
    w._project_sync._allow_local = True                    # a file:// "Gitea"
    w._on_hub_link("connected", "")
    sync = w._project_sync

    def settle():
        assert _pump(qapp, lambda: not (sync.in_flight(pid) or sync.deferred(pid)))
        assert not sync.last_error(pid), sync.last_error(pid)

    published = []

    def publish(rec):                                      # …and the hub's echo
        from ferrodac.net.convert import project_to_proto
        published.append(rec)
        if hub.publish_project(project_to_proto(rec)):
            for r in _hub_records(hub):
                w.hub._on_project_gui(r)
    monkeypatch.setattr(w.hub, "publish_project", publish)

    for rec in _hub_records(hub):                          # B connects
        w.hub._on_project_gui(rec)
    w._switch_project(pid)
    hp = w._project_mgr.active
    assert hp.id == pid and hp.is_hub
    sync.touch(pid, "test")
    settle()
    assert origin("show", "main:layouts/Overview.json") == BASE

    a = tmp_path / "A"                                     # bench A: git only
    ProjectRepo.clone(str(bare), str(a), allow_local=True)
    (a / "layouts" / "Overview.json").write_text(EDITED, encoding="utf-8")
    meta = json.loads((a / "project.json").read_text(encoding="utf-8"))
    meta["name"] = "Bakeout (A)"                           # …and renames the project
    (a / "project.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    assert ProjectRepo(str(a)).sync(author=("A", "a@example.com")).ok
    sync.touch(pid, "test")                                # B pulls it
    settle()
    assert _read(hp.layout_path("Overview")) == EDITED
    assert hp.name == "Bakeout (A)"

    for rec in _hub_records(hub):                          # B reconnects
        w.hub._on_project_gui(rec)
    settle()
    assert _read(hp.layout_path("Overview")) == EDITED
    assert origin("show", "main:layouts/Overview.json") == EDITED

    # B's next edit publishes A's name, and nothing of B's own is lost on the way
    hp.add_window("leak test", 10.0, 20.0)
    w._republish_if_hub(hp)
    assert _pump(qapp, lambda: published and published[-1]["windows"])
    assert {r["name"] for r in published} == {"Bakeout (A)"}
    assert published[-1]["layouts"]["Overview"] == EDITED
    assert [r["windows"] for r in _hub_records(hub)] == [published[-1]["windows"]]
    assert json.loads(_read(os.path.join(hp.path, "project.json")))["name"] == \
        "Bakeout (A)"


def test_a_late_gitea_url_at_the_same_version_reaches_every_bench(tmp_path, monkeypatch):
    """The deployed hub with Gitea slower than its deadline: the project goes out
    without a repo URL, which follows as UPDATED at the SAME version. The creator
    (its own optimistic apply first) and a colleague both take the URL."""
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    import asyncio
    import threading

    import hub.core as core
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from hub.core import Hub
    from hub.service import ProjectsServicer
    from ferrodac.net.convert import project_from_proto, project_to_proto
    monkeypatch.setattr(core, "PROVISION_DEADLINE_S", 0.1)
    release = threading.Event()

    class SlowGitea:
        def provision(self, pid):
            release.wait(5.0)
            return f"https://git.example/org/{pid}.git"

        def credentials(self, pid):
            return f"https://git.example/org/{pid}.git", "u", "TOKEN"

    hub = Hub(projects_dir=str(tmp_path / "hub_data"), gitea=SlowGitea())
    svc = ProjectsServicer(hub)
    creator, colleague = (ProjectManager(str(tmp_path / n / "projects.json"))
                          for n in ("a", "b"))
    mine = {**_rec(version=1), "id": "p" * 32, "layouts": {}}
    creator.apply_hub_record(mine, optimistic=True)        # _add_project_hub

    async def run():
        q: asyncio.Queue = asyncio.Queue()
        hub.add_project_watcher(q)
        ack = await svc.PublishProject(
            pb.PublishProjectRequest(project=project_to_proto(mine)), None)
        assert ack.ok
        events = [await asyncio.wait_for(q.get(), 2.0)]
        release.set()
        events.append(await asyncio.wait_for(q.get(), 5.0))
        return [project_from_proto(e.project) for e in events]

    first, late = asyncio.run(run())
    assert not first.get("git_remote") and late.get("git_remote")
    assert int(late["version"]) == int(first["version"]) == 1
    for mgr in (creator, colleague):
        for rec in (first, late):
            mgr.apply_hub_record(rec)
        assert mgr.get(mine["id"]).git_remote == late["git_remote"]
        for rec in _hub_records(hub):                      # a reconnect's snapshot
            assert mgr.apply_hub_record(rec).git_remote == late["git_remote"]
