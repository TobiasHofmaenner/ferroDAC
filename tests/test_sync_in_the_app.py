"""The merge of the sync in the real app: windows on a real link (projects_hub.py), whose
projects travel through a bare repository. What a start, an end, a Share, a new PC, an open
file, a missing one and a procedure from elsewhere do there. (The service alone, step by step:
test_projectsync.py; what a merge makes of the files: test_gitmerge.py.)"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from projects_hub import ProjectsHub, pump

from ferrodac.core import gitnotes, recordstate
from ferrodac.core.gitput import GitPut
from ferrodac.core.projectgit import ProjectRepo
from ferrodac.core.projectlock import ProjectLock
from ferrodac.core.projects import ProjectManager
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.store import retention
from ferrodac.ui.projectsync import ProjectSyncService
from tests.fleet.contents import PID, first_record
from tests.harness.fleet_bench import records_idle

pytestmark = pytest.mark.ui


class Dies(BaseException):
    """The app is gone from here on."""


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    """Every wait of a real day is short, the backup before the first sync does not ask for the
    2 GB of free space that the data store needs, and no git configuration of this PC counts."""
    monkeypatch.setattr(retention, "FLOOR_BYTES", 0)
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.05, 0.1))
    for name, value in {"SPREAD_S": 0.0, "TOUCH_COOLDOWN_S": 0.0, "RECORD_WAIT_S": 0.05,
                        "COMMIT_DEBOUNCE_MS": 50, "LATE_S": (0.3,)}.items():
        monkeypatch.setattr(ProjectSyncService, name, value)
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path):
    """The project's repository on the hub, empty."""
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return SimpleNamespace(url=str(bare), git=lambda *a: subprocess.run(
        ["git", "-C", str(bare), *a], capture_output=True, text=True, check=True).stdout)


@pytest.fixture
def hub(tmp_path):
    h = ProjectsHub(tmp_path / "hub")
    yield h
    h.stop()


@pytest.fixture
def pc(qapp, make_window, tmp_path, hub):
    """``pc(name)``: the app on a PC. ``it.open()``: connected, with the shared project open."""
    def make(name):
        w = make_window(app_dir=tmp_path / name)
        w._project_sync._allow_local = True             # (the repository is a folder here)
        w._confirm = lambda *_a: True
        w.hub.git_credential = lambda _pid: None        # (… and needs no password)
        w.hub.link_state.disconnect(w._on_hub_link)     # (what says it here, hangs: see start)
        w._git_identity = lambda: (name, f"{name}@example.com")
        said: list = []
        w.statusBar().messageChanged.connect(lambda m: said.append(m) if m else None)
        s = w._project_sync

        def idle():
            return records_idle(w) and not s.in_flight(PID) and not s.deferred(PID)

        def synced(reason="test", timeout=20.0):
            assert pump(qapp, idle, timeout)
            assert s.sync(PID, reason), (s.describe(PID), said)
            assert pump(qapp, idle, timeout)
            assert not s.last_error(PID), s.last_error(PID)

        def start():
            hub.connect(w)
            assert pump(qapp, lambda: w._project_mgr.is_on_hub(PID))
            s.set_connected(True)
            w._switch_project(PID)
            assert pump(qapp, idle, 20.0)
            return it
        it = SimpleNamespace(w=w, s=s, said=said, name=name, open=start, synced=synced, idle=idle,
                             folder=tmp_path / name / "hub_cache" / PID,
                             project=lambda: w._project_mgr.hub_copy(PID))
        return it
    return make


@pytest.fixture
def shared(hub, repo):
    return hub.new({**first_record(), "git_remote": repo.url})


def tree(folder) -> dict:
    """What git holds of a folder, by name."""
    names = subprocess.run(["git", "-C", str(folder), "ls-files", "-z"], capture_output=True,
                           text=True, check=True).stdout.split("\0")
    return {n: (Path(folder) / n).read_bytes() for n in names if n}


def lines(said, *words) -> list:
    return [m for m in said if any(w in m for w in words)]


FRIGHT = ("another version", "damaged", "missing", "oth sides", "switched off", "failed",
          "failing", "stays", "kept")


