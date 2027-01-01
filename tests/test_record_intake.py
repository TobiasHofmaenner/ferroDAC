"""``ui/recordintake``: the hub's records in the real app, on a real link (projects_hub.py).
What two people change at the same time, what happens when the link, the project or the window
is gone before a merge is through, and the ways of 1.4.x that stay. (What a merge makes of the
files, and what survives a crash: test_recordstate.py.)"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from hanging_hub import StallProbe
from projects_hub import ProjectsHub, pump

from ferrodac.core import gitnotes
from ferrodac.core.gitbin import GitProbe
from ferrodac.core.projectgit import BACKUP_DIR, ProjectRepo
from ferrodac.core.projectlock import project_lock
from ferrodac.core.projects import ProjectManager
from ferrodac.core.recordstate import Done, ProjectRecords, Put, RecordStore
from ferrodac.core.reserved import LAB_PROJECT_ID
from ferrodac.ui import recordintake
from ferrodac.ui.recordintake import WAITING, RecordIntake
from tests.fleet.contents import PID, first_record
from tests.harness.fleet_bench import records_idle

pytestmark = pytest.mark.ui
MAIN = "layouts/Main.json"
OTHER = "p1"


# --- a hub, and PCs that had the project before ------------------------------------------------

@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    """News that are no edit wait a second or more before they go up: not here. And no git
    configuration of this PC."""
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.05, 0.1))
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def hub(tmp_path):
    h = ProjectsHub(tmp_path / "hub")
    h.new({**first_record(), "git_remote": ""})
    yield h
    h.stop()


@pytest.fixture
def pc(qapp, make_window, tmp_path, hub):
    """``pc(name)``: a PC with a 1.4.6 that has taken the project in, updated to this version.
    ``w`` is its window, not connected yet."""
    def make(name="mine", pids=(PID,), backed_up=True, git=True, before=None):
        app = tmp_path / name
        if not app.exists():
            mgr = ProjectManager(str(app / "projects.json"), str(app / "hub_cache"))
            for pid in pids:
                p = mgr.apply_hub_record(hub.record(pid))
                if git:
                    repo = ProjectRepo(p.path)
                    assert repo.commit("start")
                    if backed_up:
                        assert repo.back_up(str(tmp_path / "backups"))[0]
                if before is not None:
                    before(mgr, p)
        w = make_window(app_dir=app)
        w._confirm = lambda *_a: True
        said = []
        w.statusBar().messageChanged.connect(lambda m: said.append(m) if m else None)
        r = w._hub_records
        return SimpleNamespace(
            w=w, r=r, mgr=w._project_mgr, said=said,
            folder=os.path.join(str(app), "hub_cache", PID),
            settled=lambda timeout=15.0: pump(qapp, lambda: records_idle(w), timeout))
    return make


def connected(qapp, hub, it, pid=PID):
    """``it`` is connected, and through with the hub's first records."""
    hub.connect(it.w)
    assert pump(qapp, lambda: it.mgr.is_on_hub(pid))
    assert it.settled()
    return it


def read(it, rel, pid=PID):
    with open(os.path.join(os.path.dirname(it.folder), pid, rel), encoding="utf-8") as fh:
        return json.load(fh)


def titles(doc):
    return [p["title"] for p in doc["layout"]["panels"]]


def retitle(i, title):
    """A colleague's change to a record: chart ``i`` of Main has a new title."""
    def change(rec):
        doc = json.loads(rec["layouts"]["Main"])
        doc["layout"]["panels"][i]["title"] = title
        rec["layouts"] = {**rec["layouts"], "Main": json.dumps(doc, indent=2)}
    return change


def retitle_here(it, i, title, pid=PID):
    """The user does it here, as an autosave writes the open layout."""
    p = it.mgr.hub_copy(pid)
    doc = read(it, MAIN, pid)
    doc["layout"]["panels"][i]["title"] = title
    with open(p.layout_path("Main"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    it.w._republish_if_hub(p)


def bookmarks(rec):
    return [w["name"] for w in rec["windows"]]


def bookmark(it, name, pid=PID):
    p = it.mgr.hub_copy(pid)
    p.add_window(name, 1.0, 2.0)
    it.w._republish_if_hub(p)


def note(it, kind, pid=PID):
    return os.path.join(os.path.dirname(it.folder), f"{pid}.{kind}")


class Gate:
    """Holds back a method that a worker calls, until ``open`` is set."""
    def __init__(self, monkeypatch, cls, name):
        self.open, self.there = threading.Event(), threading.Event()
        real = getattr(cls, name)

        def gated(*a, **k):
            assert threading.current_thread() is not threading.main_thread()
            self.there.set()
            assert self.open.wait(20.0)
            return real(*a, **k)
        monkeypatch.setattr(cls, name, gated)


# --- two people at the same time -----------------------------------------------------------------

def test_what_two_people_change_at_the_same_time_both_stays(qapp, pc, hub):
    """Our record comes to the hub a moment after a colleague's of the same version. 1.4.6
    then replaced ours, and said so; now there is nothing to say."""
    it = connected(qapp, hub, pc())
    it.w._switch_project(PID)
    hub.before = lambda _ours: hub.colleague(PID, retitle(0, "by a colleague"))
    bookmark(it, "mine")
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))
    assert it.settled()
    for rec in (hub.record(PID), it.mgr.hub_copy(PID).to_record()):
        assert bookmarks(rec) == ["w0", "w1", "w2", "mine"]
        assert titles(json.loads(rec["layouts"]["Main"]))[0] == "by a colleague"
    assert [taken for _rec, taken in hub.came] == [False, True]
    assert not [m for m in it.said if "colli" in m or "superseded" in m or "replaced" in m]


def test_a_second_bench_gets_it_and_answers_nothing(qapp, pc, hub):
    a, b = pc("a"), pc("b")
    connected(qapp, hub, a), connected(qapp, hub, b)
    bookmark(a, "from a")
    retitle_here(b, 1, "from b")
    done = lambda rec: ("from a" in bookmarks(rec)      # noqa: E731
                        and titles(json.loads(rec["layouts"]["Main"]))[1] == "from b")
    assert pump(qapp, lambda: done(hub.record(PID)))
    assert pump(qapp, lambda: all(done(x.mgr.hub_copy(PID).to_record()) for x in (a, b)))
    assert a.settled() and b.settled()
    n = len(hub.came)
    assert not pump(qapp, lambda: len(hub.came) > n, timeout=0.5)   # they have all said it


