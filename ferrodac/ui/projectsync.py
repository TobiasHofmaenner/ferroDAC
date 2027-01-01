"""ProjectSyncService — keeps a hub project's folder in step with its shared repo
without anyone pressing Push or Pull (DESIGN §8.2, made automatic 2026-12-07).

Why: the files a document embeds — a procedure's plot, a photo, an exported CSV —
live in the project folder, and the folder travels by git. Boundary commits were
automatic; publishing them and fetching the others' were not. So a plot only the
author's machine held stayed a broken image everywhere else, while the text around
it arrived live through the collaboration room.

What it does, per hub project (shared on the hub, with a provisioned git remote):

- points the folder's ``origin`` at the hub's repo — the cache folder of a hub
  project had local history but no remote; now it is the clone §8.2 meant it to be;
- after every boundary commit (debounced): ``ProjectRepo.sync`` — commit pending,
  fetch, merge, push;
- when a document reports an image it cannot load: a sync, so the asset arrives
  (a cooldown keeps a genuinely missing file from hammering the remote);
- on activation of a hub project, when the hub link comes up, when the hub sends
  the active project's record (an edit on another machine, the repo URL
  arriving), and every ``PERIOD_MS`` while the link is up: a sync of the ACTIVE
  project. The others catch up when activated: the hub re-sends every record at
  each (re)connect, and what a newer one changes here every other bench has too.
  A nudge inside the ``TOUCH_COOLDOWN_S`` cooldown is not dropped: it re-arms ONE
  deferred sync for when the cooldown ends. At most ``MAX_PARALLEL`` syncs run at
  once (the rest wait their turn, the active project first).

What becomes of a file that both sides have changed is decided in ``core/gitmerge``, by its
kind; nothing blocks a sync, and nothing is lost. ``took`` handles what came of it, whoever
merged (a sync, the History dialog's Pull, a commit that finished an interrupted merge): it
emits ``synced`` so the app and the hub's record follow, says what the user has to know
(``syncnews``), and comes back for files that could not go into the folder yet, because
another program has them open (``LATE_S``). A failed sync backs off for ``FAIL_BACKOFF_S``
and is reported once per distinct reason.

When somebody else is at work in the folder or at origin (``SyncResult.raced``), nothing is
wrong, so there is no back-off and no message; the sync runs again after ``RACE_RETRY_S``.
Only when ``RACE_QUIET`` syncs in a row end that way is it reported like a failure, still
tried again every ``RACE_RETRY_SLOW_S``.

The record goes first: an edit of what the hub's record carries (a layout, a name) reaches
colleagues within a second as a record, and git only stores it. So a sync waits a moment for an
edit that is still on its way (``RECORD_WAIT_S``). And all benches hear of a record, or of a
hub that is back, in the same moment: each waits for a random part of ``SPREAD_S``, or they
would all commit and push at once.

Never silent: ``eligible(pid)`` says WHY a project does not sync (git missing —
probed once at startup, see ``set_git`` —, not a hub project, no repo yet, no hub
link, the Lab — a newer ferroDAC's repo, never synced by this version); a project's last failure stays on record until a sync succeeds; and
``describe`` / ``attention`` turn both into the History dialog's line and the
status-bar chip (``ProjectSyncChip``), which stays up while git is missing, the
active project's sync is failing, or the hub's records of a project cannot be merged
(``records``: ui/recordintake.py). A repo the hub provisioned is private, so it is
never synced without the credential the hub hands out: when the hub does not hand
it out, the sync is skipped and says so (git without it only failed with a
misleading "could not read Username").

The backup floor (DESIGN §8.2): with ``backup_dir`` (the app passes
``<data root>/pre-1.5.0``) the first sync of each clone by this version backs it
up before it merges anything (``ProjectRepo.back_up``: a local tag plus a
verified bundle there, copies of the two files git does not hold, a watermark in
the clone's ``.git/ferrodac/``), never
leaving less free on that disk than the data store's free-space floor
(``store.retention.FLOOR_BYTES``: the bundles share store.zarr's disk). The status
bar says so once, with the sync's own line (a sync that failed after the backup
says both in that one line, the failure last); a backup that fails stops that sync
and is reported like any failing sync (the chip, ``describe``), and the next sync
tries again. ``backup_args`` says where it goes, also for others who merge into a
project (the History dialog's Pull).

GUI thread only; the git work runs on the app's per-repo GitOpQueue (a worker
thread, serialised with the boundary commits and the History dialog's own ops).
The hub credential is fetched on that worker and never stored.
"""

from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from qtpy.QtCore import QObject, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtWidgets import QLabel, QMessageBox, QPushButton