def colleague(repo, tmp_path, change, name="Ada"):
    """Somebody else with a clone changes files, ``change(folder)``, and publishes them."""
    folder = tmp_path / f"clone-{name}"
    if not folder.exists():
        ProjectRepo.clone(repo.url, str(folder), allow_local=True)
    r, author = ProjectRepo(str(folder)), (name, f"{name}@example.com")
    assert r.sync(author=author).ok
    change(folder)
    while not (res := r.sync(author=author)).ok:
        assert res.raced, res.message                   # (as the app does it)
    return folder


def writes(files: dict):
    def change(folder):
        for rel, text in files.items():
            path = Path(folder) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    return change


NOTES = {f"docs/{i}.md": f"note {i}\n" for i in (1, 2, 3)}


def dies(monkeypatch, step):
    def probe(now):
        if now == step:
            raise Dies
    monkeypatch.setattr(GitPut, "probe", staticmethod(probe))


# --- the first time ------------------------------------------------------------------------------

def test_a_project_that_nobody_has_synced_and_a_new_pc(qapp, pc, hub, shared, repo):
    """The first fills the empty repository, the second comes with a folder of its own, made from
    the hub's record. Nothing of that is worth a word, and in the end both have the same."""
    a = pc("a").open()
    writes({"reports/table.csv": "1\n"})(a.folder)
    a.synced()
    b = pc("b").open()
    b.synced()
    a.synced()
    assert (b.folder / "reports" / "table.csv").read_text() == "1\n"
    assert tree(a.folder) == tree(b.folder)
    assert not [n for n in tree(a.folder) if "(" in n]                  # (no copies)
    for it in (a, b):
        assert not lines(it.said, *FRIGHT), it.said


@pytest.mark.parametrize("first", ["the folder", "the copy"])
def test_a_project_is_shared(qapp, pc, hub, repo, monkeypatch, first):
    """Its folder on this PC publishes its history, and the hub's copy, which is another folder
    with a history of its own, is worked in from then on. Whichever of the two is first at the
    repository: the notes and pictures are in the copy, once, and nobody is asked anything."""
    real = ProjectRepo.set_remote
    monkeypatch.setattr(ProjectRepo, "set_remote",
                        lambda self, url, allow_local=False: real(self, url, allow_local=True))
    push = ProjectRepo.push

    def slow(self, cred=None):
        end = time.monotonic() + 10
        while not repo.git("for-each-ref") and time.monotonic() < end:
            time.sleep(0.02)
        return push(self, cred)
    if first == "the copy":
        monkeypatch.setattr(ProjectRepo, "push", slow)
    a = pc("a")
    p = a.w._project_mgr.active
    writes({"docs/README.md": "# What we do\n", "media/photo.jpg": "a photo"})(p.path)
    hub.connect(a.w)
    monkeypatch.setattr(type(a.w.hub), "connected", property(lambda _hub: True))
    a.w._share_project(p.id)
    assert pump(qapp, lambda: hub.record(p.id) is not None)
    a.s.set_connected(True)
    hub.colleague(p.id, git_remote=repo.url)            # (the hub has made the repository)
    copy = a.w._project_mgr.hub_copy(p.id)
    s = a.w._project_sync
    assert pump(qapp, lambda: records_idle(a.w) and lines(a.said, "Pushed the shared", "Couldn't")
                and s.synced_this_session(p.id) and not s.in_flight(p.id)
                and not s.deferred(p.id), 20.0)
    assert not s.last_error(p.id), s.last_error(p.id)
    # (a sync that was asked for while one was running begins a moment after that one)
    assert pump(qapp, lambda: "media/photo.jpg" in tree(copy.path) and not s.in_flight(p.id), 20.0)
    got = tree(copy.path)
    assert got["media/photo.jpg"] == b"a photo", sorted(got)
    assert got["docs/README.md"] == b"# What we do\n"
    assert not [n for n in got if "(" in n], sorted(got)
    assert not lines(a.said, *FRIGHT, "Couldn't"), a.said


# --- a start after an end in the middle ------------------------------------------------------------