def test_the_open_project_shows_what_came(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    it.w._switch_project(PID)
    v = hub.colleague(PID, retitle(0, "new"), name="Renamed", span_t1=2e9)["version"]
    assert pump(qapp, lambda: "Renamed" in it.w.windowTitle())
    p = it.mgr.active
    assert (p.name, p.version, it.mgr.is_on_hub(PID)) == ("Renamed", v, True)
    assert titles(read(it, MAIN))[0] == "new"
    # and it is a commit of its own in the history
    log = lambda: subprocess.run(                       # noqa: E731
        ["git", "-C", it.folder, "log", "-1", "--format=%s"], capture_output=True,
        text=True).stdout.strip()
    assert pump(qapp, lambda: log() == f"Taken in from the hub (v{v})")


def test_every_edit_goes_up_also_of_a_project_that_is_not_open(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    assert it.mgr.active.id != PID
    from ferrodac.ui.appcontrol import build_control_surface
    real, it.w._gui_bridge = it.w._gui_bridge, SimpleNamespace(     # (no other thread here)
        post_and_wait=lambda fn, **_kw: fn())
    surface = build_control_surface(it.w)
    it.w._gui_bridge = real
    surface.dispatch("project.set_description",
                     {"id": PID, "description": "what it is about"})
    assert pump(qapp, lambda: hub.record(PID)["description"] == "what it is about")
    surface.dispatch("project.rename", {"id": PID, "name": "Another name"})
    assert pump(qapp, lambda: hub.record(PID)["name"] == "Another name")
    assert hub.record(PID)["description"] == "what it is about"


# --- while a merge runs ---------------------------------------------------------------------------

def test_an_edit_while_a_merge_runs(qapp, pc, hub, monkeypatch):
    """It goes up after it, and in the user interface nothing waits for the worker."""
    it = connected(qapp, hub, pc())
    gate = Gate(monkeypatch, RecordStore, "put")
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, gate.there.is_set)
    t0 = time.monotonic()
    bookmark(it, "while it runs")
    bookmark(it, "and another")
    assert time.monotonic() - t0 < 0.5
    gate.open.set()
    assert pump(qapp, lambda: "and another" in bookmarks(hub.record(PID)))
    assert it.settled()
    rec = hub.record(PID)
    assert bookmarks(rec)[3:] == ["while it runs", "and another"]
    assert titles(json.loads(rec["layouts"]["Main"]))[0] == "by a colleague"
    assert it.mgr.hub_copy(PID).to_record()["layouts"] == rec["layouts"]


@pytest.mark.parametrize("git", [True, False])
def test_many_records_at_a_connect_are_the_worker_s_work(qapp, pc, hub, monkeypatch, git):
    """After a weekend every project is news when the link comes. In 1.4.6 the window stood
    still for 0.8 s with 50 of 2 MB, because its thread wrote the layouts. Who does that can
    be asked on a PC of any speed. Without git the way of 1.4.6 stays, so there it is that
    thread: the question is asked right."""
    pids = [PID, *(f"more{i}" for i in range(5))]  # (a project new here has no history yet)
    for pid in pids[1:]:
        hub.new({**first_record(), "id": pid, "name": pid, "git_remote": ""})
    it = pc(pids=pids, git=git)
    assert it.settled()
    for pid in pids:
        hub.colleague(pid, retitle(0, "after the weekend"))
    gui, by_gui, by_worker = threading.get_ident(), set(), set()

    def noted(real):
        def call(path, *a, **k):
            if isinstance(path, str) and path.startswith(os.path.dirname(it.folder)) and (
                    "Main" in os.path.basename(path)):
                (by_gui if threading.get_ident() == gui else by_worker).add(path)
            return real(path, *a, **k)
        return call
    monkeypatch.setattr("builtins.open", noted(open))
    monkeypatch.setattr(os, "replace", noted(os.replace))
    hub.connect(it.w)
    assert pump(qapp, lambda: all(map(it.mgr.is_on_hub, pids))) and it.settled()
    monkeypatch.undo()
    assert {titles(read(it, MAIN, pid))[0] for pid in pids} == {"after the weekend"}
    assert (not by_gui and by_worker) if git else by_gui, (by_gui, by_worker)


def test_nothing_waits_for_a_folder_that_is_taken(qapp, pc, hub):
    """A git merge has the folder for a second: the user interface goes on, the record comes
    after it."""
    it = connected(qapp, hub, pc())
    held, done = threading.Event(), threading.Event()

    def merge():
        with project_lock(it.folder).hold("a merge"):
            held.set()
            done.wait(20.0)
    t = threading.Thread(target=merge)
    t.start()
    assert held.wait(5.0)
    probe = StallProbe(threshold=0.2)
    try:
        probe.arm()
        hub.colleague(PID, retitle(0, "late"))
        assert not pump(qapp, lambda: titles(read(it, MAIN))[0] == "late", timeout=1.0)
        assert not probe.stalls, probe.stalls[0]
    finally:
        probe.disarm()
        done.set()
        t.join()
        probe.close()
    assert pump(qapp, lambda: titles(read(it, MAIN))[0] == "late")


def test_what_a_turn_did_not_get_to_is_not_forgotten(qapp, pc, hub):
    """The deletion of the project comes while git has the folder. Only the bench that is told
    can take it out of its list; the hub says it once."""
    it = connected(qapp, hub, pc())
    held, done = threading.Event(), threading.Event()

    def merge():
        with project_lock(it.folder).hold("a merge"):
            held.set()
            done.wait(20.0)
    t = threading.Thread(target=merge)
    t.start()
    assert held.wait(5.0)
    try:
        hub.delete(PID)
        assert not pump(qapp, lambda: it.mgr.hub_copy(PID) is None, timeout=1.0)
    finally:
        done.set()
        t.join()
    assert pump(qapp, lambda: it.mgr.hub_copy(PID) is None)


def test_disconnected_while_a_merge_runs(qapp, pc, hub, monkeypatch):
    """What it brings back is not sent to the hub that is gone, nor to the next one before that
    has said what it has, and the project is not called listed. Records still on their way when
    the user disconnects are not taken in (until 1.4.6 they were, and the project was "on the
    hub" again)."""
    it = connected(qapp, hub, pc())
    gate = Gate(monkeypatch, RecordStore, "put")
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, gate.there.is_set)
    bookmark(it, "mine")
    link = it.w.hub._projects_from
    it.w.hub._project.emit(link, {**hub.record(PID), "version": 99, "name": "too late"})
    it.w.hub._project_link.emit(link, True)
    sent = []
    monkeypatch.setattr(it.w.hub, "publish_project", sent.append)
    it.w.hub.disconnect()
    gate.open.set()
    assert it.settled()
    assert not sent and not it.mgr.is_on_hub(PID) and not it.r._up
    assert it.mgr.hub_copy(PID).name == "n0"
    assert titles(read(it, MAIN))[0] == "by a colleague"        # (that one was in time)
    assert os.path.exists(note(it, "offline"))
    monkeypatch.undo()
    connected(qapp, hub, it)
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))


