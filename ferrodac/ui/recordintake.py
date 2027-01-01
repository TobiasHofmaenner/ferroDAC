"""RecordIntake — the hub's project records, merged beside the user interface (DESIGN §8.2).

Up to 1.4.6 a record was put into the project's folder on the GUI thread, and it replaced
what was there. Now a worker merges it into the files, and publishes what the files say and
the hub does not (``core/recordstate.py`` decides all of that). This is the Qt part around
it: who is next, on which thread, and what the app does with the result.

- Everything that happens to a project is an event in its inbox: a record, an edit made here,
  a git sync that changed files, the link coming and going, a backup. The events are handed
  over in the order they happened.
- One job at a time for all projects (a turn), on the TaskRunner. Only the turn touches the
  project's ``ProjectRecords``, and only the GUI thread touches everything else, so nothing
  is shared and nobody waits for anybody. The open project goes first.
- What a turn brings back is thrown away if the project was removed meanwhile, and nothing
  is sent, nor is the project called listed, if the link it was made for is gone.

Which way a project goes. Merging needs a history to put things back from, so it takes git
on this PC, a clone in the folder, and the note of the last record. Without one of them all
stays as in 1.4.6 (``HubController.take_in_as_before``, ``ProjectManager.bump_hub``), and
that way leaves the note the merge starts from. A project changes over in a turn of its own,
the look: it carries on what a crash has interrupted, and finds out what the way of 1.4.x
has left behind. An edit made before that still goes the old way, and the look finds it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from qtpy.QtCore import QObject, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export

from ..core.errors import report
from ..core.projectlock import LockTimeout
from ..core.projects import is_project
from ..core.recordmerge import FOLLOWERS, PROJECT, SOURCES, is_layout
from ..core.recordstate import Closed, Done, ProjectRecords, RecordStore, reason
from ..core.reserved import is_reserved_project_id
from ..core.sharedstate import Side
from .syncnews import CHOOSE, renumbered

log = logging.getLogger("ferrodac.recordintake")

#: what is said of a project that is held up, in the status bar and the sync chip
WAITING = "changes from the hub are waiting"

_EDITED = ("edited",)
_TYPED = (PROJECT, SOURCES, *FOLLOWERS)     # the files a record carries, with the layouts


class _Project:
    """What the intake knows of one project. Of the GUI thread, but for ``records``: that is
    the running turn's."""

    def __init__(self, pid: str, store: RecordStore, inbox: list):
        self.pid, self.store, self.inbox = pid, store, inbox
        self.records: "ProjectRecords | None" = None    # None: the next turn is a look
        self.looked = False             # the merge has taken over from the way of 1.4.x
        self.edited_before = False      # an edit went that way while a turn was looking
        self.again: "float | None" = None   # when it wants a turn if nothing happens
        self.version = 0                # of the hub's last record that is in the folder
        self.busy = False               # a merge is half in the folder
        self.own = False                # an edit made here that the hub has not got yet
        self.why = ""                   # what holds it up, and since when
        self.since = 0.0
        self.no_backup = ""             # why the backup could not be made
        self.told: tuple = ("", False)  # what ``changed`` was last sent for: why, busy
        self.said: set = set()          # what the user was told already
        self.put_back: set = set()      # changes of ours that a record has undone, to be told