@pytest.fixture
def half(qapp, pc, hub, shared, repo, tmp_path):
    """The folder of a PC whose app was gone after the first file of a merge."""
    a = pc("a").open()
    a.synced()
    a.w.close()
    colleague(repo, tmp_path, lambda folder: (
        writes(NOTES)(folder), _retitle(folder, "Second", 0, "by git")))
    with pytest.MonkeyPatch.context() as mp:
        dies(mp, "file docs/2.md")
        with pytest.raises(Dies):
            ProjectRepo(str(a.folder)).sync(author=("a", "a@example.com"))
    assert os.path.exists(gitnotes.path(str(a.folder), "merge.json"))
    assert not (a.folder / "docs" / "3.md").exists()
    return a.folder


def _retitle(folder, name, i, title):
    path = Path(folder) / "layouts" / f"{name}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["layout"]["panels"][i]["title"] = title
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _with_title(doc, i, title):
    doc["layout"]["panels"][i]["title"] = title
    return doc


def _title(folder, name, i):
    path = Path(folder) / "layouts" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))["layout"]["panels"][i]["title"]


def test_a_start_finishes_the_hub_s_record_and_then_the_merge(qapp, pc, hub, half, monkeypatch):
    """Both were only half in the folder when the power went. The window finds the project as if
    nothing had been, without a hub, and what it shows of it is right from the beginning."""
    from ferrodac.core.recordstate import RecordStore
    from ferrodac.core.sharedstate import Side
    from ferrodac.ui import recordintake

    journal = gitnotes.path(str(half), "merge.json")

    def gone(*_a, **_k):
        raise Dies
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(RecordStore, "put", gone)
        r = recordintake._records(RecordStore(str(half)), Side())
        r.link(True)
        r.heard(hub.colleague(PID, name="Renamed"))
        os.utime(journal, (time.time() - 100,) * 2)     # (else it would wait for the merge)
        with pytest.raises(Dies):
            r.work()
    assert os.path.exists(f"{half}.taking")
    os.utime(journal)
    left, begin = [], ProjectManager.__init__

    def reads(self, *a, **k):
        left.extend(p for p in (f"{half}.taking", journal) if os.path.exists(p))
        begin(self, *a, **k)
    monkeypatch.setattr(ProjectManager, "__init__", reads)
    a = pc("a")
    assert not left and a.project().name == "Renamed"
    assert not os.path.exists(f"{half}.taking")
    assert not os.path.exists(journal)
    assert {n: (half / n).read_text() for n in NOTES} == NOTES
    assert _title(half, "Second", 0) == "by git"
    a.open().synced()
    assert not lines(a.said, *FRIGHT), a.said
    # and the hub hears what had come by git: this bench was the one to take it in
    assert pump(qapp, lambda: "by git" in hub.record(PID)["layouts"]["Second"])


def test_a_start_does_not_wait_for_a_merge_that_takes_long(qapp, pc, half, monkeypatch):
    """The window comes up; the rest arrives as with any other sync, and is announced."""
    from ferrodac.ui import projectsync
    go, real = threading.Event(), ProjectRepo.late

    def late(self):
        assert threading.current_thread() is not threading.main_thread()
        assert go.wait(20.0)
        return real(self)
    monkeypatch.setattr(ProjectRepo, "late", late)
    monkeypatch.setattr(projectsync.finish_open_merges, "__defaults__", (0.2,))
    a, came = pc("a"), []
    a.s.synced.connect(lambda pid, files: came.extend(files))
    assert not (half / "docs" / "3.md").exists()
    go.set()
    assert pump(qapp, lambda: "docs/3.md" in came)
    assert {n: (half / n).read_text() for n in NOTES} == NOTES


# --- an end in the middle ------------------------------------------------------------------------