def test_a_link_that_only_broke(qapp, pc, hub):
    """The connection ends and comes back without anybody asking for it: what was edited
    meanwhile goes up, and so does an edit whose note was lost."""
    it = connected(qapp, hub, pc())
    hub.cut()
    p = it.mgr.hub_copy(PID)
    p.add_window("nobody was told", 1.0, 2.0)
    assert pump(qapp, lambda: "nobody was told" in bookmarks(hub.record(PID)))


def test_removed_while_a_merge_runs(qapp, pc, hub, monkeypatch):
    """The folder is left as it is, and nothing brings the project back but the hub."""
    it = connected(qapp, hub, pc())
    it.w.hub.disconnect()
    qapp.processEvents()
    bookmark(it, "mine")                # (a merge then, not a replacement)
    assert it.settled()
    hub.colleague(PID, retitle(0, "by a colleague"))
    before = read(it, MAIN)
    gate = Gate(monkeypatch, RecordStore, "put")
    hub.connect(it.w)
    assert pump(qapp, gate.there.is_set)
    it.w.hub.disconnect()
    it.w._navigator_edit("remove_project", {"id": PID})
    assert it.mgr.hub_copy(PID) is None
    gate.open.set()
    assert it.settled() and pump(qapp, lambda: it.r._running is None)
    assert it.mgr.hub_copy(PID) is None and read(it, MAIN) == before
    monkeypatch.undo()
    connected(qapp, hub, it)
    assert it.mgr.hub_copy(PID) is not None
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))
    assert titles(json.loads(hub.record(PID)["layouts"]["Main"]))[0] == "by a colleague"


@pytest.mark.parametrize("unsent", [False, True])
def test_deleted_by_a_colleague_while_a_merge_runs(qapp, pc, hub, monkeypatch, unsent):
    """The merge first, then the deletion: the project leaves the list, but not with work in it
    that no hub has. That is not published: it would undo the deletion for everybody."""
    it = connected(qapp, hub, pc())
    it.w._switch_project(PID)
    gate = Gate(monkeypatch, RecordStore, "put")
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, gate.there.is_set)
    if unsent:
        hub.open.clear()                # (the hub does not get it in time)
        bookmark(it, "mine")
    n = len(hub.came)
    hub.delete(PID)
    pump(qapp, lambda: False, timeout=0.3)
    assert it.mgr.hub_copy(PID) is not None
    gate.open.set()
    assert it.settled()
    assert pump(qapp, lambda: any("was deleted on the hub" in m for m in it.said))
    assert (it.mgr.hub_copy(PID) is not None) == unsent
    assert (it.mgr.active.id == PID) == unsent
    hub.open.set()
    if unsent:
        assert "mine" in bookmarks(it.mgr.hub_copy(PID).to_record())
        assert not it.mgr.is_on_hub(PID)
    else:
        assert not it.r._projects
        assert len(hub.came) == n


def test_deleted_with_work_in_it_that_nobody_has_noted(qapp, pc, hub):
    """Its note was lost, or another program did it: the files say it."""
    it = connected(qapp, hub, pc())
    it.mgr.hub_copy(PID).add_window("nobody was told", 1.0, 2.0)
    hub.delete(PID)
    assert pump(qapp, lambda: any("was deleted on the hub" in m for m in it.said))
    assert "nobody was told" in bookmarks(it.mgr.hub_copy(PID).to_record())
    assert os.path.exists(note(it, "offline"))


def test_listed_again_after_it_was_deleted(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    hub.delete(PID)
    assert pump(qapp, lambda: it.mgr.hub_copy(PID) is None)
    hub.new({**first_record(), "version": 9, "name": "Back", "git_remote": ""})
    assert pump(qapp, lambda: it.mgr.hub_copy(PID) is not None and it.r.merges(PID))
    assert it.settled()
    assert it.mgr.hub_copy(PID).name == "Back" and it.mgr.is_on_hub(PID)
    bookmark(it, "mine")
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))


def test_a_fault_of_ours_stops_one_project_and_loses_nothing(qapp, pc, hub, monkeypatch):
    """The other projects go on. An edit of the one that is stuck waits as well: published
    from a folder that a colleague's record is not in, it would undo what he did."""
    monkeypatch.setattr(RecordIntake, "QUIET_S", 0.1)
    hub.new({**first_record(), "id": OTHER, "git_remote": ""})
    it = connected(qapp, hub, pc(pids=(PID, OTHER)))
    real, faulty = ProjectRecords.work, [True]

    def work(self):
        if faulty and self.store.folder == it.folder:
            raise KeyError("a mistake")
        return real(self)
    monkeypatch.setattr(ProjectRecords, "work", work)
    hub.colleague(PID, retitle(0, "by a colleague"))
    hub.colleague(OTHER, name="goes on")
    assert pump(qapp, lambda: it.mgr.hub_copy(OTHER).name == "goes on")
    assert pump(qapp, lambda: any("an error in ferroDAC (KeyError" in m for m in it.said))
    n = len(hub.came)
    bookmark(it, "mine")
    assert not pump(qapp, lambda: len(hub.came) > n, timeout=0.5)
    faulty.clear()
    it.r._projects[PID].again = 0.0             # (five minutes later)
    it.r._due()
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))
    assert titles(json.loads(hub.record(PID)["layouts"]["Main"]))[0] == "by a colleague"


# --- the end of the app ------------------------------------------------------------------------------