@dataclass
class _Turn:
    """One job of the lane: what it is given, and what it brings back."""
    p: _Project
    me: Side
    link: int                           # the number of the link it was started in
    events: list                        # on the way back: those it did not get to
    look: bool
    done: Done = field(default_factory=Done)
    usable: bool = True                 # False: this project cannot be merged
    broken: bool = False                # a fault of ours: ``records`` is made anew
    heard: bool = False                 # a record of the hub was among the events, or is
    settled: bool = False               # in the folder now; nothing of it is left to do
    listed: bool = False                # the hub has sent the project on this link
    deleted: "dict | None" = None       # the hub has deleted it
    git_remote: str = ""                # the repository's address, as the hub has it
    version: int = 0
    busy: bool = False
    own: bool = False                   # an edit made here is not at the hub yet

    def run(self) -> None:
        """On a worker. Never raises."""
        p = self.p
        try:
            if self.look:
                p.records = None
                self.usable = p.store.usable()
                if not self.usable:
                    return
                p.records = _records(p.store, self.me)
            r: Any = p.records
            r.me = self.me
            while self.events and self.deleted is None:
                self._hand_over(r, *self.events[0])
                del self.events[0]
            self.done = r.work()
            if self.done.why and is_project(p.store.folder):    # is its history still there?
                self.usable = p.store.usable()
            self.heard = self.heard or bool(self.done.version)
            self.settled = r.new is None and not r.busy
            self.listed, self.busy, self.own = r.up and r.listed, r.busy, r.own
            self.version, self.git_remote = r.note["version"], r.note.get("git_remote") or ""
        except Closed:                          # removed; nobody waits for the result
            return
        except LockTimeout as exc:
            log.info("hub record: %s", exc)
            self.done = Done(why=reason(exc), again=time.monotonic() + ProjectRecords.RETRY[0])
        except OSError as exc:
            report(log, "hub record", key=p.store.folder)
            self.done = Done(why=reason(exc), again=time.monotonic() + ProjectRecords.RETRY[1])
        except Exception as exc:                # noqa: BLE001 — the lane must go on
            log.exception("project %s: a hub record could not be handled", p.pid)
            self.broken, p.records = True, None
            self.done = Done(why=f"an error in ferroDAC ({exc.__class__.__name__}: {exc})",
                             again=time.monotonic() + ProjectRecords.LONGEST)

    def _hand_over(self, r: ProjectRecords, what: str, arg: Any = None) -> None:
        if what == "heard":
            r.heard(arg)
            self.heard = True
        elif what == "deleted":
            if r.unsent() and not r.own:        # work that no hub has: noted as such, which
                r.edited()                      # is what keeps the project in the list
            r.link(r.up)                        # not listed any more: nothing goes up
            r.new = None
            self.deleted = arg
        else:
            getattr(r, what)(*(() if arg is None else (arg,)))  # edited, link, synced, …


def _records(store: RecordStore, me: Side) -> ProjectRecords:
    return ProjectRecords(store, me, time.monotonic, random.Random(), time.time)


def finish_open_merges(cache: str, me: Side) -> None:
    """At the start of the app, before anything reads the project folders in ``cache``: what a
    crash or a power cut has left half done there is carried on. Nobody else is at work yet,
    and there is hardly ever anything to do, so it is done here and now. (A merge of git that
    was interrupted, too, is carried on after this, by the first job of the git queue: it
    finds what a record has changed, and merges.) Never raises."""
    try:
        names = [n for n in os.listdir(cache) if n.endswith(".taking")]
    except OSError:                             # no hub project here yet
        return
    for name in sorted(names):
        store = RecordStore(os.path.join(cache, name.removesuffix(".taking")))
        try:
            if store.usable():
                done = _records(store, me).work()
                log.warning("project %s: a merge that was interrupted is %s", store.folder,
                            f"not done yet ({done.why})" if done.why else "finished")
        except Exception:                       # noqa: BLE001 — the app starts regardless
            log.exception("project %s: a merge that was interrupted", store.folder)