def test_the_window_is_closed_in_the_middle_of_a_merge(qapp, pc, hub, shared, repo, tmp_path,
                                                       monkeypatch):
    """The merge goes on to its end, without the window. If it does not get that far, the next
    start does the rest."""
    a = pc("a").open()
    a.synced()
    colleague(repo, tmp_path, writes(NOTES))
    there, go = threading.Event(), threading.Event()

    def probe(now):
        if now == "file docs/2.md":
            there.set()
            assert go.wait(20.0)
    monkeypatch.setattr(GitPut, "probe", staticmethod(probe))
    assert a.s.sync(PID, "test") and pump(qapp, there.is_set)
    threading.Timer(0.3, go.set).start()
    t0 = time.monotonic()
    a.w.close()
    assert time.monotonic() - t0 < 15
    journal = gitnotes.path(str(a.folder), "merge.json")
    assert pump(qapp, lambda: not os.path.exists(journal))
    assert {n: (a.folder / n).read_text() for n in NOTES} == NOTES
    assert ProjectRepo.records is None and not hasattr(ProjectRepo.switches, "__self__")
    again = pc("a").open()
    again.synced()
    assert not lines(again.said, *FRIGHT), again.said
    assert again.folder == a.folder and {n: (a.folder / n).read_text() for n in NOTES} == NOTES


# --- the record goes first ------------------------------------------------------------------------

def test_an_edit_reaches_the_hub_before_git_stores_it(qapp, pc, hub, shared, repo, monkeypatch):
    """And the commit says which record it goes with. A colleague who has the record already
    finds nothing new in git."""
    monkeypatch.setattr(ProjectSyncService, "RECORD_TRIES", 1000)
    a = pc("a").open()
    a.synced()
    head = repo.git("rev-parse", "main")
    hub.open.clear()                                    # the hub takes its time
    a.project().add_window("mine", 1.0, 2.0)
    a.w._republish_if_hub(a.project())
    assert a.s.sync(PID, "test")
    assert not pump(qapp, lambda: repo.git("rev-parse", "main") != head, timeout=0.7)
    hub.open.set()
    assert pump(qapp, lambda: repo.git("rev-parse", "main") != head)
    n = hub.record(PID)["version"]
    assert "mine" in [w["name"] for w in hub.record(PID)["windows"]]
    assert f"ferroDAC-Record: {n}" in repo.git("log", "-1", "--format=%B", "main")


@pytest.mark.parametrize("step", ["ready", "journal written", "file layouts/Main.json", "index",
                                  "done", "a record"])
def test_a_save_in_the_middle(qapp, pc, hub, shared, repo, tmp_path, monkeypatch, step):
    """The autosave waits neither for a git merge nor for a hub record, and both have the folder
    for themselves at that moment. What was typed here and what comes in are both there, in the
    folder, at the hub and in git, and the screen stays as it is."""
    a = pc("a").open()
    a.synced()
    d, want, done = a.w.dashboard, threading.Event(), threading.Event()
    assert os.path.basename(a.w._active_layout_path) == "Main.json"
    a.w._autosave_timer.setInterval(10 ** 8)

    def stop_here():                                    # (the worker, once)
        if not want.is_set():
            want.set()
            assert done.wait(10)

    def save() -> bool:                                 # (the window, meanwhile)
        if want.is_set() and not done.is_set():
            d.retitle_panel(d.panel("chart-2"), "mine")
            d._emit_ports()
            began = time.perf_counter()
            a.w._do_autosave()
            took.append(time.perf_counter() - began)
            done.set()
        return done.is_set()
    took: list = []
    if step == "a record":
        real = recordstate.RecordStore._replace
        monkeypatch.setattr(recordstate.RecordStore, "_replace", lambda *args: (
            stop_here(), real(*args))[1])
        a.project().add_window("so that there is a merge", 1.0, 2.0)
        hub.colleague(PID, lambda rec: rec["layouts"].update(Main=json.dumps(
            _with_title(json.loads(rec["layouts"]["Main"]), 0, "theirs"))))
    else:
        monkeypatch.setattr(GitPut, "probe", staticmethod(
            lambda now: stop_here() if now == step else None))
        colleague(repo, tmp_path, lambda folder: _retitle(folder, "Main", 0, "theirs"))
        assert a.s.sync(PID, "test")
    assert pump(qapp, save, 20.0)
    assert pump(qapp, a.idle, 20.0)
    a.synced()
    a.synced()
    record = json.loads(hub.record(PID)["layouts"]["Main"])
    stored = json.loads(repo.git("show", "main:layouts/Main.json"))
    here = json.loads((a.folder / "layouts" / "Main.json").read_text(encoding="utf-8"))
    for doc in (here, record, stored):
        assert [p["title"] for p in doc["layout"]["panels"]][:2] == ["theirs", "mine"]
        assert "_conflicts" not in doc
    assert d.panel("chart-1").title != "theirs" and not lines(a.said, *FRIGHT), a.said
    assert took[0] < 2 and not lines(a.said, "NOT autosaved")
    a.w._switch_project(next(q.id for q in a.w._project_mgr.projects() if q.id != PID))
    a.w._switch_project(PID)
    assert d.panel("chart-1").title == "theirs" and d.panel("chart-2").title == "mine"