def test_closed_right_after_an_edit(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    bookmark(it, "the last moment")
    it.w.close()
    assert "the last moment" in bookmarks(hub.record(PID))


@pytest.mark.parametrize("more", [False, True])
def test_closed_before_the_record_of_the_last_edit_came_back(qapp, pc, hub, monkeypatch, more):
    """The hub has answered that it has it. So what a colleague makes of it later is no second
    opinion. ``more``: and there was an edit after that one."""
    it = connected(qapp, hub, pc())
    monkeypatch.setattr(it.w.hub, "_on_project_gui", lambda _rec: None)     # the record is late
    retitle_here(it, 0, "ours")
    assert pump(qapp, lambda: it.w.hub.project_taken(PID) == hub.record(PID)["version"])
    if more:
        monkeypatch.setattr(it.r, "_start", lambda edits=False: False)
        retitle_here(it, 1, "the last moment")
    it.w.close()
    assert not os.path.exists(note(it, "sent")) and os.path.exists(note(it, "offline")) is more
    hub.colleague(PID, retitle(0, "theirs, knowing ours"))
    again = connected(qapp, hub, pc())
    assert pump(qapp, lambda: titles(read(again, MAIN))[0] == "theirs, knowing ours")
    assert again.settled() and not read(again, MAIN).get("_conflicts")
    if more:
        assert pump(qapp, lambda: "the last moment" in hub.record(PID)["layouts"]["Main"])
        assert not json.loads(hub.record(PID)["layouts"]["Main"]).get("_conflicts")


@pytest.mark.parametrize("at", ["busy", "no link", "no answer"])
def test_closed_before_an_edit_could_go_up(qapp, pc, hub, monkeypatch, at):
    """It is noted, the close does not take longer than it may, and the next start sends it.
    What the hub has answered is only noted where no worker can still be writing."""
    it = connected(qapp, hub, pc())
    told: list = []
    closing = ProjectRecords.closing

    def tells(self, taken):
        told.append(self.store.folder)
        closing(self, taken)
    monkeypatch.setattr(ProjectRecords, "closing", tells)
    if at == "busy":
        gate = Gate(monkeypatch, RecordStore, "put")
        hub.colleague(PID, retitle(0, "by a colleague"))
        assert pump(qapp, gate.there.is_set)
    elif at == "no link":
        it.w.hub.disconnect()
    else:
        hub.open.clear()
    bookmark(it, "the last moment")
    t0 = time.monotonic()
    it.r.close()
    assert time.monotonic() - t0 < 1.3
    assert "the last moment" not in bookmarks(hub.record(PID))
    assert (it.folder in told) is (at == "no answer")
    if at == "busy":
        assert os.path.exists(note(it, "offline"))
        gate.open.set()                 # (else the worker is waited for)
    if at == "no answer":
        assert os.path.exists(note(it, "sent"))
        monkeypatch.setattr(hub, "_put", lambda _wire: False)       # it never came there
        hub.open.set()
    it.w.close()
    monkeypatch.undo()
    again = connected(qapp, hub, pc())
    assert again.w is not it.w
    assert pump(qapp, lambda: "the last moment" in bookmarks(hub.record(PID)))
    assert pump(qapp, lambda: not os.path.exists(note(it, "offline")))
    assert bookmarks(hub.record(PID)).count("the last moment") == 1


def test_a_merge_that_was_cut_off_is_finished_before_the_projects_are_read(
        qapp, pc, hub, monkeypatch):
    it = connected(qapp, hub, pc())

    def dies(*_a, **_k):
        raise SystemError("as if the power went")
    monkeypatch.setattr(RecordStore, "put", dies)
    hub.colleague(PID, retitle(0, "by a colleague"), name="Renamed")
    assert pump(qapp, lambda: os.path.exists(note(it, "taking")))
    assert pump(qapp, lambda: "an error in ferroDAC" in it.r._projects[PID].why)
    monkeypatch.undo()
    it.w.close()
    assert read(it, "project.json")["name"] == "n0"
    again = pc()
    assert again.mgr.hub_copy(PID).name == "Renamed"        # with no hub, and no turn yet
    assert not os.path.exists(note(it, "taking"))


# --- after an older version, and before one --------------------------------------------------------------

def test_the_first_edit_after_the_update_deletes_a_layout(qapp, pc, hub, monkeypatch):
    """Before anything has looked at the project. A layout that is missing without an edit is
    one that 1.4.x could not write, and nobody shall lose it: this one was deleted."""
    gate = Gate(monkeypatch, RecordStore, "usable")
    it = pc()
    assert pump(qapp, gate.there.is_set)
    it.w._switch_project(PID)
    it.w._navigator_edit("delete_layout", {"path": it.mgr.active.layout_path("Second")})
    gate.open.set()
    connected(qapp, hub, it)
    assert pump(qapp, lambda: "Second" not in hub.record(PID)["layouts"])
    assert it.settled() and not os.path.exists(it.mgr.active.layout_path("Second"))


@pytest.mark.parametrize("does", ["rename_layout", "delete_layout"])
def test_a_layout_deleted_or_renamed_here_is_so_for_everybody(qapp, pc, hub, monkeypatch, does):
    """In a folder where ferroDAC has noted a deletion before: one that is gone without being
    noted would count as missing, stay in the record, and be back at the next start."""
    from qtpy.QtWidgets import QInputDialog
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Third", True))
    it = connected(qapp, hub, pc())
    gitnotes.deleted(it.folder, "layouts/of long ago.json")
    it.w._switch_project(PID)
    it.w._navigator_edit(does, {"path": it.mgr.active.layout_path("Second")})
    left = ["Main", "Third"] if does == "rename_layout" else ["Main"]
    assert pump(qapp, lambda: sorted(hub.record(PID)["layouts"]) == left)
    assert it.settled()
    it.w.close()
    it = connected(qapp, hub, pc())
    assert sorted(hub.record(PID)["layouts"]) == it.mgr.hub_copy(PID).layouts() == left


def test_an_edit_while_the_project_is_looked_at(qapp, pc, hub, monkeypatch):
    """The look may have read the files before it: they are looked at again."""
    gate = Gate(monkeypatch, ProjectRecords, "work")
    looks = []
    real = RecordStore.usable
    monkeypatch.setattr(RecordStore, "usable", lambda s: (looks.append(1), real(s))[1])
    it = pc()
    assert pump(qapp, gate.there.is_set)
    bookmark(it, "early")
    gate.open.set()
    assert it.settled() and len(looks) == 2 and it.r.merges(PID)
    connected(qapp, hub, it)
    assert pump(qapp, lambda: "early" in bookmarks(hub.record(PID)))


def test_layouts_that_went_while_the_app_was_closed_are_back(qapp, pc, hub):
    """Not deleted by anybody here: tidied up, or a virus scanner. No colleague loses them,
    and the history has them before a git sync could say that they are deleted."""
    it = connected(qapp, hub, pc())
    it.w.close()
    shutil.rmtree(os.path.join(it.folder, "layouts"))
    it = connected(qapp, hub, pc())
    assert pump(qapp, lambda: os.path.exists(os.path.join(it.folder, "layouts/Second.json")))
    assert it.settled() and not hub.came
    assert titles(read(it, MAIN)) == titles(json.loads(hub.record(PID)["layouts"]["Main"]))
    status = lambda: subprocess.run(                    # noqa: E731
        ["git", "-C", it.folder, "status", "--porcelain", "layouts"], capture_output=True,
        text=True).stdout
    assert pump(qapp, lambda: not status())


@pytest.mark.parametrize("taken", [False, True])
def test_1_4_6_was_closed_before_the_hub_answered(qapp, pc, hub, taken):
    """Its last publish is known by the version in project.json; the hub has it, or not. A
    colleague has changed the project since."""
    def published(_mgr, p):
        p.add_window("by 1.4.6", 1.0, 2.0)
        rec = p.bump()
        if taken:
            hub.new(rec)
    it = pc(before=published)
    hub.colleague(PID, retitle(0, "by a colleague"))
    connected(qapp, hub, it)
    assert pump(qapp, lambda: "by 1.4.6" in bookmarks(hub.record(PID)))
    assert it.settled()
    for rec in (hub.record(PID), it.mgr.hub_copy(PID).to_record()):
        assert bookmarks(rec) == ["w0", "w1", "w2", "by 1.4.6"]
        assert titles(json.loads(rec["layouts"]["Main"]))[0] == "by a colleague"


def test_1_4_6_installed_again_finds_its_notes(qapp, pc, hub):
    """An edit that no hub has, and a project.json one version ahead: it publishes that."""
    it = connected(qapp, hub, pc())
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, lambda: titles(read(it, MAIN))[0] == "by a colleague")
    assert it.settled()
    it.w.hub.disconnect()
    bookmark(it, "mine")
    assert it.settled()
    it.w.close()
    old = ProjectManager(str(os.path.dirname(os.path.dirname(it.folder)) + "/projects.json"),
                         os.path.dirname(it.folder))        # (its way is still in here)
    rec = hub.record(PID)
    assert old.applied_record(PID) == (rec["version"], rec)
    assert old.offline_base(PID) == rec["version"] and not old.offline_loss(rec)
    p = old.apply_hub_record(rec)
    assert p.version == rec["version"] + 1 and "mine" in bookmarks(p.to_record())