from ..core import gitnotes
from ..core.channelcolors import FILE_NAME as COLOURS_FILE
from ..core.gitbin import GIT_MISSING
from ..core.projectgit import SyncResult
from ..core.reserved import is_reserved_project_id, lab_refusal
from .recordintake import WAITING
from .syncnews import news, some

log = logging.getLogger("ferrodac.projectsync")


NO_CREDENTIAL = ("Not synced: the hub did not hand out the git credential for this "
                 "project's repo, so nothing was sent without it")

_GIT_HELP = ("Project history (the commits at recordings, layouts and checkpoints) "
             "and the automatic file sync with the hub need git, and ferroDAC "
             "cannot run it on this PC.\nInstall git (the Windows release bundles "
             "it) and restart ferroDAC.")


def needs_hub_credential(url: str, pid: str) -> bool:
    """True for a repo the hub provisioned for project ``pid``: an http(s) URL
    ending in ``/<pid>.git`` (the hub's Gitea names each repo after its project).
    Such a repo is private, so git without the hub's credential can only fail. A
    remote set by hand (another host, ssh, a local path) authenticates with this
    machine's own git setup instead."""
    u = (url or "").strip().lower()
    if not pid or not u.startswith(("http://", "https://")):
        return False
    path = u.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1] == f"{pid.lower()}.git"


def _same_remote(a: str, b: str) -> bool:
    def norm(u: str) -> str:
        return (u or "").strip().rstrip("/").lower()
    return bool(norm(a)) and norm(a) == norm(b)


def hub_credential_for(url: str, pid: str, cred):
    """The ``(username, password)`` of the hub's git credential ``cred`` (``(url,
    username, password)`` from ``GetGitCredential``, or None) to use for remote
    ``url`` of project ``pid`` — only when ``url`` is the hub's own repo (the URL
    the credential is for, or a provisioned repo: ``needs_hub_credential``). A
    remote set by hand gets None: the hub's token is never sent to another host;
    git uses this machine's own credentials there."""
    if not cred:
        return None
    if needs_hub_credential(url, pid) or _same_remote(cred[0], url):
        return (cred[1], cred[2])
    return None


@dataclass(frozen=True)
class Eligibility:
    """``ProjectSyncService.eligible``'s answer: truthy when the project syncs
    automatically, else falsy with ``reason`` saying why not (shown as is)."""
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok


def _sentence(msg: str) -> str:
    """``msg`` ending in exactly one full stop (an ellipsis is kept)."""
    msg = (msg or "").strip()
    return msg if msg.endswith(("…", "?", "!")) else msg.rstrip(".") + "."


def _short(msg: str) -> str:
    """The first line of a failure, for the chip."""
    first = (msg.strip().splitlines() or [""])[0].removeprefix("Not synced: ")
    return first if len(first) <= 70 else first[:69].rstrip(" ,;:") + "…"


def finish_open_merges(git_ops, cache: str, took: "Callable[[str, SyncResult], None]",
                       timeout: float = 3.0) -> None:
    """At the start of the app, before anything reads the hub projects in ``cache``: a merge that
    was only half in a folder, because the app was closed or the power went, is finished, as the
    first job of its git queue. ``took(folder, result)`` later hears what came of it. The start
    waits for that, but no longer than ``timeout`` seconds: what comes then comes like any
    other sync. (There is hardly ever one. The hub's records are finished before this:
    ``recordintake.finish_open_merges``.)"""
    try:
        folders = [os.path.join(cache, n) for n in sorted(os.listdir(cache))]
    except OSError:                             # no hub project here yet
        return
    end, done = time.monotonic() + timeout, []
    for folder in folders:
        if os.path.exists(gitnotes.path(folder, "merge.json")):
            done.append(threading.Event())

            def work(repo, ready=done[-1]) -> SyncResult:
                try:
                    return repo.late()
                finally:
                    ready.set()
            git_ops.run(folder, work, title="Finishing an interrupted sync",
                        why="The app was closed while files of a project were replaced",
                        on_done=lambda res, folder=folder: took(folder, res))
    for ready in done:
        ready.wait(max(0.0, end - time.monotonic()))