# --- a file that is open elsewhere, and one that is missing ------------------------------------------

def test_a_file_that_is_open_elsewhere_follows(qapp, pc, hub, shared, repo, tmp_path, monkeypatch):
    a = pc("a").open()
    writes({"docs/table.csv": "old\n", "docs/plan.md": "old\n"})(a.folder)
    a.synced()
    colleague(repo, tmp_path, writes({"docs/table.csv": "new\n", "docs/plan.md": "new\n"}))
    table, real, held = a.folder / "docs" / "table.csv", os.replace, [True]

    def replace(src, dst, **kw):
        if held and str(table) in (str(src), str(dst)):
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real(src, dst, **kw)
    monkeypatch.setattr(os, "replace", replace)
    a.synced()
    assert table.read_text() == "old\n" and (a.folder / "docs/plan.md").read_text() == "new\n"
    told = [m for m in a.said if "is open in another program" in m]
    assert len(told) == 1 and "docs/table.csv" in told[0]
    a.w._commit_project("Checkpoint")                   # the old one is not published as an edit
    a.synced()
    assert repo.git("show", "main:docs/table.csv") == "new\n"
    shown = []
    a.s.synced.connect(lambda _pid, files: shown.extend(files))
    held.clear()
    assert pump(qapp, lambda: table.read_text() == "new\n")
    assert pump(qapp, lambda: "docs/table.csv" in shown)
    a.synced()
    assert len([m for m in a.said if "is open in another program" in m]) == 1


def test_a_layout_that_went_missing_and_was_deleted_on_purpose(qapp, pc, hub, shared, repo):
    """With the file manager. It comes back, since a virus scanner does the same; the chip in
    the status bar leads to the window, which deletes it for everybody: in git, on the hub and
    on the other PC."""
    a, b = pc("a").open(), None
    a.synced()
    b = pc("b").open()
    b.synced()
    second = a.folder / "layouts" / "Second.json"
    chip = a.w._deciding.chip
    assert chip.isHidden() and chip.parent() is a.w.statusBar()
    second.unlink()
    a.synced()
    assert second.exists() and pump(qapp, lambda: not chip.isHidden())
    assert chip.text() == "Look at changes" and "missing" in chip.toolTip()
    assert len(lines(a.said, "layouts/Second.json")) == 1
    chip.click()
    (line,) = a.w._deciding.window._lines
    assert line.row.title == "1 file" and "layouts/Second.json" in line.row.sub
    press(qapp, a.w._deciding.window, line, "Delete for everybody…", "Delete")
    assert pump(qapp, lambda: "Second" not in hub.record(PID)["layouts"])
    assert pump(qapp, a.idle, 20.0) and pump(qapp, chip.isHidden) and not second.exists()
    assert "layouts/Second.json" not in repo.git("ls-tree", "-r", "--name-only", "main")
    b.synced()
    a.synced()
    assert not (b.folder / "layouts" / "Second.json").exists() and not second.exists()
    assert "Second" not in hub.record(PID)["layouts"]