# --- the way of 1.4.6, where records cannot be merged ------------------------------------------------------

def no_git(monkeypatch):
    monkeypatch.setattr("ferrodac.core.gitbin.probe_git",
                        lambda *_a: GitProbe(False, error="git is not there"))


@pytest.mark.parametrize("why", ["no git on this PC", "no history yet", "no note"])
def test_a_project_that_cannot_be_merged_stays_as_it_was(qapp, pc, hub, monkeypatch, why):
    """At once, on the way of 1.4.6: a record replaces, an edit is published, and an edit made
    without a link is said to be replaced."""
    if why == "no git on this PC":
        no_git(monkeypatch)
    it = pc(git=why != "no history yet")
    if why == "no note":
        assert it.settled()
        with open(note(it, "applied"), "w") as fh:
            fh.write("{")
    hub.connect(it.w)
    assert pump(qapp, lambda: it.mgr.is_on_hub(PID) and it.r._git_runs is not None)
    assert it.settled()
    came = {**hub.record(PID), "version": 6, "name": "At once"}
    if why == "no note":                # the first one is what writes it
        assert it.mgr.hub_copy(PID).name == "n0" and it.r.merges(PID)
        return
    it.w.hub._on_project_gui(came)
    assert it.mgr.hub_copy(PID).name == "At once" and not it.r.merges(PID)
    with open(note(it, "applied")) as fh:
        assert "app" not in json.load(fh)
    n = len(hub.came)
    sent = []
    monkeypatch.setattr(it.w.hub, "publish_project", sent.append)
    bookmark(it, "mine")
    assert [r["version"] for r in sent] == [7] and len(hub.came) == n
    it.w.hub.disconnect()
    bookmark(it, "offline")
    it.w.hub._on_project_gui({**came, "version": 9, "windows": []})
    assert pump(qapp, lambda: any("replaced changes made here offline" in m for m in it.said))
    assert bookmarks(it.mgr.hub_copy(PID).to_record()) == []


def test_what_waited_for_git_goes_the_old_way_when_there_is_none(qapp, pc, hub, monkeypatch):
    """Whether git runs is known a moment after the start; the hub may be faster."""
    gate = Gate(monkeypatch, RecordStore, "usable")
    may = threading.Event()

    def probe(*_a):
        may.wait(20.0)
        return GitProbe(False, error="git is not there")
    monkeypatch.setattr("ferrodac.core.gitbin.probe_git", probe)
    gate.open.set()
    it = pc()
    assert pump(qapp, lambda: it.r.merges(PID))
    hub.colleague(PID, name="Renamed")
    hub.connect(it.w)
    assert not pump(qapp, lambda: it.mgr.is_on_hub(PID), timeout=0.5)
    may.set()
    assert pump(qapp, lambda: it.mgr.is_on_hub(PID))
    assert it.mgr.hub_copy(PID).name == "Renamed" and not it.r._projects
    bookmark(it, "mine")
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))