class ProjectSyncService(QObject):
    synced = Signal(str, list)      # (project id, paths origin's commits changed here)
    status = Signal(str)            # one line for the status bar: changes + failures only
    notice = Signal(str)            # … that must not be missed: what a merge has to say
    changed = Signal(str)           # a project's sync state changed ("": every project)

    COMMIT_DEBOUNCE_MS = 5000       # a run's tags, plot and block → one sync
    PERIOD_MS = 120_000             # the active project's background cadence
    TOUCH_COOLDOWN_S = 30.0         # the periodic / record-arrival nudges
    ASSET_COOLDOWN_S = 20.0         # between syncs a broken image asks for
    ASSET_IDLE_COOLDOWN_S = 120.0   # after such a sync brought nothing new
    FAIL_BACKOFF_S = 300.0
    RACE_RETRY_S = 5.0              # the folder was written all through a sync: again soon
    RACE_QUIET = 3                  # … this often in a row before the user is told
    RACE_RETRY_SLOW_S = 30.0        # … and this far apart from then on
    MAX_PARALLEL = 2                # syncs running at once; the rest wait their turn
    SPREAD_S = 3.0                  # all benches are not to sync in the same moment
    RECORD_WAIT_S = 1.0             # an own edit is on its way to the hub: look again after this
    RECORD_TRIES = 10               # … so often, and then sync anyway
    LATE_S = (5.0, 15.0, 60.0)      # a file could not go in: tried again after this, the last
    #                                 one again and again

    def __init__(self, git_ops, manager, hub=None, *, identity=None,
                 allow_local: bool = False, backup_dir: str = "", parent=None):
        super().__init__(parent)
        self._ops = git_ops
        self._mgr = manager
        self._hub = hub                        # .git_credential(pid) -> (url, user, pass) | None
        self._identity = identity              # () -> (name, email) | None
        self._allow_local = allow_local        # tests: a file:// remote
        self._backup_dir = backup_dir          # where first-sync backups go; "" = none
        self._connected = False
        self._inflight: set = set()            # pids with a sync queued or running
        self._again: set = set()               # asked for again while in flight
        self._asset_reason: set = set()        # the running sync was asked for by an image
        self._last: dict = {}                  # pid -> monotonic start of its last sync
        self._asset_until: dict = {}           # pid -> ignore image reports before this
        self._fail_until: dict = {}            # pid -> back off until this
        self._failed_msg: dict = {}            # pid -> the failure already reported
        self._raced: dict = {}                 # pid -> syncs in a row that somebody outran
        self._record_waits: dict = {}          # pid -> times its sync waited for the record
        self._told: dict = {}                  # pid -> what the user knows already (syncnews)
        self.open_layout: Any = lambda _pid: ""     # its layout file on screen: "layouts/x.json"
        self._late: dict = {}                  # pid -> (timer, tries) for files not in yet
        self._put_back: dict = {}              # pid -> files that were missing, and are back
        self._debounce: dict = {}              # pid -> the after-commit timer
        self._deferred: dict = {}              # pid -> the ONE sync a cooled-down nudge armed
        self._waiting: list = []               # pids waiting for a free slot, in order
        self._ok_at: dict = {}                 # pid -> wall time of its last good sync
        self._ok_msg: dict = {}                # pid -> what that sync said
        self._git = None                       # GitProbe once probed (None: assume git runs)
        self.records: Any = None               # RecordIntake: the hub's records (the app)
        self._period = QTimer(self)
        self._period.setInterval(self.PERIOD_MS)
        self._period.timeout.connect(self._tick)

    # -- eligibility -----------------------------------------------------------
    def remote_for(self, pid: str) -> str:
        """The hub's repo URL for ``pid`` ("" unless it is a provisioned hub project)."""
        if not pid or not self._mgr.is_on_hub(pid):
            return ""
        return self._mgr.hub_git_remote(pid) or ""

    def eligible(self, pid: str) -> Eligibility:
        """Whether project ``pid`` syncs automatically right now — falsy with the
        reason when it does not."""
        why = self._why_not(pid)
        return Eligibility(not why, why)

    def _why_not(self, pid: str) -> str:
        if is_reserved_project_id(pid):              # the Lab: a newer ferroDAC's repo
            return lab_refusal("synced")
        if not self.remote_for(pid):
            return ("not a hub project" if not pid or not self._mgr.is_on_hub(pid)
                    else "the hub has not given this project a repo yet")
        if self._mgr.get(pid) is None:
            return "the project is not on this machine"
        if self._git is not None and not self._git.ok:
            return self._git.error or GIT_MISSING
        if not self._connected:
            return "not connected to the hub"
        if self.records is not None and self.records.busy(pid):
            return ("a change from the hub is only half in the folder (another program "
                    "has one of the files open)")
        return ""

    @property
    def connected(self) -> bool:
        return self._connected

    def in_flight(self, pid: str) -> bool:
        """A sync of ``pid`` is running or waiting for a free slot."""
        return pid in self._inflight or pid in self._waiting

    def synced_this_session(self, pid: str) -> bool:
        """A sync of ``pid`` succeeded since the app started: the folder holds what
        its colleagues had published by then (the channel colours wait for it)."""
        return pid in self._ok_at

    def running(self, pid: str) -> bool:
        """A sync of ``pid`` is running on its git worker now (not one waiting for
        a slot). A layout write waits for its end, which ``changed(pid)`` tells: in the
        middle of a merge it would only make the merge begin again (DESIGN §8.5.4)."""
        return pid in self._inflight

    # -- git -------------------------------------------------------------------
    def set_git(self, probe) -> None:
        """The startup probe's answer (core.gitbin.GitProbe). While git does not
        run, nothing syncs and every project's reason says why."""
        self._git = probe
        self.changed.emit("")

    @property
    def git_problem(self) -> str:
        """Why git does not run here ("" when it does, or before the probe)."""
        g = self._git
        return "" if g is None or g.ok else (g.error or GIT_MISSING)

    # -- what the user sees ------------------------------------------------------
    def last_error(self, pid: str) -> str:
        """The failure of ``pid``'s last automatic sync ("" once one succeeded)."""
        return self._failed_msg.get(pid, "")

    def describe(self, pid: str) -> str:
        """One line on project ``pid``'s automatic sync with the hub (the History
        dialog shows it)."""
        if self.git_problem:
            return (f"Project history and the hub file sync are off: "
                    f"{_sentence(self.git_problem)}")
        head = "Automatic sync with the hub"
        why = self._why_not(pid)
        if why:
            return f"{head}: off — {_sentence(why)}"
        if pid in self._failed_msg:
            wait = self._fail_until.get(pid, 0.0) - time.monotonic()
            nxt = f" Next try in {math.ceil(wait / 60)} min." if wait > 0 else ""
            if pid in self._raced and self.deferred(pid):
                nxt = " Next try in a few seconds."
            return f"{head}: failing — {_sentence(self._failed_msg[pid])}{nxt}"
        if self.in_flight(pid):
            return f"{head}: running…"
        if pid in self._raced:
            return (f"{head}: on — somebody else was at work in the project's folder or "
                    "repository during the last sync; it runs again in a few seconds.")
        if pid in self._ok_at:
            at = time.strftime("%H:%M", time.localtime(self._ok_at[pid]))
            return f"{head}: on — last synced at {at}: {_sentence(self._ok_msg[pid])}"
        return f"{head}: on."

    def attention(self, pid: str) -> tuple:
        """``(text, tooltip)`` for the status-bar chip while project file sync needs
        the user's eye — git does not run (whatever project is open), project ``pid``'s
        records from the hub cannot be merged, or its automatic sync is failing (until
        one succeeds), or the records of a project that is not open wait — else
        ``("", "")``."""
        if self.git_problem:
            path = getattr(self._git, "path", "")
            where = f"\n\ngit: {path}" if path else ""
            return (f"Project file sync is off: {self.git_problem}",
                    f"{_GIT_HELP}{where}")
        msg = self._failed_msg.get(pid, "") if pid else ""
        failing = ("", "")
        if msg and self.eligible(pid):
            failing = (f"Project sync failing: {_short(msg)}",
                       f"{msg}\n\nThis project's files are not reaching the hub's repo "
                       "(and the others' are not arriving). ferroDAC retries on its "
                       "own; Project ▸ History… shows the details.")
        for tell in (pid and self._held_up(pid), failing, self._held_up("")):
            if tell and tell[0]:
                return tell
        return ("", "")

    def _held_up(self, pid: str) -> tuple:
        """``attention`` for the records of ``pid``, or of any project without one."""
        name, why = self.records.problem(pid) if self.records is not None else ("", "")
        return (f"Project “{name}”: {WAITING}: {_short(why)}",
                f"{why}\n\nWhat colleagues changed in this project is not merged into it "
                "here yet. Nothing is lost, but what you change in it waits too: it reaches "
                "them as soon as this works. ferroDAC tries again on its own."
                ) if why else ("", "")

    # -- triggers --------------------------------------------------------------
    def set_connected(self, on: bool) -> None:
        """The hub link is up (True) or gone: start/stop the cadence; a fresh link
        forgets earlier failures and syncs the active project at once."""
        on = bool(on)
        if on == self._connected:
            return
        self._connected = on
        if on:
            self._fail_until.clear()
            self._failed_msg.clear()
            self._raced.clear()
            self._period.start()
            self.touch(self._active_id(), "connect")
        else:
            self._period.stop()
            for t in (*self._debounce.values(), *self._deferred.values()):
                t.stop()
            self._waiting.clear()
        self.changed.emit("")

    def after_commit(self, pid: str) -> None:
        """A boundary commit landed in project ``pid``: publish it soon (debounced,
        so a run's tags, plot and block go up as one sync)."""
        if not self.eligible(pid):
            return
        t = self._debounce.get(pid)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(self.COMMIT_DEBOUNCE_MS)
            t.timeout.connect(lambda pid=pid: self.sync(pid, "commit"))
            self._debounce[pid] = t
        t.start()

    def after_commit_path(self, path: str) -> None:
        """`after_commit` for the project whose folder is ``path`` (a commit queued
        by folder, e.g. a procedure's)."""
        pid = self.project_id_for(path)
        if pid:
            self.after_commit(pid)

    def project_id_for(self, path: str) -> str:
        ap = os.path.normcase(os.path.abspath(path or ""))
        for p in self._mgr.projects():
            if os.path.normcase(os.path.abspath(p.path)) == ap:
                return p.id
        return ""

    def touch(self, pid: str, reason: str = "") -> bool:
        """A nudge (activation, the hub link, the cadence, a record arriving, a
        channel renamed): sync now unless one started within ``TOUCH_COOLDOWN_S``
        (activation and the link always sync). Inside the cooldown a nudge is not
        dropped: it arms ONE deferred sync for when the cooldown ends (later nudges
        join it, and any sync that starts first covers it) — except the cadence's
        own tick, which simply waits for the next one. What all benches hear at the same
        time is spread (``SPREAD_S``). Returns True if a sync was
        queued, deferred or is already running."""
        if not self.eligible(pid):
            return False
        wait = 0.0
        if reason not in ("connect", "activate"):
            wait = max(wait, self._last.get(pid, -1e9) + self.TOUCH_COOLDOWN_S
                       - time.monotonic())
            if wait and reason == "period":
                return False
        if reason in ("connect", "records"):
            wait += random.uniform(0, self.SPREAD_S)
        if wait:
            self._defer(pid, wait)
            return True
        return self.sync(pid, reason or "touch")

    def _defer(self, pid: str, wait_s: float) -> None:
        t = self._deferred.get(pid)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda pid=pid: self.sync(pid, "deferred"))
            self._deferred[pid] = t
        if not t.isActive():                   # ONE deferred sync, never pushed later
            t.start(max(1, math.ceil(wait_s * 1000)))

    def _sync_within(self, pid: str, wait_s: float) -> None:
        """Arm the deferred sync of ``pid`` for ``wait_s`` from now at the latest (a
        nudge during the sync that just ended may have armed it for later)."""
        t = self._deferred.get(pid)
        if t is not None and t.isActive() and t.remainingTime() > wait_s * 1000:
            t.stop()
        self._defer(pid, wait_s)

    def deferred(self, pid: str) -> bool:
        """A nudge inside the cooldown armed a sync of ``pid`` that has not run yet."""
        t = self._deferred.get(pid)
        return t is not None and t.isActive()

    def asset_missing(self, pid: str, relpath: str = "") -> bool:
        """A document in project ``pid`` cannot load a local image: the file may be
        on the hub already — sync (with a cooldown; longer when the sync brings
        nothing, so a file that is simply gone does not keep asking)."""
        if not self.eligible(pid):
            return False
        now = time.monotonic()
        if now < self._asset_until.get(pid, 0.0):
            return False
        self._asset_until[pid] = now + self.ASSET_COOLDOWN_S
        self._asset_reason.add(pid)
        log.info("project %s: image %r missing — syncing with the hub", pid[:8], relpath)
        return self.sync(pid, "asset")

    def _tick(self) -> None:
        pid = self._active_id()
        if pid:
            self.touch(pid, "period")

    def _active_id(self) -> str:
        a = getattr(self._mgr, "active", None)
        return a.id if a is not None else ""

    # -- the sync --------------------------------------------------------------
    def sync(self, pid: str, reason: str = "") -> bool:
        """Queue one sync of project ``pid`` on its git queue. A request while one
        is in flight runs once more after it (the later commit it stands for is
        not lost); one while ``MAX_PARALLEL`` others run waits for a free slot;
        a project in failure backoff is left alone."""
        if not self.eligible(pid):
            return False
        if time.monotonic() < self._fail_until.get(pid, 0.0):
            return False
        if self.records is not None and self.records.sending(pid):
            n = self._record_waits[pid] = self._record_waits.get(pid, 0) + 1
            if n <= self.RECORD_TRIES:
                self._sync_within(pid, self.RECORD_WAIT_S)
                return True
        self._record_waits.pop(pid, None)
        t = self._deferred.get(pid)
        if t is not None:
            t.stop()                           # this sync covers the deferred nudge
        if pid in self._inflight:
            self._again.add(pid)
            return True
        if pid in self._waiting:
            return True
        if len(self._inflight) >= self.MAX_PARALLEL:
            if pid == self._active_id():
                self._waiting.insert(0, pid)   # what the user looks at goes first
            else:
                self._waiting.append(pid)
            return True
        self._start(pid, reason)
        return True

    def backup_args(self, pid: str) -> dict:
        """Where the backup of project ``pid`` before its first merge goes, for
        ``ProjectRepo.back_up`` and ``sync``; {} where this service takes none. The name
        of its files begins with the project's name: an id says nothing to a person."""
        if not self._backup_dir:
            return {}
        from ..store import retention          # the bundles share store.zarr's disk:
        name = getattr(self._mgr.get(pid), "name", "") or ""    # never push it below the
        return {"backup_dir": self._backup_dir,                 # store's floor
                "backup_name": f"{str(name)[:40]}-{pid}",
                "backup_keep_free": retention.FLOOR_BYTES}

    def _start(self, pid: str, reason: str) -> None:
        p = self._mgr.get(pid)
        url = self.remote_for(pid)
        self._inflight.add(pid)
        self._last[pid] = time.monotonic()
        author = self._identity() if self._identity is not None else None
        hub, allow_local, backup = self._hub, self._allow_local, self.backup_args(pid)
        log.debug("project %s: sync (%s)", pid[:8], reason)

        def work(repo):                        # the git worker
            try:
                if repo.remote_url() != url:
                    repo.set_remote(url, allow_local=allow_local)
            except FileNotFoundError:          # no git: say so, not "[WinError 2]"
                return SyncResult(False, GIT_MISSING, behind=repo.behind())
            cred = hub.git_credential(pid) if hub is not None else None
            if not cred and needs_hub_credential(url, pid):
                return SyncResult(False, NO_CREDENTIAL, behind=repo.behind())
            return repo.sync(hub_credential_for(url, pid, cred), author=author, **backup)

        self._ops.run(p.path, work, title="Syncing project with the hub",
                      why="Publishing this project's files and fetching the others' "
                          "(DESIGN §8.2)",
                      on_done=lambda res, pid=pid: self._done(pid, res),
                      on_error=lambda msg, pid=pid: self._error(pid, str(msg)))
        self.changed.emit(pid)

    def _done(self, pid: str, res: SyncResult) -> None:
        if res.retried:
            log.info("project %s: files were written during the sync; merged again %d time(s): "
                     "%s", pid[:8], res.retried, res.message)
        asked_by_image = pid in self._asset_reason
        self._asset_reason.discard(pid)
        # Also of a sync that failed: what it has merged is in the folder, and the next one
        # will not say it again. (It still counts as running. So if the files make the app ask
        # for another sync, that one comes after what this one has ended with.)
        try:
            lines = self.took(pid, res, say=False)
        finally:
            self._inflight.discard(pid)
        if not res.ok:
            if res.raced:
                self._outrun(pid, res.message, res.backup, lines)
            else:
                self._error(pid, res.message or "sync failed", res.backup, lines)
            return
        self._fail_until.pop(pid, None)
        self._failed_msg.pop(pid, None)
        self._raced.pop(pid, None)
        self._ok_at[pid] = time.time()
        self._ok_msg[pid] = res.message or "Synced."
        if lines:
            backup = _sentence(res.backup) if res.backup else ""
            self.notice.emit(self._about(pid, *lines, backup[:1].upper() + backup[1:]))
        else:
            line = self._summary(pid, res.pulled, res.pushed) if res.pulled or res.pushed else ""
            if res.backup:                     # said once: the watermark makes it once
                line = (f"{line.rstrip('.')}; {res.backup}" if line
                        else self._about(pid, res.backup))
            if line:
                self.status.emit(line)
        if asked_by_image and not res.pulled:
            self._asset_until[pid] = time.monotonic() + self.ASSET_IDLE_COOLDOWN_S
        if pid in self._again:
            self._again.discard(pid)
            # bound to this service: a follow-up left queued when it is deleted
            # (its window closed) is dropped, not run on the deleted object
            QTimer.singleShot(0, self, lambda pid=pid: self.sync(pid, "again"))
        self._next_later()
        self.changed.emit(pid)

    # -- what git's work did in a folder -----------------------------------------
    def took(self, pid: str, res: SyncResult, say: bool = True) -> list:
        """``res`` has happened in the folder of project ``pid``: the app and the hub's record
        hear of the files, and what could not go in is tried again later. Returns what there is
        to tell the user, in sentences; ``say``: it is said here."""
        p = self._mgr.get(pid)
        if p is None:                          # removed meanwhile
            return []
        if res.pulled:
            self.synced.emit(pid, res.pulled)
        elif self.records is not None:         # (its first sync has made the folder a clone:
            self.records.synced(pid, [])       # from now on its records can be merged)
        if res.gone and self.records is not None:
            self.records.closed(pid, res.gone)
        lines = news(res, p.path, self._told.setdefault(pid, set()), self.open_layout(pid))
        for line in lines:
            log.info("project %s: %s", pid[:8], line)
        if res.repaired:
            log.info("project %s: put back what an older version had left out: %s", pid[:8],
                     some(res.repaired))
        if res.missing:
            self._put_back[pid] = sorted({*self._put_back.get(pid, ()), *res.missing})
            self.changed.emit(pid)
        self._come_back(pid, any(n["kind"] != "name" for n in res.behind.values()))
        if say and lines:
            self.notice.emit(self._about(pid, *lines))
        return lines

    def took_at(self, path: str, res: SyncResult) -> None:
        """``took`` for the project whose folder is ``path``."""
        pid = self.project_id_for(path)
        if pid:
            self.took(pid, res)

    def look_for_rests(self) -> None:
        """At the start: the projects with files that could not go in, or with a merge that is
        half in, get a look each."""
        for p in self._mgr.projects():
            if gitnotes.behind(p.path) or os.path.exists(gitnotes.path(p.path, "merge.json")):
                self._try_late(p.id)

    def _come_back(self, pid: str, wanted: bool) -> None:
        """The timer for files that are not in the folder yet. Each time a little later, and from
        the start when it was none."""
        timer, n = self._late.get(pid, (None, 0))
        if not wanted:
            if timer is not None:
                timer.stop()
                del self._late[pid]
            return
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._try_late(pid))
        if not timer.isActive():
            self._late[pid] = timer, n + 1
            timer.start(int(self.LATE_S[min(n, len(self.LATE_S) - 1)] * 1000))

    def _try_late(self, pid: str) -> None:
        p = self._mgr.get(pid)
        if p is None:
            self._come_back(pid, False)
            return
        author = self._identity() if self._identity is not None else None

        def work(repo) -> SyncResult:
            did = repo.late()
            if did.merged_again:                # with what was made of the old one meanwhile
                repo.commit("Merged with what others had changed", author=author)
            return did

        def done(did: SyncResult) -> None:
            self.took(pid, did)
            if did.merged_again:
                self.after_commit(pid)
        self._ops.run(p.path, work, title="Updating files that were in use",
                      why="A sync could not replace them, another program had them open",
                      on_done=done)

    # -- files that were missing ---------------------------------------------------
    def put_back(self, pid: str) -> list:
        """The files of ``pid`` that were gone, though nobody had deleted them in ferroDAC, and
        that are back since. Until the user has said what he thinks of it."""
        return self._put_back.get(pid, [])

    def keep_put_back(self, pid: str) -> None:
        self._put_back.pop(pid, None)
        self.changed.emit(pid)

    def delete_put_back(self, pid: str) -> None:
        """They were deleted on purpose: gone again, and for everybody."""
        p, files = self._mgr.get(pid), self._put_back.pop(pid, [])
        self.changed.emit(pid)
        if p is None or not files:
            return
        author = self._identity() if self._identity is not None else None

        def work(repo) -> tuple:
            return repo.delete(files, f"Deleted for everybody: {some(files)}", author), \
                repo.last_error

        def done(got: tuple) -> None:
            gone, error = got
            if gone:
                self.synced.emit(pid, gone)     # the views and the hub's record follow
                self.after_commit(pid)
            left = [f for f in files if f not in gone]
            say = f"{some(gone)} deleted for everybody." if gone and not error else ""
            if left:
                say += f" {some(left)} cannot be deleted now, another program has it open."
            if error:
                say += f" Not published yet: {_sentence(error)}"
            self.notice.emit(self._about(pid, say.strip()))
        self._ops.run(p.path, work, title="Deleting files for everybody",
                      why="They were missing in the project's folder", on_done=done)

    def _outrun(self, pid: str, msg: str, backup: str, lines: list) -> None:
        """A sync that gave way to somebody else in the folder or at origin
        (``SyncResult.raced``): run it again in seconds. Not a failure, so nothing is
        shown until ``RACE_QUIET`` in a row ended like this. (``lines``: of what it had done
        by then.)"""
        if lines:
            self.notice.emit(self._about(pid, *lines))
        self._again.discard(pid)               # the retry stands for it
        n = self._raced[pid] = self._raced.get(pid, 0) + 1
        tell = n >= self.RACE_QUIET
        wait = self.RACE_RETRY_SLOW_S if tell else self.RACE_RETRY_S
        log.info("project %s: sync outrun (%d in a row), again in %g s: %s",
                 pid[:8], n, wait, msg)
        if backup:                             # said once (the watermark)
            self.status.emit(self._about(pid, backup))
        if tell:
            self._failed_msg[pid] = msg        # (the files it names may change: said once)
            if n == self.RACE_QUIET:
                log.warning("project %s: sync failed: %s", pid[:8], msg)
                self.status.emit(f"Project sync: {msg}")
        self._sync_within(pid, wait)
        self._next_later()
        self.changed.emit(pid)

    def _error(self, pid: str, msg: str, backup: str = "", lines: "list | None" = None) -> None:
        self._raced.pop(pid, None)
        self._inflight.discard(pid)
        self._asset_reason.discard(pid)
        self._again.discard(pid)               # the backoff below would refuse it
        self._fail_until[pid] = time.monotonic() + self.FAIL_BACKOFF_S
        if lines:                              # what it had done by then, and the failure in
            self._failed_msg[pid] = msg        # one: a second line would replace the first
            log.warning("project %s: sync failed: %s", pid[:8], msg)
            self.notice.emit(self._about(pid, *lines, backup and _sentence(backup),
                                         f"Then the sync failed: {msg}"))
        elif backup:                           # said once (the watermark), likewise
            self._failed_msg[pid] = msg
            log.warning("project %s: sync failed: %s", pid[:8], msg)
            self.status.emit(f"{self._about(pid, backup).rstrip('.')}; "
                             f"then the sync failed: {msg}")
        elif self._failed_msg.get(pid) != msg:
            self._failed_msg[pid] = msg
            log.warning("project %s: sync failed: %s", pid[:8], msg)
            self.status.emit(f"Project sync: {msg}")
        self._next_later()
        self.changed.emit(pid)

    def _next_later(self) -> None:
        """A slot came free: start the syncs waiting for one (next event-loop turn,
        after a follow-up sync of the project that just finished). Bound to this
        service like that follow-up: deleted first, nothing starts."""
        if self._waiting:
            QTimer.singleShot(0, self, self._start_waiting)

    def _start_waiting(self) -> None:
        while self._waiting and len(self._inflight) < self.MAX_PARALLEL:
            self.sync(self._waiting.pop(0), "queued")

    def _about(self, pid: str, *lines: str) -> str:
        p = self._mgr.get(pid)
        return f"{getattr(p, 'name', '') or pid[:8]}: {' '.join(filter(None, lines))}"

    def _summary(self, pid: str, pulled: list, pushed: bool) -> str:
        parts = []
        if pulled:
            n = len(pulled)
            parts.append(f"{n} file{'s' if n != 1 else ''} arrived")
            if COLOURS_FILE in pulled:            # the charts may change colour
                parts.append("channel colours updated")
        if pushed:
            parts.append("changes published")
        return self._about(pid, f"synced with the hub ({', '.join(parts)})")