def test_the_files_that_are_back_stay_when_somebody_says_so(qapp, pc, hub, shared, repo):
    a = pc("a").open()
    a.synced()
    second, chip = a.folder / "layouts" / "Second.json", a.w._deciding.chip
    second.unlink()
    a.synced()
    assert pump(qapp, lambda: not chip.isHidden())
    chip.click()
    (line,) = a.w._deciding.window._lines
    press(qapp, a.w._deciding.window, line, "Delete for everybody…", "Cancel")
    assert second.exists() and a.s.put_back(PID) and not line.ended
    press(qapp, a.w._deciding.window, line, "Keep them")
    assert pump(qapp, chip.isHidden) and second.exists() and not a.s.put_back(PID)
    a.synced()
    assert second.exists() and "Second" in hub.record(PID)["layouts"]


def press(qapp, window, line, text, answer=None):
    """A button of a row, and what is answered when it asks."""
    from ferrodac.ui.decide import SETTLE_S
    pump(qapp, lambda: False, timeout=SETTLE_S)         # (too soon after it was filled: nothing)
    next(b for b in line.buttons() if b.text() == text).click()
    if answer is not None:
        box = window._box
        next(b for b in box.buttons() if b.text() == answer).click()
        assert pump(qapp, lambda: window._box is None)


def test_the_chip_is_about_the_open_project(qapp, pc, hub, shared, repo):
    a = pc("a").open()
    a.synced()
    (a.folder / "layouts" / "Second.json").unlink()
    a.synced()
    chip = a.w._deciding.chip
    assert pump(qapp, lambda: not chip.isHidden())
    here = next(p.id for p in a.w._project_mgr.projects() if p.id != PID)
    a.w._switch_project(here)
    assert chip.isHidden()
    pump(qapp, lambda: False, timeout=0.6)
    assert chip.isHidden()
    a.w._switch_project(PID)
    assert pump(qapp, lambda: chip.text() == "Look at changes" and not chip.isHidden())


def test_the_next_start_puts_in_what_was_open_elsewhere(qapp, pc, hub, shared, repo, tmp_path,
                                                        monkeypatch):
    """Without the hub: it was fetched before the app was closed."""
    a = pc("a").open()
    writes({"docs/table.csv": "old\n"})(a.folder)
    a.synced()
    a.w.close()
    colleague(repo, tmp_path, writes({"docs/table.csv": "new\n"}))
    table, real = a.folder / "docs" / "table.csv", os.replace

    def replace(src, dst, **kw):
        if str(table) in (str(src), str(dst)):
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real(src, dst, **kw)
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", replace)
        assert ProjectRepo(str(a.folder)).sync(author=("a", "a@example.com")).ok
    assert table.read_text() == "old\n"
    pc("a")
    assert pump(qapp, lambda: table.read_text() == "new\n")


def test_project_json_is_gone(qapp, pc, hub, shared, repo):
    """The chip says what helps, and it is true."""
    a = pc("a").open()
    a.synced()
    (a.folder / "project.json").unlink()
    writes(NOTES)(a.folder)                             # (something that would be committed)
    assert a.s.sync(PID, "test") and pump(qapp, a.idle)
    chip = a.w._sync_chip.text()
    assert "project.json is missing in the folder; restart ferroDAC to get it back" in chip
    a.w.close()
    again = pc("a").open()
    again.synced()
    assert (a.folder / "project.json").exists() and again.w._sync_chip.isHidden()
    assert set(NOTES) <= set(tree(a.folder))


# --- documents --------------------------------------------------------------------------------------

@pytest.mark.parametrize("then", ["the window is closed", "the document is renamed"])
def test_typed_a_moment_ago(qapp, pc, hub, shared, repo, monkeypatch, then):
    """The page has not saved it yet, and only the window knows that it has to."""
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    from qtpy.QtWidgets import QInputDialog

    from tests.test_docs_save import Page
    a = pc("a").open()
    path = a.folder / "docs" / "run.md"
    writes({"docs/run.md": "# Run\n\nleak found\n"})(a.folder)
    a.synced()
    a.w.resize(1200, 800)
    a.w.show()
    a.w._open_docs()
    a.w.docs_dock.show()
    a.w.docs_dock.raise_()
    p = Page.__new__(Page)
    p.qapp, p.path, p.dv = qapp, path, a.w._docs_view
    p.dv.open(str(path))
    assert p.until(lambda: p.dv.js_ready and p.js("!!window.__doc") and p.text == p.disk, 20)
    p.js("document.querySelector('#toolbar [data-mode=split]').click()")
    p.type_at("leak found", " HERE")
    if then == "the window is closed":
        a.w.close()
    else:
        monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *x, **k: ("new.md", True)))
        a.w._navigator_edit("rename_doc", {"path": str(path)})
        old, path = path, path.with_name("new.md")
        p.pump(1.5)                                     # (longer than the page waits to save)
        assert not old.exists() and "new.md" in p.header
    assert path.read_text(encoding="utf-8") == "# Run\n\nleak found HERE\n"