class RecordIntake(QObject):
    status = Signal(str)                # one line for the status bar
    notice = Signal(str)                # … that must not be missed
    changed = Signal(str)               # what ``problem`` or ``busy`` say of a project
    files_changed = Signal(str, list)   # (project id, files): what a record has changed
    put_back = Signal(str, str)         # (project id, layout file): a record has put back a
    #                                     change made here in it (Done.undone)

    TOGETHER_MS = 100                   # the lists follow at most this often
    QUIET_S = 5.0                       # what holds a project up is no news before that, and
    #                                     as long the news of many projects are collected

    def __init__(self, tasks, git_ops, manager, hub, *, me: "Callable[[], Side]",
                 on_listed: Callable[..., None], identity: "Callable[[], Any]" = lambda: None,
                 backup_args: "Callable[[str], dict]" = lambda _pid: {},
                 open_layout: "Callable[[str], str]" = lambda _pid: "", parent=None):
        """``me``: who works here, on which bench. ``on_listed(*pids)``: records of these
        projects are in (none: something else about the list). ``identity``: the author of
        commits. ``backup_args(pid)``: where a backup goes (ProjectSyncService).
        ``open_layout(pid)``: the project's layout file on screen, "layouts/Main.json"."""
        super().__init__(parent)
        self._tasks, self._git, self._mgr, self._hub = tasks, git_ops, manager, hub
        self._me, self._on_listed = me, on_listed
        self._identity, self._backup_args = identity, backup_args
        self._open_layout = open_layout
        self._projects: dict = {}               # id -> _Project
        self._line: list = []                   # those that want a turn, in order
        self._running: "_Turn | None" = None
        self._results: queue.SimpleQueue = queue.SimpleQueue()      # from the worker
        self._git_runs: "bool | None" = None    # None: not known yet
        self._up, self._link = False, 0         # the link, and which one it is
        self._last: dict = {}                   # id -> its newest record on this link
        self._backups: list = []                # projects waiting for a backup
        self._backing_up: "_Project | None" = None
        self._backups_since: "float | None" = None      # None: the user knows of them
        self._tell: dict = {}                   # ids ``on_listed`` is still to hear of
        self._news: dict = {}                   # for the user: {what: {project: its lines}}
        self._news_since = 0.0
        self._closing = self._closed = False
        self._timer = self._one_shot(self._due)
        self._tell_timer = self._one_shot(self._tell_now)
        self._why_timer = self._one_shot(self._say_problems)
        self._news_timer = self._one_shot(self._say_news)

    def _one_shot(self, fn: Callable) -> QTimer:
        t = QTimer(self)
        t.setSingleShot(True)
        t.timeout.connect(fn)
        return t

    # -- what happens -------------------------------------------------------------------
    def start(self) -> None:
        """The projects in the list are looked at, the open one first."""
        for copy in self._mgr.projects():
            p = self._of(copy.id) if getattr(copy, "is_hub", False) else None
            if p is not None:
                self._line.append(p)
        self._go_on()

    def set_git(self, runs: bool) -> None:
        """Whether git runs on this PC. Until that is known records and edits wait."""
        self._git_runs = runs
        if not runs:
            for p in list(self._projects.values()):
                self._as_before(p)
        self._go_on()

    def linked(self, up: bool) -> None:
        """The connection to the hub is there (every new one), or gone."""
        if not (up or self._up):
            return
        self._up, self._link = up, self._link + 1
        self._last.clear()
        for p in self._projects.values():       # (told with its next turn)
            if p.inbox and p.inbox[-1][0] == "link":
                p.inbox.pop()
            p.inbox.append(("link", up))

    def arrived(self, rec: dict) -> bool:
        """A record from the hub, a tombstone too. False: this project's are not merged, and
        the caller takes it in as before."""
        pid, deleted = str(rec.get("id") or ""), bool(rec.get("deleted"))
        if self._closed:
            return True                         # the hub sends it again at the next start
        if not self._up:                        # (a record is as good as "connected")
            self.linked(True)
        self._last.pop(pid, None)
        if not deleted:
            self._last[pid] = rec
        if deleted and pid not in self._projects and self._mgr.hub_copy(pid) is None:
            return False                        # it is not here
        p = self._of(pid)
        if p is None:
            return False
        if not (p.inbox and p.inbox[-1] == ("heard", rec)):     # (a new one starts with it)
            p.inbox.append(("deleted" if deleted else "heard", rec))
        self._queue(p)
        return True

    def edited(self, project) -> None:
        """The user changed something of hub project ``project`` that a record carries. (On
        the way of 1.4.x this raises what ``bump_hub`` raises.)"""
        p = self._projects.get(project.id)
        if p is not None and p.looked and self._of(project.id) is p:
            if self._closed:
                self._note_unsent(p)
            elif p.inbox[-1:] != [_EDITED]:
                p.own = True
                p.inbox.append(_EDITED)
                self._queue(p)
            return
        if p is not None and self._running is not None and self._running.p is p:
            p.edited_before = True
        rec = self._mgr.bump_hub(project)
        if rec:
            self._hub.publish_project(rec)

    def synced(self, pid: str, files: list) -> None:
        """A git sync or pull changed ``files`` of a project."""
        p = self._projects.get(pid)
        if p is None or not p.looked:
            copy = self._mgr.hub_copy(pid)      # its first sync has made it a clone
            p = self._of(pid) if copy is not None and self._mgr.get(pid) is copy else None
            if p is not None:
                self._queue(p)
        elif any(f in _TYPED or is_layout(f) for f in files):
            p.inbox.append(("synced",))
            self._queue(p)

    def closed(self, pid: str, questions: list) -> None:
        """A git sync brought files of a project in which these questions are not open any
        more, and nobody has answered them here: ``[(file, entry)]``."""
        p = self._projects.get(pid)
        if p is not None and p.looked and questions:
            p.inbox.append(("closed", questions))
            self._queue(p)
            self._say(p, Done(gone=questions))

    def told(self, pid: str, rel: str, questions: list) -> None:
        """The user knows of these questions in a file: a save of his has raised them."""
        p = self._projects.get(pid)
        if p is not None:
            p.said.update(_key((rel, entry)) for entry in questions)

    def removed(self, pid: str) -> None:
        """The project left the list here, or is made anew: a turn that runs changes nothing
        in its folder any more."""
        p = self._projects.pop(pid, None)
        if p is None:
            return
        p.store.closed = True
        if p in self._line:
            self._line.remove(p)
        if p in self._backups:
            self._backups.remove(p)
        self.changed.emit(pid)

    # -- what others ask ------------------------------------------------------------------
    def merges(self, pid: str) -> bool:
        """Whether the records of ``pid`` are merged. (Any thread: it only looks it up.)"""
        p = self._projects.get(pid)
        return p is not None and p.looked

    @property
    def up(self) -> bool:
        """The connection to the hub is there."""
        return self._up

    def sending(self, pid: str) -> bool:
        """An edit made here is on its way to the hub, or waits for its turn. A git sync that
        comes first would bring colleagues a state that they then hear of again as a record."""
        p = self._projects.get(pid)
        return p is not None and p.looked and self._up and p.own

    def busy(self, pid: str) -> bool:
        """A merge is half in the folder (another program holds one of the files open): no
        git sync now."""
        p = self._projects.get(pid)
        return p is not None and p.busy

    def known(self, folder: str) -> list:
        """The last hub records of the project in ``folder`` that this PC has heard of, for
        git's merge (``ProjectRecords.known``). Empty for one that is not merged, or not
        looked at yet: then the note of the last record is all there is. (Any thread: a list
        that was handed out never changes.)"""
        folder = os.path.abspath(folder)
        for p in list(self._projects.values()):
            if p.store.folder == folder:
                r = p.records
                return r.known if r is not None else []
        return []

    def problem(self, pid: str = "") -> "tuple[str, str]":
        """What keeps the records of ``pid`` from being taken in, for longer than a moment:
        ``(name of the project, reason)``. ("", "") when nothing does. Without ``pid``: of
        any project."""
        for p in ([self._projects.get(pid)] if pid else self._projects.values()):
            if p is not None and p.why and (
                    p.no_backup or time.monotonic() - p.since >= self.QUIET_S):
                return self._name(p), p.why
        return "", ""

    def close(self, timeout: float = 1.0) -> None:
        """The app is closing. What was edited in the last moment still goes up if that takes
        no more than ``timeout`` seconds; else it is noted as unsent, and goes up after the
        next start. A turn that is still at work then ends by itself, or is carried on from
        its journal."""
        if self._closed:
            return
        end, self._closing = time.monotonic() + timeout, True
        while self._running is not None or self._start(edits=True):
            try:
                turn = self._results.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                break
            self._settle(turn)
        self._closed = True
        for t in (self._timer, self._tell_timer, self._why_timer, self._news_timer):
            t.stop()
        cut_off = self._running
        late = [p for p in self._projects.values() if _EDITED in p.inbox
                or cut_off and cut_off.p is p and _EDITED in cut_off.events]
        for p in late:
            self._note_unsent(p)
        if not self._up:
            return
        self._hub.await_projects_sent(end - time.monotonic())
        for p in self._projects.values():
            # (a turn that was cut off may still be at work in its project)
            if p.records is not None and not (cut_off and cut_off.p is p):
                p.records.closing(self._hub.project_taken(p.pid))
                if p in late:               # (that was about the edit before this one)
                    self._note_unsent(p)

    def _note_unsent(self, p: _Project) -> None:
        """An edit no turn gets to any more: the next start goes by this note."""
        try:
            p.store.write("offline", {"base": p.version, "at": time.time()})
        except OSError:
            report(log, "hub project note save", key=p.store.folder)

    # -- which way ------------------------------------------------------------------------
    def _of(self, pid: str) -> "_Project | None":
        """The project ``pid`` if its records are merged, else None: then it is as if this had
        never known it. (Hundreds of records come at once: the disk is asked for little
        here, and the turn finds out the rest.)"""
        p = self._projects.get(pid)
        if self._git_runs is False or is_reserved_project_id(pid) or self._hub.holds(pid):
            merges = False
        elif p is not None:
            merges = is_project(p.store.folder)
        else:
            folder = self._mgr.hub_folder(pid) or ""
            merges = bool(folder) and is_project(folder) and \
                os.path.exists(f"{folder}.applied") and \
                os.path.isdir(os.path.join(folder, ".git"))
            if merges:
                p = self._projects[pid] = _Project(pid, RecordStore(folder),
                                                   self._so_far(pid))
        if p is not None and not merges:
            self._as_before(p)
        return p if merges else None

    def _so_far(self, pid: str) -> list:
        """What a new ``ProjectRecords`` is told first: the link, and what came over it."""
        last = self._last.get(pid)
        return [("link", self._up)] + ([("heard", last)] if last is not None else [])

    def _as_before(self, p: _Project) -> None:
        """``p`` cannot be merged (any more): what waits for its turn goes the way of 1.4.x."""
        self.removed(p.pid)
        copy = self._mgr.hub_copy(p.pid)
        if copy is not None:
            copy.merged = False
        if self._last.get(p.pid) is not None and not any(e[0] == "heard" for e in p.inbox):
            p.inbox.insert(0, ("heard", self._last[p.pid]))     # a turn had it already
        for what, *arg in p.inbox:
            if what in ("heard", "deleted"):
                self._hub.take_in_as_before(arg[0])
            elif what == "edited" and self._mgr.hub_copy(p.pid) is not None:
                try:
                    self.edited(self._mgr.hub_copy(p.pid))
                except Exception:               # noqa: BLE001 — it is in the folder
                    report(log, "hub project publish", key=p.pid)

    # -- the lane ---------------------------------------------------------------------------
    def _queue(self, p: _Project) -> None:
        p.again = None
        if p not in self._line:
            self._line.append(p)
        self._go_on()

    def _may_run(self, p: _Project) -> bool:
        """Before git is known to run it is only looked at: nothing is merged that could not
        be backed up."""
        return bool(self._git_runs) or not p.looked

    def _go_on(self) -> None:
        if self._closed:
            return
        if self._running is None:
            self._start()
        whens = [p.again for p in self._projects.values() if p.again is not None]
        if whens:
            wait = min(whens) - time.monotonic()
            self._timer.start(max(0, min(math.ceil(wait * 1000), 3_600_000)))
        else:
            self._timer.stop()

    def _due(self) -> None:
        now = time.monotonic()
        for p in list(self._projects.values()):
            if p.again is not None and p.again <= now and self._of(p.pid) is p:
                self._queue(p)
        self._go_on()

    def _start(self, edits: bool = False) -> bool:
        """The next turn, the open project's first. ``edits``: only for what the user
        edited."""
        active = self._active()
        ready = [p for p in self._line if self._may_run(p)
                 and (not edits or p.looked and _EDITED in p.inbox)]
        if not ready:
            return False
        p = next((p for p in ready if p.pid == active), ready[0])
        self._line.remove(p)
        look, p.edited_before = p.records is None, False
        turn = _Turn(p, self._me(), self._link, [] if look else p.inbox, look)
        if not look:
            p.inbox = []

        def work(_ctx) -> None:
            turn.run()
            self._results.put(turn)
        self._running = turn
        try:
            self._tasks.run(work, title="Merging changes with the hub",
                            why="A hub project was changed here or by a colleague",
                            on_done=self._came_back)
        except RuntimeError:                    # the window is closing: no worker any more
            self._running = None
            p.inbox[:0] = turn.events
            return False
        return True

    def _came_back(self, _result=None) -> None:
        while not self._closed:
            try:
                turn = self._results.get_nowait()
            except queue.Empty:                 # ``close`` has taken it
                return
            self._settle(turn)
            self._go_on()

    def _settle(self, t: _Turn) -> None:
        """What a turn has brought back."""
        self._running = None
        p, done = t.p, t.done
        if self._projects.get(p.pid) is not p:  # removed while it ran
            return
        if not t.usable:
            self._as_before(p)
            return
        p.inbox[:0] = t.events
        p.again, p.busy, p.version = done.again, t.busy, t.version or p.version
        p.own = t.own or _EDITED in p.inbox     # (one that was made while it ran)
        if t.broken:                            # made anew, from what is on the disk
            p.inbox[:0] = self._so_far(p.pid)
        elif t.look and p.records is not None:
            p.looked = not p.edited_before
            if p.edited_before:
                p.records = None
            self._more(p)
        here = self._up and t.link == self._link
        if done.send is not None and here:
            self._hub.publish_project(done.send)
        if t.deleted is not None and not self._stays(p, t.deleted):
            return
        if p.looked:
            self._mgr.took_in(p.pid, t.git_remote, listed=here and t.listed)
        if done.changed:
            self._git.commit(p.store.folder, f"Taken in from the hub (v{done.version})",
                             author=self._identity())
            self.files_changed.emit(p.pid, done.changed)
        if t.heard:
            # (one that waits does not count as in: an open that waits for it goes on waiting)
            self._tell[p.pid if t.settled else ""] = None
            if not self._tell_timer.isActive():
                self._tell_timer.start(self.TOGETHER_MS)
        if done.backup:
            self._want_backup(p)
        self._say(p, done)
        # (one that only waits for its turn at the backup is not held up)
        self._hold_up(p, "" if done.backup and not p.no_backup else done.why)

    def _more(self, p: _Project) -> None:
        """Back into the line, when there is something left for ``p``."""
        if p not in self._line and (
                p.records is None or any(e[0] != "link" for e in p.inbox)):
            self._line.append(p)

    def _stays(self, p: _Project, rec: dict) -> bool:
        """The hub has deleted the project (``rec``), and all that came before that is in.
        As in 1.4.x it stays in the list when it is noted that work here is unsent."""
        self._hub.take_in_as_before(rec)
        if self._mgr.hub_copy(p.pid) is not None:
            self._more(p)
            return True
        self.removed(p.pid)
        for what, *arg in p.inbox:              # sent again after that: as one never seen
            if what in ("heard", "deleted") and not self.arrived(arg[0]):
                self._hub.take_in_as_before(arg[0])
        return False

    def _tell_now(self) -> None:
        pids, self._tell = [pid for pid in self._tell if pid], {}
        self._on_listed(*pids)

    # -- the backup before the first merge ---------------------------------------------------
    def _want_backup(self, p: _Project) -> None:
        """Runs in the git queue like all git work, one at a time: all projects at once would
        keep every worker busy, and an export waiting."""
        if self._backing_up is None and not self._backups:
            self._backups_since = time.monotonic()
        if p is not self._backing_up and p not in self._backups:
            self._backups.append(p)
        self._next_backup()

    def _next_backup(self) -> None:
        if self._backing_up is not None or not self._backups or self._closing:
            return
        active = self._active()
        p = next((p for p in self._backups if p.pid == active), self._backups[0])
        self._backups.remove(p)
        self._backing_up = p
        author, args = self._identity(), self._backup_args(p.pid)

        def finished(ok: bool, line: str) -> None:
            self._backing_up = None
            if self._projects.get(p.pid) is p:
                p.no_backup = "" if ok else line or "the backup failed"
                if ok and line:
                    self.status.emit(f"{self._name(p)}: {line}")
                p.inbox.append(("backed_up", ok))
                self._queue(p)
            self._next_backup()
        self._git.run(p.store.folder, lambda repo: repo.back_up(**args, author=author),
                      title="Backing up project",
                      why="Before changes from the hub are merged into it (DESIGN §8.2)",
                      on_done=lambda got: finished(*got),
                      on_error=lambda msg: finished(False, str(msg)))

    # -- what the user is told -----------------------------------------------------------------
    def _active(self) -> str:
        a = self._mgr.active
        return a.id if a is not None else ""

    def _name(self, p: _Project) -> str:
        copy = self._mgr.hub_copy(p.pid)
        return copy.name if copy is not None else p.pid[:8]

    def _say(self, p: _Project, done: Done) -> None:
        head = f"Project “{self._name(p)}”"

        def new(rows) -> list:
            """Of ``rows``, those the user has not been told of yet."""
            keys = {_key(row): row for row in rows}
            out = [row for key, row in keys.items() if key not in p.said]
            p.said.update(keys)
            return out
        asked = new(done.asked)
        if asked:
            for rel, entry in asked:
                log.info("%s: open question in %s: %s: %s", head, rel, entry.get("label")
                         or entry.get("field"), entry.get("values"))
            self._tell_user(p, _ASKED, f"{_n(len(asked), 'change meets', 'changes meet')} a "
                            f"colleague's. {_KEPT}")
        for line in renumbered(done.renamed, self._open_layout(p.pid)):
            self._tell_user(p, _RENAMED, line)
        for rel, path, ours, now in done.undone:
            log.info("%s: a record has put back %s in %s: %s, was %s here", head,
                     "/".join(map(str, path)), rel, now, ours)
        for rel, entry in done.gone:
            log.info("%s: the question about %s in %s is closed: %s", head,
                     entry.get("field"), rel, entry)
        for rel in {rel for rel, path, *_ in done.undone if path and path[0] == "layout"}:
            self.put_back.emit(p.pid, rel)
        if done.undone or done.in_question:
            # (what a later record turned into a question is told as that, and not twice)
            p.put_back.update((rel, tuple(path)) for rel, path, *_ in done.undone)
            p.put_back.difference_update(done.in_question)
            self._news.get(_UNDONE, {}).pop(p, None)
        if p.put_back and p not in self._news.get(_UNDONE, {}):
            n = len(p.put_back)     # (by an older version, or by somebody who meant it)
            self._tell_user(p, _UNDONE, f"{_n(n, 'change', 'changes')} made here "
                            f"{'is' if n == 1 else 'are'} gone again ({_LISTED})")
        elif done.gone:
            self._tell_user(p, _GONE, "a colleague's version has closed "
                            f"{_n(len(done.gone), 'open question', 'open questions')} "
                            f"({_LISTED})")
        if done.went_back and new([["the hub went back", self._link]]):
            self._tell_user(p, _BACK, "the hub is back at an older state. What it lacks goes "
                            "up again from here")
        absent = new(done.absent)
        if absent:
            log.warning("%s: this PC cannot store %s", head, ", ".join(absent))
            self._tell_user(p, _ABSENT, f"this PC cannot store {', '.join(absent)} (the name "
                            "is too long, or differs from another only in upper and lower "
                            "case). Colleagues keep it")
        for rel, path, why in done.aside:
            log.warning("%s: %s: %s; kept at %s", head, rel, why, path)
            self._tell_user(p, _ASIDE, f"a damaged version of {rel} was set aside: {path}")

    def _tell_user(self, p: _Project, what: str, line: str) -> None:
        """``line`` for the status bar, which has room for one: what comes within a moment is
        said together, and of several projects ``what``, with their names."""
        if not self._news:
            self._news_since = time.monotonic()
        self._news.setdefault(what, {}).setdefault(p, []).append(line)
        if not self._news_timer.isActive():
            self._news_timer.start(self.TOGETHER_MS)

    def _say_news(self) -> None:
        more = self._running is not None or self._backups or self._backing_up is not None \
            or any(map(self._may_run, self._line))
        if more and time.monotonic() - self._news_since < self.QUIET_S:
            self._news_timer.start(self.TOGETHER_MS)
            return
        news, self._news = self._news, {}
        for p in news.get(_UNDONE, ()):
            p.put_back.clear()
        if not any(news.values()):
            return                          # (it was no news in the end)
        lines = []
        for what in filter(news.get, _KINDS):
            names = [self._name(p) for p in news[what]]
            lines.append(f"{len(names)} projects: {what}: {_some(names)}" if len(names) > 1 else
                         f"Project “{names[0]}”: {'; '.join(*news[what].values())}")
        (self.notice if news.keys() & {_BACK, _ABSENT, _ASIDE} else self.status).emit(
            ". ".join(lines).replace("…. ", "… "))

    def _hold_up(self, p: _Project, why: str) -> None:
        if not why:
            p.why, p.no_backup = "", ""
            p.said = {s for s in p.said if not isinstance(s, tuple)}
        else:
            p.since = p.since if p.why else time.monotonic()
            p.why = p.no_backup or why
        if (p.why, p.busy) != p.told:
            p.told = p.why, p.busy
            self.changed.emit(p.pid)
        self._say_problems()

    def _say_problems(self) -> None:
        """What holds projects up, once per reason, when it has lasted for more than a moment.
        And that backups are made, when that takes longer."""
        new: dict = {}
        for p in list(self._projects.values()):
            if not p.why:
                continue
            name, why = self.problem(p.pid)
            if why and ("why", why) not in p.said:
                p.said.add(("why", why))
                new.setdefault(why, []).append(name)
                self.changed.emit(p.pid)
            elif not why and not self._why_timer.isActive():
                self._why_timer.start(int(self.QUIET_S * 1000))
        n = len(self._backups) + (self._backing_up is not None)
        if n and self._backups_since is not None:
            if time.monotonic() - self._backups_since >= self.QUIET_S:
                self._backups_since = None
                self.status.emit(f"Backing up {_n(n, 'project', 'projects')} before changes "
                                 "from the hub are merged")
            elif not self._why_timer.isActive():
                self._why_timer.start(int(self.QUIET_S * 1000))
        for why, names in new.items():
            self.status.emit(f"Project “{names[0]}”: {WAITING}: {why}" if len(names) == 1 else
                             f"{len(names)} projects: {WAITING}: {why}: {_some(names)}")


_LISTED = "listed in Project ▸ Changes to decide…"
#: what is said of several projects at once; the last three must not be missed
_KEPT = f"One of the two counts now, the other one is kept. {CHOOSE}"
_ASKED = ("changes meet a colleague's, and both versions are kept. To choose, open each project: "
          "Project ▸ Changes to decide…")
_RENAMED = "channels have new names (see the Log)"
_UNDONE = f"changes made here are gone again ({_LISTED})"
_GONE = f"a colleague's version has closed open questions ({_LISTED})"
_BACK = "the hub is back at an older state. What it lacks goes up again from here"
_ABSENT = "this PC cannot store some layouts, colleagues keep them (see the Log)"
_ASIDE = "damaged files were set aside (see the Log)"
_KINDS = (_ASKED, _RENAMED, _UNDONE, _GONE, _BACK, _ABSENT, _ASIDE)


def _key(row: Any) -> str:
    """What was said, for ``_Project.said``."""
    return json.dumps(row, sort_keys=True, default=str)


def _some(names: list, most: int = 5) -> str:
    more = len(names) - most
    return ", ".join(names[:most]) + (f" and {more} more" if more > 0 else "")


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"