def test_a_project_changes_over_with_its_first_commit(qapp, pc, hub, tmp_path):
    """Made on this PC, or new here: there is no history yet. The first sync makes one, and
    from then on its records are merged."""
    it = connected(qapp, hub, pc(git=False))
    assert not it.r.merges(PID)
    bookmark(it, "before")
    assert pump(qapp, lambda: "before" in bookmarks(hub.record(PID)))
    assert ProjectRepo(it.folder).commit("first")
    it.w._on_project_synced(PID, [])
    assert pump(qapp, lambda: it.r.merges(PID))
    assert it.settled()
    hub.before = lambda _ours: hub.colleague(PID, retitle(0, "by a colleague"))
    bookmark(it, "after")
    assert pump(qapp, lambda: "after" in bookmarks(hub.record(PID)))
    rec = hub.record(PID)
    assert titles(json.loads(rec["layouts"]["Main"]))[0] == "by a colleague"


def test_the_history_is_gone_while_the_app_runs(qapp, pc, hub):
    """Somebody has deleted ``.git``: nothing could be put back any more, so records replace
    again. The one that could not be merged is not forgotten, nor is the edit."""
    it = connected(qapp, hub, pc())
    os.rename(os.path.join(it.folder, ".git"), it.folder + "-git")
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, lambda: titles(read(it, MAIN))[0] == "by a colleague")
    assert not it.r.merges(PID) and not it.mgr.hub_copy(PID).merged
    bookmark(it, "mine")
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)))


def test_the_address_of_the_repository_comes_later(qapp, pc, hub):
    """The deployed hub sends it at the version the project has already."""
    it = connected(qapp, hub, pc())
    url = "https://git.example/org/p0.git"
    wire = next(p for p in hub.table.project_snapshot() if p.id == PID)
    late = type(wire)()
    late.CopyFrom(wire)
    late.git_remote = url
    n = len(hub.came)
    for q in hub._links:
        q.put(late)
    assert pump(qapp, lambda: it.mgr.hub_git_remote(PID) == url)
    assert read(it, "project.json")["git_remote"] == url
    assert it.settled() and len(hub.came) == n


def test_the_lab_is_never_merged(qapp, pc, hub):
    """Its folder is the newer version's, even where it looks like any project."""
    lab = {**first_record(), "id": LAB_PROJECT_ID, "git_remote": ""}
    it = connected(qapp, hub, pc())
    p = it.mgr.apply_hub_record(lab)
    assert ProjectRepo(p.path).commit("start")
    it.w.hub._on_project_gui({**lab, "version": 6, "name": "Newer"})
    it.r.synced(LAB_PROJECT_ID, [])
    it.w._republish_if_hub(p)
    assert it.settled() and LAB_PROJECT_ID not in it.r._projects
    assert it.mgr.hub_copy(LAB_PROJECT_ID).name == "Newer"
    assert all(rec["id"] != LAB_PROJECT_ID for rec, _taken in hub.came)


@pytest.mark.parametrize("how", ["shared", "made on the hub"])
def test_what_starts_here_is_noted_as_sent_before_anything_can_answer(
        qapp, pc, hub, monkeypatch, tmp_path, how):
    """A colleague's record can come before the answer. What he has then can only come from
    what we sent, so that has to be known."""
    it = connected(qapp, hub, pc())
    monkeypatch.setattr(type(it.w.hub), "connected", property(lambda _s: True))
    order = []
    write, applied = RecordStore.write, ProjectManager._write_note
    monkeypatch.setattr(RecordStore, "write", lambda s, kind, data: (
        order.append((kind, len(hub.came))), write(s, kind, data)))
    monkeypatch.setattr(ProjectManager, "_write_note", lambda s, pid, kind, data: (
        order.append((kind, len(hub.came))), applied(s, pid, kind, data)))
    if how == "shared":
        it.w._share_project(it.mgr.track(str(tmp_path / "Mine"), "Mine").id)
    else:
        monkeypatch.setattr("ferrodac.ui.app.QInputDialog.getText", lambda *_a: ("Mine", True))
        it.w._add_project_hub()
    made = lambda: [r for r, _taken in hub.came if r["name"] == "Mine"]     # noqa: E731
    assert pump(qapp, made)
    assert order[:2] == [("sent", 0), (".applied", 0)]
    pid = made()[0]["id"]
    with open(note(it, "sent", pid)) as fh:
        sent = json.load(fh)
    assert (sent["id"], sent["version"], sent["name"]) == (pid, 1, "Mine")
    assert pump(qapp, lambda: it.mgr.applied_record(pid)[0] >= 1)


# --- the backup before the first merge ---------------------------------------------------------------------

def both_changed(qapp, hub, it, pids):
    """Every one of the projects is changed here and there while there is no link."""
    for pid in pids:
        bookmark(it, "mine", pid)
        hub.colleague(pid, retitle(0, "by a colleague"))
    assert it.settled()


def test_one_backup_at_a_time_and_the_open_project_first(qapp, pc, hub, monkeypatch, tmp_path):
    pids = [PID, OTHER, "p2", "p3"]
    for pid in pids[1:]:
        hub.new({**first_record(), "id": pid, "name": pid, "git_remote": ""})
    it = pc(pids=pids, backed_up=False)
    assert it.settled()
    it.w._switch_project("p2")
    both_changed(qapp, hub, it, pids)
    now, most, order = [], [], []
    real = ProjectRepo.back_up

    def slow(repo, *a, **k):
        order.append(os.path.basename(repo.path))
        now.append(1)
        most.append(len(now))
        time.sleep(0.1)
        try:
            return real(repo, *a, **k)
        finally:
            now.pop()
    monkeypatch.setattr(ProjectRepo, "back_up", slow)
    assert not (tmp_path / "mine" / BACKUP_DIR).exists()
    hub.connect(it.w)
    assert pump(qapp, lambda: all("mine" in bookmarks(hub.record(p)) for p in pids))
    assert sorted(order) == sorted(pids) and max(most) == 1
    assert order.index("p2") <= 1           # (one may have been on its way)
    for pid in pids:
        assert titles(json.loads(hub.record(pid)["layouts"]["Main"]))[0] == "by a colleague"
    made = os.listdir(tmp_path / "mine" / BACKUP_DIR)
    assert len([n for n in made if n.endswith(".bundle")]) == 4