# --- procedures ------------------------------------------------------------------------------------

def test_a_procedure_that_is_another_one_now_does_not_run_here(qapp, pc, hub, shared, repo,
                                                               tmp_path):
    """A colleague has its entry run another script. A new name or setting is no reason; and who
    changed it, or had it off, hears nothing."""
    b, a = pc("b"), pc("a").open()              # (the last window of a process has the switches)
    pid = a.w.procedures.add("pumpdown", trust=True)
    assert a.w.procedures.set_enabled(pid, True, trust=True)
    a.synced()
    b.open().synced()
    assert pump(qapp, lambda: b.w.procedures.state(pid) is not None)
    assert not b.w.procedures.state(pid).enabled        # (it never was, there)
    assert b.w.procedures.set_enabled(pid, True, trust=True)
    b.synced()
    a.synced()
    assert a.w.procedures.state(pid).enabled
    local = a.folder / "procedures" / "local.json"
    assert json.loads(local.read_text())["enabled"][pid] is True
    b.w.procedures.update(pid, name="Another pump-down")
    b.synced()
    a.synced()
    assert a.w.procedures.state(pid).enabled and not lines(a.said, "switched off")

    def other_script(folder):
        path = folder / "procedures" / "instances.json"
        doc = json.loads(path.read_text())
        [entry] = doc["instances"]
        script = folder / entry["file"]
        entry["file"] = "procedures/other.py"
        script.with_name("other.py").write_bytes(script.read_bytes())   # (a trusted one, even)
        path.write_text(json.dumps(doc, indent=2))
    colleague(repo, tmp_path, other_script)
    a.synced()
    assert not json.loads(local.read_text())["enabled"].get(pid)
    assert pump(qapp, lambda: not a.w.procedures.state(pid).enabled)
    assert len(lines(a.said, "Procedure Another pump-down was changed by a sync and is switched "
                             "off here")) == 1


# --- History -------------------------------------------------------------------------------------------

def test_pull_in_the_history_dialog(qapp, pc, hub, shared, repo, tmp_path):
    """It takes in what the others have and publishes nothing; the window follows at once."""
    a = pc("a").open()
    a.synced()
    writes({"docs/mine.md": "mine\n"})(a.folder)
    colleague(repo, tmp_path, writes({
        **NOTES, "source_names.json": json.dumps({"names": {"s0": "Chamber pressure"}})}))
    head = repo.git("rev-parse", "main")
    came: list = []
    a.s.synced.connect(lambda _pid, files: came.extend(files))
    a.w._open_history()
    dialog = a.w._history_dialog
    dialog._pull()
    assert pump(qapp, lambda: (a.folder / "docs/3.md").exists() and dialog._result.text()
                and "Pulling" not in dialog._result.text())
    assert repo.git("rev-parse", "main") == head
    assert sorted(came) == [*NOTES, "source_names.json"]
    log = subprocess.run(["git", "-C", str(a.folder), "log", "--format=%s", "-3"],
                         capture_output=True, text=True, check=True).stdout
    assert "Merge" in log.splitlines()[0], log
    dialog.close()
    a.synced()
    assert "docs/mine.md" in repo.git("ls-tree", "-r", "--name-only", "main")