class ProjectSyncChip(QLabel):
    """A status-bar chip that keeps a project-sync problem on screen until it is
    gone — git does not run here, the active project's automatic sync is failing, or
    the hub's records of a project wait (``ProjectSyncService.attention``). Hidden
    while there is none."""

    def __init__(self, service: ProjectSyncService, active_id, parent=None):
        super().__init__(parent)
        self._svc = service
        self._active_id = active_id              # () -> the active project's id
        self.setStyleSheet("color:#f0883e; font-weight:bold; padding:0 6px;")
        self.hide()
        service.changed.connect(self._on_changed)

    def _on_changed(self, _pid: str) -> None:
        self.refresh()

    def refresh(self) -> None:
        text, tip = self._svc.attention(self._active_id() or "")
        self.setText(f"⚠ {text}" if text else "")
        self.setToolTip(tip)
        self.setVisible(bool(text))


class PutBackButton(QPushButton):
    """In the status bar while files of the open project were missing and are put back
    (``ProjectSyncService.put_back``): whoever has deleted them with another program can say so
    here. Else they would come back each time."""

    def __init__(self, service: ProjectSyncService, active_id, parent=None):
        super().__init__(parent)
        self._svc, self._active_id = service, active_id     # () -> the active project's id
        self.setFlat(True)
        self.setStyleSheet("color:#4dabf7; padding:0 6px;")
        self.clicked.connect(self._ask)
        service.changed.connect(self.refresh)
        self.hide()

    def refresh(self, _pid: str = "") -> None:
        files = self._svc.put_back(self._active_id() or "")
        self.setText(f"{len(files)} missing file{'s' if len(files) != 1 else ''} put back…")
        self.setToolTip(some(files, 10))
        self.setVisible(bool(files))

    def _ask(self) -> None:
        pid = self._active_id() or ""
        files = self._svc.put_back(pid)
        if not files:
            return
        box = QMessageBox(QMessageBox.Icon.Question, "Files were put back",
                          "These files were missing in the project's folder, and nobody had "
                          "deleted them in ferroDAC. So they were put back:\n\n"
                          + "\n".join(files[:12])
                          + (f"\n… and {len(files) - 12} more" if len(files) > 12 else "")
                          + "\n\nWere they deleted on purpose?", parent=self.window())
        delete = box.addButton("Delete for everybody", QMessageBox.ButtonRole.DestructiveRole)
        keep = box.addButton("Keep them", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.exec()
        if box.clickedButton() is delete:
            self._svc.delete_put_back(pid)
        elif box.clickedButton() is keep:
            self._svc.keep_put_back(pid)