def test_no_backup_no_merge_and_the_user_is_told(qapp, pc, hub, monkeypatch):
    """The disk for the backups is full. Nothing of either side is touched, the chip speaks
    also of a project that is not open, and one line per reason is enough. What is edited now
    cannot go up either, and the chip does not promise it. It goes on by itself."""
    monkeypatch.setattr(RecordIntake, "QUIET_S", 0.2)
    it = pc(backed_up=False)
    assert it.settled()
    both_changed(qapp, hub, it, [PID])
    full = [True]
    real = ProjectRepo.back_up
    monkeypatch.setattr(ProjectRepo, "back_up", lambda repo, *a, **k: (
        (False, "the disk is full") if full else real(repo, *a, **k)))
    hub.connect(it.w)
    text = f"Project “n0”: {WAITING}: the disk is full"
    assert pump(qapp, lambda: text in it.said)
    assert it.mgr.active.id != PID
    assert it.w._sync_chip.text() == f"⚠ {text}" and it.w._sync_chip.isVisibleTo(it.w)
    assert "Nothing is lost, but what you change in it waits too" in it.w._sync_chip.toolTip()
    bookmark(it, "and later")
    assert it.settled() and not hub.came
    here = it.mgr.hub_copy(PID).to_record()
    p = it.r._projects[PID]
    for _ in range(3):
        n = p.again
        assert n - time.monotonic() > 200           # not before some minutes …
        p.again = 0.0                               # … which are over now
        p.records.no_backup = 0.0
        it.r._due()
        assert pump(qapp, lambda n=n: p.again not in (None, 0.0) and p.again != n)
    assert it.said.count(text) == 1
    assert it.mgr.hub_copy(PID).to_record() == here
    full.clear()
    p.again = p.records.no_backup = 0.0
    it.r._due()
    assert pump(qapp, lambda: bookmarks(hub.record(PID))[3:] == ["mine", "and later"])
    assert titles(read(it, MAIN))[0] == "by a colleague"
    assert it.settled() and not it.w._sync_chip.text()


def test_waiting_for_the_backup_of_others_is_no_problem(qapp, pc, hub, monkeypatch):
    """The first connect after the update, and each project needs one: they are made one after
    the other. One line says so, and no chip steps through the names of all."""
    monkeypatch.setattr(RecordIntake, "QUIET_S", 0.2)
    pids = [PID, OTHER, "p2", "p3"]
    for pid in pids[1:]:
        hub.new({**first_record(), "id": pid, "name": pid, "git_remote": ""})
    it = pc(pids=pids, backed_up=False)
    assert it.settled()
    both_changed(qapp, hub, it, pids)
    real, chips = ProjectRepo.back_up, []
    monkeypatch.setattr(ProjectRepo, "back_up", lambda *a, **k: (time.sleep(0.4), real(*a, **k))[1])
    it.w._project_sync.changed.connect(lambda _pid: chips.append(it.w._sync_chip.text()))
    hub.connect(it.w)
    assert pump(qapp, lambda: all("mine" in bookmarks(hub.record(p)) for p in pids))
    said = [m for m in it.said if "acking up" in m or WAITING in m]
    assert len(said) == 1 and said[0].endswith("projects before changes from the hub are merged")
    assert not any(chips)


def test_no_git_sync_while_a_merge_is_half_in_the_folder(qapp, pc, hub, monkeypatch):
    """On Windows a file that another program has open cannot be replaced. What git would commit
    now is neither the one state nor the other."""
    it = connected(qapp, hub, pc())
    it.w._switch_project(PID)
    sync = it.w._project_sync
    monkeypatch.setattr(sync, "remote_for", lambda _pid: "file:///nowhere")
    sync._connected = True
    assert sync.eligible(PID)
    real = RecordStore.put
    held = [True]
    monkeypatch.setattr(RecordStore, "put", lambda s, changes: (
        Put(held={MAIN: "Main.json is open"}) if held else real(s, changes)))
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, lambda: it.r.busy(PID))
    assert "half in the folder" in sync.eligible(PID).reason and not sync.touch(PID)
    assert it.r._projects[PID].why == "Main.json is open"       # (and no error numbers)
    held.clear()
    assert pump(qapp, lambda: titles(read(it, MAIN))[0] == "by a colleague")
    assert pump(qapp, lambda: bool(sync.eligible(PID)))


# --- what the user is told -------------------------------------------------------------------------------------

def test_git_can_ask_which_records_this_pc_has_heard_of(qapp, pc, hub, tmp_path):
    """On its own thread, and while more of them come."""
    it = pc()
    assert it.settled()
    first = it.r.known(it.folder)
    assert [n for n, _at, _docs in first] == [5] and not it.r.known(str(tmp_path))
    connected(qapp, hub, it)
    asked, stop = [], threading.Event()

    def git() -> None:
        while not stop.is_set():
            asked.append([n for n, _at, _docs in it.r.known(os.path.join(it.folder, ""))])
            time.sleep(0.001)
    t = threading.Thread(target=git)
    t.start()
    for n in range(3):
        hub.colleague(PID, retitle(0, f"t{n}"))
        assert pump(qapp, lambda n=n: titles(read(it, MAIN))[0] == f"t{n}")
    stop.set()
    t.join()
    known = it.r.known(it.folder)
    assert [n for n, _at, _docs in known] == [5, 6, 7, 8] and [5] in asked
    assert titles(json.loads(known[-1][2][MAIN]))[0] == "t2" and len(first) == 1


def test_an_edit_is_on_its_way_from_the_first_moment_on(qapp, pc, hub, monkeypatch):
    """Git's sync asks for it, and waits: also if it was made while the worker was at something
    else, until a worker has looked at it, and until the hub has answered."""
    it = connected(qapp, hub, pc())
    began, go, real = [], threading.Semaphore(0), ProjectRecords.work

    def work(self):
        began.append(1)
        assert go.acquire(timeout=20.0)
        return real(self)
    monkeypatch.setattr(ProjectRecords, "work", work)
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, lambda: len(began) == 1) and not it.r.sending(PID)
    hub.open.clear()
    bookmark(it, "mine")
    assert it.r.sending(PID)
    go.release()                                        # that one is in, now comes the edit
    assert pump(qapp, lambda: len(began) == 2) and it.r.sending(PID)
    go.release(100)
    assert not pump(qapp, lambda: not it.r.sending(PID), 0.3)
    hub.open.set()
    assert pump(qapp, lambda: "mine" in bookmarks(hub.record(PID)) and not it.r.sending(PID))