def test_history_is_closed_before_its_pull_ends(qapp, pc, hub, shared, repo, tmp_path):
    """What the dialog would have said is said in the window. The bar has one line, so all of it
    can be read under the mouse."""
    a = pc("a").open()
    writes({"docs/x.md": "one\ntwo\nthree\n"})(a.folder)
    a.synced()
    colleague(repo, tmp_path, writes({"docs/x.md": "one\nTHEIRS\nthree\n"}))
    writes({"docs/x.md": "one\nmine\nthree\n"})(a.folder)
    a.said.clear()
    a.w._open_history()
    dialog = a.w._history_dialog
    dialog._pull()
    dialog.close()
    assert pump(qapp, lambda: bool(lines(a.said, "Both sides had changed docs/x.md")))
    [copy] = (a.folder / "conflicts" / "docs").iterdir()
    assert copy.read_text() == "one\nTHEIRS\nthree\n" and copy.name in a.w.statusBar().toolTip()
    a.w.statusBar().clearMessage()
    assert not a.w.statusBar().toolTip()


# --- everything at once ----------------------------------------------------------------------------------

def test_everything_at_once(qapp, pc, hub, shared, repo, tmp_path, caplog, monkeypatch):
    """Records, the files of a colleague, checkpoints, syncs, pulls, a backup, and edits here, all
    of the open project, in whatever order they come: nobody's work is lost, nothing is said that
    is no question, and the window neither runs git nor waits for whoever has the folder."""
    a = pc("a").open()
    a.synced()
    errors, by_the_window = [], []

    def noted(real):
        def call(self, *a, **k):
            if threading.current_thread() is threading.main_thread():
                by_the_window.append("".join(traceback.format_stack(limit=8)))
            return real(self, *a, **k)
        return call
    monkeypatch.setattr(subprocess.Popen, "__init__", noted(subprocess.Popen.__init__))
    monkeypatch.setattr(ProjectLock, "hold", noted(ProjectLock.hold))

    def others():
        try:
            for i in range(6):
                colleague(repo, tmp_path, lambda folder, i=i: (
                    writes({f"docs/theirs-{i}.md": f"{i}\n"})(folder),
                    _retitle(folder, "Second", 1, f"theirs {i}")))
                hub.colleague(PID, lambda rec, i=i: rec["windows"].append(
                    {"name": f"theirs {i}", "t0": 1.0, "t1": 2.0}))
        except BaseException as exc:                    # noqa: BLE001 — for the assert below
            errors.append(exc)
    t = threading.Thread(target=others)
    t.start()
    i = 0
    while t.is_alive() or i < 12:
        writes({f"docs/mine-{i}.md": f"{i}\n"})(a.folder)
        a.project().add_window(f"mine {i}", 1.0, 2.0)
        a.w._republish_if_hub(a.project())
        {0: lambda: a.s.sync(PID, "test"),
         1: lambda: a.w._commit_project("Checkpoint"),
         2: lambda: a.w._git_ops.run(str(a.folder), lambda r: r.pull(author=("a", "a@x.org")),
                                     title="Pull", on_done=lambda res: a.s.took(PID, res)),
         3: lambda: a.w._git_ops.run(str(a.folder), lambda r: r.back_up(str(tmp_path / "bk")),
                                     title="Back up")}[i % 4]()
        pump(qapp, lambda: False, timeout=0.1)
        i += 1
    t.join()
    assert not errors, errors
    assert pump(qapp, a.idle, 30.0)
    a.synced()
    a.synced()
    assert not by_the_window, by_the_window[0]
    got = tree(a.folder)
    assert {f"docs/mine-{n}.md" for n in range(i)} | {f"docs/theirs-{n}.md" for n in range(6)
                                                      } <= set(got)
    assert not [n for n in got if "(" in n]
    assert _title(a.folder, "Second", 1) == "theirs 5"
    marks = [w["name"] for w in hub.record(PID)["windows"]]
    assert {f"mine {n}" for n in range(i)} | {f"theirs {n}" for n in range(6)} <= set(marks)
    assert len(marks) == len(set(marks))
    assert not lines(a.said, *FRIGHT), a.said
    bad = [r.getMessage() for r in caplog.records
           if r.levelname in ("ERROR", "CRITICAL") and "hub" not in r.name]
    assert not bad, bad
