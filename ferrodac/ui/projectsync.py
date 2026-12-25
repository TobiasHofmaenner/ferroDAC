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
  each (re)connect, and while a re-sent version is no longer applied
  (``ProjectManager.apply_hub_record``), applying a newer one rewrites the
  cache's project.json and layouts, so syncing projects nobody has open would
  publish those rewrites over a collaborator's git-only edits from every bench.
  A nudge inside the ``TOUCH_COOLDOWN_S`` cooldown is not dropped: it re-arms ONE
  deferred sync for when the cooldown ends. At most ``MAX_PARALLEL`` syncs run at
  once (the rest wait their turn, the active project first).

The conflict policy and the never-leave-markers rule live in ``ProjectRepo.sync``
(files the hub re-materialises and documents keep OUR copy — in a folder's first
sync only the record files do, the rest take origin's and save ours beside it;
anything else aborts the merge and is reported — the History dialog is the
manual path). A failed sync
backs off for ``FAIL_BACKOFF_S`` and is reported once per distinct reason; a sync
that pulled files emits ``synced`` so the app refreshes what shows them.

Files written while a sync runs (a hub record, a rename, a document) are committed
and merged inside that sync (``ProjectRepo.sync``, DESIGN §8.2 "Written during a
sync"). A folder that is written faster than that gives ``SyncResult.raced``: nothing
is wrong, so there is no back-off and no message; the sync runs again after
``RACE_RETRY_S``. Only when ``RACE_QUIET`` syncs in a row end that way is it reported
like a failure, still tried again every ``RACE_RETRY_SLOW_S``.

Never silent: ``eligible(pid)`` says WHY a project does not sync (git missing —
probed once at startup, see ``set_git`` —, not a hub project, no repo yet, no hub
link, the Lab — a newer ferroDAC's repo, never synced by this version); a project's last failure stays on record until a sync succeeds; and
``describe`` / ``attention`` turn both into the History dialog's line and the
status-bar chip (``ProjectSyncChip``), which stays up while git is missing or the
active project's sync is failing. A repo the hub provisioned is private, so it is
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

import dataclasses
import logging
import math
import os
import re
import time
from dataclasses import dataclass

from qtpy.QtCore import QObject, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtWidgets import QLabel

from ..core import channelcolors
from ..core.channelcolors import FILE_NAME as COLOURS_FILE
from ..core.gitbin import GIT_MISSING
from ..core.proc import run_hidden
from ..core.projectgit import SyncResult, keep_ours
from ..core.projectlock import project_lock
from ..core.reserved import is_reserved_project_id, lab_refusal
from .recordintake import WAITING

log = logging.getLogger("ferrodac.projectsync")


def _rel(relpath: str) -> str:
    rel = relpath.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def sync_keep_ours(relpath: str) -> bool:
    """The automatic sync's conflict policy: ``projectgit.keep_ours`` plus the
    channel colours (``source_colors.json``, core.channelcolors): two benches that
    gave channels colours at the same time must not block the sync. Git keeps this
    bench's whole file then; ``sync_project`` puts the other side's colours back
    key by key. In a folder's first sync origin's copy wins and this bench's is
    saved beside it (``ProjectRepo.sync``). It lives here and not in projectgit,
    which the hub imports and which stays as it was."""
    return keep_ours(relpath) or _rel(relpath) == COLOURS_FILE


class ColourConflicts:
    """``sync_keep_ours`` as a sync's conflict policy, noting each conflict on the
    channel colours file it resolves: the three sides git holds at that moment
    (the common ancestor's entries, ours, theirs). Keeping ours keeps this bench's
    WHOLE file, which would drop the colours a colleague gave (a colour chosen by
    hand put back by another bench's automatic one); ``merged`` says what the file
    must hold instead. A folder's first sync (no history shared with origin) is not
    noted: there origin's copy is taken and ours saved beside it, as for every
    file. Never raises (it runs inside the merge: an exception there would leave
    the folder mid-merge)."""

    def __init__(self, path: str):
        self.path = path
        self.seen: list = []                # (base, ours, theirs) entries, merge order

    def __call__(self, relpath: str) -> bool:
        if _rel(relpath) == COLOURS_FILE:
            try:
                sides = self._sides(relpath)
            except Exception as exc:        # noqa: BLE001 — keep-ours then, as before
                log.warning("could not read the sides of the channel colours "
                            "conflict in %s: %s", self.path, exc)
                sides = None
            if sides is not None:
                self.seen.append(sides)
        return sync_keep_ours(relpath)

    def _git(self, *args):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        return run_hidden(["git", "-C", self.path, *args], capture_output=True,
                          env=env, timeout=30)

    def _sides(self, rel: str):
        if self._git("merge-base", "HEAD", "MERGE_HEAD").returncode != 0:
            return None                     # a first sync (or unsure): left to git
        sides = []
        for stage in (1, 2, 3):
            r = self._git("cat-file", "blob", f":{stage}:{rel}")
            if r.returncode != 0:
                if stage == 1:              # both sides added the file
                    sides.append({})
                    continue
                return None                 # a side removed it: keep ours
            entries = channelcolors.entries_of(r.stdout)
            if entries is None:             # a side this version cannot read
                return None
            sides.append(entries)
        return tuple(sides)

    def merged(self, current: dict) -> dict:
        """The entries the file must hold, given ``current`` (what it holds after
        the sync): each noted conflict merged key by key (``channelcolors.merge3``),
        a later one on top of the earlier one's result, and what the merges after
        it changed (``current`` against the copy git kept) on top of that."""
        result = None
        for base, ours, theirs in self.seen:
            result = channelcolors.merge3(base, ours if result is None else result,
                                          theirs)
        return channelcolors.merge3(self.seen[-1][1], current, result or {})


def _colours_note(message: str) -> str:
    """A sync's ``Merged (…).`` message once the colours were merged key by key:
    the file leaves the "kept this copy of" list, the merge is said instead."""
    m = re.fullmatch(r"Merged \((.*)\)\.", message, re.S)
    if not m:
        return message
    parts = []
    for part in m.group(1).split("; "):
        if part.startswith("kept this copy of "):
            files = [f for f in part[len("kept this copy of "):].split(", ")
                     if _rel(f) != COLOURS_FILE]
            if files:
                parts.append("kept this copy of " + ", ".join(files))
        else:
            parts.append(part)
    said = "merged the channel colours key by key"
    if said not in parts:
        parts.append(said)
    return f"Merged ({'; '.join(parts)})."


def sync_project(repo, cred=None, **kw) -> SyncResult:
    """``repo.sync(cred, **kw)`` as the automatic sync runs it: ``sync_keep_ours``
    as the conflict policy, and where a conflict on the channel colours kept this
    bench's whole file, the colleague's colours put back key by key
    (``ColourConflicts``): the merged file is written and a second sync publishes
    it at once (at most twice, if origin keeps moving; then the next sync). Never
    raises, like ``repo.sync``."""
    noted = ColourConflicts(repo.path)
    res = repo.sync(cred, keep_ours=noted, **kw)
    for _ in range(2):
        if not (noted.seen and getattr(res, "ok", False)):
            break
        with project_lock(repo.path).hold("the channel colours"):
            cur = channelcolors.read(repo.path)
            done = (channelcolors.replace_entries(repo.path, noted.merged(cur.entries))
                    if cur.writable else None)
        if done is None or not done.wrote:
            break
        pulled = list(dict.fromkeys([*res.pulled, COLOURS_FILE]))
        noted = ColourConflicts(repo.path)
        again = repo.sync(cred, keep_ours=noted, **kw)
        pushed = res.pushed or (again.ok and again.pushed)
        msg = _colours_note(res.message.removesuffix(" Pushed."))
        res = dataclasses.replace(
            res, message=msg + (" Pushed." if pushed else ""), pushed=pushed,
            pulled=list(dict.fromkeys([*pulled, *again.pulled])),
            backup=res.backup or again.backup)
        if not again.ok:                    # the merged file waits for the next sync
            res = dataclasses.replace(res, raced=again.raced)   # (soon, if only raced)
            log.warning("project %s: the merged channel colours were not published "
                        "yet: %s", repo.path, again.message)
            break
    return res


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


class ProjectSyncService(QObject):
    synced = Signal(str, list)      # (project id, paths origin's commits changed here)
    status = Signal(str)            # one line for the status bar: changes + failures only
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
        self._raced: dict = {}                 # pid -> syncs in a row the folder outran
        self._debounce: dict = {}              # pid -> the after-commit timer
        self._deferred: dict = {}              # pid -> the ONE sync a cooled-down nudge armed
        self._waiting: list = []               # pids waiting for a free slot, in order
        self._ok_at: dict = {}                 # pid -> wall time of its last good sync
        self._ok_msg: dict = {}                # pid -> what that sync said
        self._git = None                       # GitProbe once probed (None: assume git runs)
        self.records = None                    # RecordIntake: the hub's records (the app)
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
        a slot): it may be between a merge's write and its commit, so a layout
        write waits for it (DESIGN §8.5.4). ``changed(pid)`` follows its end."""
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
            return (f"{head}: on — files of the project were being written during the "
                    "last sync; it runs again in a few seconds.")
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
                "here yet. Nothing is lost, and what you change still reaches them. "
                "ferroDAC tries again on its own.") if why else ("", "")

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
        own tick, which simply waits for the next one. Returns True if a sync was
        queued, deferred or is already running."""
        if not self.eligible(pid):
            return False
        if reason not in ("connect", "activate"):
            wait = self._last.get(pid, -1e9) + self.TOUCH_COOLDOWN_S - time.monotonic()
            if wait > 0:
                if reason == "period":
                    return False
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
                return SyncResult(False, GIT_MISSING)
            cred = hub.git_credential(pid) if hub is not None else None
            if not cred and needs_hub_credential(url, pid):
                return SyncResult(False, NO_CREDENTIAL)
            return sync_project(repo, hub_credential_for(url, pid, cred),
                                author=author, **backup)

        self._ops.run(p.path, work, title="Syncing project with the hub",
                      why="Publishing this project's files and fetching the others' "
                          "(DESIGN §8.2)",
                      on_done=lambda res, pid=pid: self._done(pid, res),
                      on_error=lambda msg, pid=pid: self._error(pid, str(msg)))
        self.changed.emit(pid)

    def _done(self, pid: str, res) -> None:
        backup = getattr(res, "backup", "") or ""
        raced = bool(getattr(res, "raced", False))
        if getattr(res, "retried", 0):
            log.info("project %s: files were written during the sync; committed and "
                     "merged again %d time(s): %s", pid[:8], res.retried, res.message)
        pulled = list(getattr(res, "pulled", None) or [])
        if not getattr(res, "ok", False):
            if raced:
                self._outrun(pid, res.message, backup)
            else:
                # taken, then the sync failed: one line says both, the failure last (a
                # second line would overwrite the first in the status bar)
                self._error(pid, getattr(res, "message", "") or "sync failed",
                            backup=backup)
            if pulled:                         # merged before it failed (the push did not
                self.synced.emit(pid, pulled)  # go through): the files are in the folder,
            return                             # and the next sync will not name them again
        self._inflight.discard(pid)
        asked_by_image = pid in self._asset_reason
        self._asset_reason.discard(pid)
        self._fail_until.pop(pid, None)
        self._failed_msg.pop(pid, None)
        self._raced.pop(pid, None)
        self._ok_at[pid] = time.time()
        self._ok_msg[pid] = getattr(res, "message", "") or "Synced."
        pushed = bool(getattr(res, "pushed", False))
        if pulled:
            self.synced.emit(pid, pulled)
        line = self._summary(pid, pulled, pushed, res.message) if pulled or pushed else ""
        if backup:                             # said once: the watermark makes it once
            line = (f"{line.rstrip('.')}; {backup}" if line
                    else self._backup_line(pid, backup))
        if line:
            self.status.emit(line)
        if asked_by_image and not pulled:
            self._asset_until[pid] = time.monotonic() + self.ASSET_IDLE_COOLDOWN_S
        if pid in self._again:
            self._again.discard(pid)
            # bound to this service: a follow-up left queued when it is deleted
            # (its window closed) is dropped, not run on the deleted object
            QTimer.singleShot(0, self, lambda pid=pid: self.sync(pid, "again"))
        elif raced:                            # synced, but its follow-up (the merged
            self._sync_within(pid, self.RACE_RETRY_S)     # colours) was outrun
        self._next_later()
        self.changed.emit(pid)

    def _outrun(self, pid: str, msg: str, backup: str) -> None:
        """A sync that gave up because the project's files kept being written
        (``SyncResult.raced``): run it again in seconds. Not a failure, so nothing is
        shown until ``RACE_QUIET`` in a row ended like this."""
        self._inflight.discard(pid)
        self._asset_reason.discard(pid)
        self._again.discard(pid)               # the retry stands for it
        n = self._raced[pid] = self._raced.get(pid, 0) + 1
        tell = n >= self.RACE_QUIET
        wait = self.RACE_RETRY_SLOW_S if tell else self.RACE_RETRY_S
        log.info("project %s: sync outrun by writes (%d in a row), again in %g s: %s",
                 pid[:8], n, wait, msg)
        if backup:                             # said once (the watermark)
            self.status.emit(self._backup_line(pid, backup))
        if tell:
            self._failed_msg[pid] = msg        # (the files it names may change: said once)
            if n == self.RACE_QUIET:
                log.warning("project %s: sync failed: %s", pid[:8], msg)
                self.status.emit(f"Project sync: {msg}")
        self._sync_within(pid, wait)
        self._next_later()
        self.changed.emit(pid)

    def _error(self, pid: str, msg: str, backup: str = "") -> None:
        self._raced.pop(pid, None)
        self._inflight.discard(pid)
        self._asset_reason.discard(pid)
        self._again.discard(pid)               # the backoff below would refuse it
        self._fail_until[pid] = time.monotonic() + self.FAIL_BACKOFF_S
        if backup:                             # said once (the watermark), with
            self._failed_msg[pid] = msg        # the failure that followed it
            log.warning("project %s: sync failed: %s", pid[:8], msg)
            self.status.emit(f"{self._backup_line(pid, backup).rstrip('.')}; "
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

    def _backup_line(self, pid: str, backup: str) -> str:
        p = self._mgr.get(pid)
        return f"{getattr(p, 'name', '') or pid[:8]}: {backup}"

    def _summary(self, pid: str, pulled: list, pushed: bool, message: str) -> str:
        p = self._mgr.get(pid)
        name = getattr(p, "name", "") or pid[:8]
        parts = []
        if pulled:
            n = len(pulled)
            parts.append(f"{n} file{'s' if n != 1 else ''} arrived")
            if COLOURS_FILE in pulled:            # the charts may change colour
                parts.append("channel colours updated")
        if pushed:
            parts.append("changes published")
        text = f"{name}: synced with the hub ({', '.join(parts)})"
        note = message.removesuffix(" Pushed.")          # "Merged (…)." [+ " Pushed."]
        if note.startswith("Merged (") and note.endswith(")."):
            text += " — " + note[len("Merged ("):-2] + "."
        return text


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