def test_a_record_that_comes_while_git_puts_files_in(qapp, pc, hub, monkeypatch):
    """It goes in after that, and a wait of a moment is nothing to tell the user."""
    it = connected(qapp, hub, pc())
    monkeypatch.setattr(ProjectRecords, "RETRY", (0.05,))
    journal = gitnotes.path(it.folder, "merge.json")
    with open(journal, "w", encoding="utf-8") as fh:
        fh.write("{}")
    hub.colleague(PID, retitle(0, "by a colleague"))
    assert pump(qapp, lambda: it.r._projects[PID].why)
    assert "what git brought" in it.r._projects[PID].why and it.r.problem(PID) == ("", "")
    assert titles(read(it, MAIN))[0] != "by a colleague" and not it.r.busy(PID)
    os.remove(journal)
    assert it.settled() and titles(read(it, MAIN))[0] == "by a colleague"
    assert not [m for m in it.said if "waiting" in m]


def test_a_question_is_said_once(qapp, pc, hub):
    """Both gave the same chart another title."""
    it = connected(qapp, hub, pc())
    it.w.hub.disconnect()
    retitle_here(it, 0, "mine")
    hub.colleague(PID, retitle(0, "by a colleague"))
    text = ("Project “n0”: 1 change meets a colleague's. One of the two counts now, the other "
            "one is kept. To choose: Project ▸ Changes to decide…")
    connected(qapp, hub, it)
    assert pump(qapp, lambda: text in it.said)
    hub.colleague(PID, retitle(1, "something else"))
    assert pump(qapp, lambda: titles(read(it, MAIN))[1] == "something else")
    assert it.settled() and it.said.count(text) == 1


def test_a_question_that_a_save_has_raised_is_not_told_again(qapp, pc, hub):
    """The save has said so itself (test_layout_merging_save.py)."""
    it = connected(qapp, hub, pc())
    it.w.hub.disconnect()
    retitle_here(it, 0, "mine")
    entry = {"field": "layout/panels[chart-0]/title", "values": [{"value": "a"}]}
    it.r.told(PID, MAIN, [entry])
    it.r.told("another", MAIN, [entry])
    p = it.r._projects[PID]
    it.r._say(p, Done(asked=[(MAIN, dict(entry))]))
    assert p not in it.r._news.get(recordintake._ASKED, {})
    it.r._say(p, Done(asked=[(MAIN, {**entry, "values": []})]))
    assert p in it.r._news[recordintake._ASKED]


def test_a_channel_of_the_open_layout_with_another_id_is_said(qapp, pc, hub):
    """Two 1.4.x have counted to the same number."""
    it = connected(qapp, hub, pc())
    p = it.r._projects[PID]
    done = Done(renamed={MAIN: {"panel": {"slider-5": "slider-u1", "chart-5": "chart-u2"}}})
    it.r._say(p, done)
    assert not it.r._news, "nobody has that layout open"
    it.r._open_layout = lambda pid: MAIN if pid == PID else ""
    it.r._say(p, done)
    (line,) = it.r._news[recordintake._RENAMED][p]
    assert "slider-5 is slider-u1." in line and "chart" not in line


def test_what_there_is_to_say_of_many_projects_is_one_line(qapp, pc, hub):
    """After a weekend without a link. The status bar has room for one: of five lines within a
    tenth of a second only the last could be read."""
    pids = [PID, *(f"p{i}" for i in range(1, 7))]
    for pid in pids[1:]:
        hub.new({**first_record(), "id": pid, "name": f"n{pid[1]}", "git_remote": ""})
    it = pc(pids=pids)
    assert it.settled()
    for pid in pids:
        retitle_here(it, 0, "mine", pid)
        hub.colleague(pid, retitle(0, "by a colleague"))
    with open(os.path.join(it.folder, "layouts/Second.json"), "w") as fh:
        fh.write("{ half")
    connected(qapp, hub, it)
    assert pump(qapp, lambda: any("colleague's" in m for m in it.said))
    pump(qapp, lambda: False, timeout=0.5)
    (line,) = [m for m in it.said if "colleague's" in m or "set aside" in m]
    assert line.startswith("7 projects: changes meet a colleague's, and both versions are kept"
                           ". To choose, open each project: Project ▸ Changes to decide…: ")
    assert " and 2 more. Project “n0”: a damaged version of layouts/Second.json" in line


def test_a_damaged_file_is_set_aside_and_the_path_said(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    it.w.hub.disconnect()
    with open(os.path.join(it.folder, MAIN), "w") as fh:
        fh.write("{ half")
    hub.colleague(PID, retitle(0, "by a colleague"))
    connected(qapp, hub, it)
    assert pump(qapp, lambda: any("set aside" in m for m in it.said))
    path = next(m for m in it.said if "set aside" in m).rpartition(": ")[2]
    with open(path) as fh:
        assert fh.read() == "{ half"
    assert titles(read(it, MAIN))[0] == "by a colleague"


def test_a_change_of_ours_that_a_colleague_put_back(qapp, pc, hub, caplog):
    """Somebody with an older version has saved what he had on his screen."""
    caplog.set_level(logging.INFO, "ferrodac.recordintake")
    it = connected(qapp, hub, pc())
    retitle_here(it, 0, "mine")
    assert pump(qapp, lambda: hub.came and it.settled()
                and not os.path.exists(note(it, "offline")))
    hub.colleague(PID, retitle(0, "tMain1"))
    assert pump(qapp, lambda: any("1 change made here is gone again" in m for m in it.said))
    assert "a record has put back" in caplog.text and "Main.json" in caplog.text


def test_a_hub_that_was_restored(qapp, pc, hub):
    it = connected(qapp, hub, pc())
    hub.colleague(PID, retitle(0, "before the backup was taken"))
    hub.colleague(PID, retitle(1, "and after"))
    assert pump(qapp, lambda: titles(read(it, MAIN))[1] == "and after")
    assert it.settled()
    it.w.hub.disconnect()
    hub.table._projects.clear()
    hub.new({**first_record(), "version": 6, "modified": "2026-12-25T11:00:00+00:00",
             "name": "from the backup", "git_remote": ""})
    connected(qapp, hub, it)
    assert pump(qapp, lambda: any("back at an older state" in m for m in it.said))
    assert pump(qapp, lambda: titles(json.loads(
        hub.record(PID)["layouts"]["Main"]))[1] == "and after")
