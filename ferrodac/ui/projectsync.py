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
- on activation of a hub project, when the hub link comes up, and every
  ``PERIOD_MS`` while it is up: a sync of the ACTIVE project (the others catch up
  when activated).

The conflict policy and the never-leave-markers rule live in ``ProjectRepo.sync``
(files the hub re-materialises and documents keep OUR copy; anything else aborts
the merge and is reported — the History dialog is the manual path). A failed sync
backs off for ``FAIL_BACKOFF_S`` and is reported once per distinct reason; a sync
that pulled files emits ``synced`` so the app refreshes what shows them.

GUI thread only; the git work runs on the app's per-repo GitOpQueue (a worker
thread, serialised with the boundary commits and the History dialog's own ops).
The hub credential is fetched on that worker and never stored.
"""

from __future__ import annotations

import logging
import os
import time

from qtpy.QtCore import QObject, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export

log = logging.getLogger("ferrodac.projectsync")


class ProjectSyncService(QObject):
    synced = Signal(str, list)      # (project id, paths origin's commits changed here)
    status = Signal(str)            # one line for the status bar: changes + failures only

    COMMIT_DEBOUNCE_MS = 5000       # a run's tags, plot and block → one sync
    PERIOD_MS = 120_000             # the active project's background cadence
    TOUCH_COOLDOWN_S = 30.0         # the periodic / record-arrival nudges
    ASSET_COOLDOWN_S = 20.0         # between syncs a broken image asks for
    ASSET_IDLE_COOLDOWN_S = 120.0   # after such a sync brought nothing new
    FAIL_BACKOFF_S = 300.0

    def __init__(self, git_ops, manager, hub=None, *, identity=None,
                 allow_local: bool = False, parent=None):
        super().__init__(parent)
        self._ops = git_ops
        self._mgr = manager
        self._hub = hub                        # .git_credential(pid) -> (url, user, pass) | None
        self._identity = identity              # () -> (name, email) | None
        self._allow_local = allow_local        # tests: a file:// remote
        self._connected = False
        self._inflight: set = set()            # pids with a sync queued or running
        self._again: set = set()               # asked for again while in flight
        self._asset_reason: set = set()        # the running sync was asked for by an image
        self._last: dict = {}                  # pid -> monotonic start of its last sync
        self._asset_until: dict = {}           # pid -> ignore image reports before this
        self._fail_until: dict = {}            # pid -> back off until this
        self._failed_msg: dict = {}            # pid -> the failure already reported
        self._debounce: dict = {}              # pid -> the after-commit timer
        self._period = QTimer(self)
        self._period.setInterval(self.PERIOD_MS)
        self._period.timeout.connect(self._tick)

    # -- eligibility -----------------------------------------------------------
    def remote_for(self, pid: str) -> str:
        """The hub's repo URL for ``pid`` ("" unless it is a provisioned hub project)."""
        if not pid or not self._mgr.is_on_hub(pid):
            return ""
        return self._mgr.hub_git_remote(pid) or ""

    def eligible(self, pid: str) -> bool:
        return (self._connected and bool(self.remote_for(pid))
                and self._mgr.get(pid) is not None)

    @property
    def connected(self) -> bool:
        return self._connected

    def in_flight(self, pid: str) -> bool:
        return pid in self._inflight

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
            self._period.start()
            self.touch(self._active_id(), "connect")
        else:
            self._period.stop()
            for t in self._debounce.values():
                t.stop()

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
        """A nudge (activation, the hub link, the cadence, a record arriving): sync
        unless one ran within ``TOUCH_COOLDOWN_S`` (activation and the link always
        do). Returns True if a sync was queued or is already running."""
        if not self.eligible(pid):
            return False
        if (reason not in ("connect", "activate")
                and time.monotonic() - self._last.get(pid, -1e9) < self.TOUCH_COOLDOWN_S):
            return False
        return self.sync(pid, reason or "touch")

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
        not lost); a project in failure backoff is left alone."""
        if not self.eligible(pid):
            return False
        now = time.monotonic()
        if now < self._fail_until.get(pid, 0.0):
            return False
        if pid in self._inflight:
            self._again.add(pid)
            return True
        p = self._mgr.get(pid)
        url = self.remote_for(pid)
        self._inflight.add(pid)
        self._last[pid] = now
        author = self._identity() if self._identity is not None else None
        hub, allow_local = self._hub, self._allow_local
        log.debug("project %s: sync (%s)", pid[:8], reason)

        def work(repo):                        # the git worker
            if repo.remote_url() != url:
                repo.set_remote(url, allow_local=allow_local)
            cred = hub.git_credential(pid) if hub is not None else None
            creds = (cred[1], cred[2]) if cred else None
            return repo.sync(creds, author=author)

        self._ops.run(p.path, work, title="Syncing project with the hub",
                      why="Publishing this project's files and fetching the others' "
                          "(DESIGN §8.2)",
                      on_done=lambda res, pid=pid: self._done(pid, res),
                      on_error=lambda msg, pid=pid: self._error(pid, str(msg)))
        return True

    def _done(self, pid: str, res) -> None:
        self._inflight.discard(pid)
        asked_by_image = pid in self._asset_reason
        self._asset_reason.discard(pid)
        if getattr(res, "ok", False):
            self._fail_until.pop(pid, None)
            self._failed_msg.pop(pid, None)
            pulled = list(getattr(res, "pulled", None) or [])
            pushed = bool(getattr(res, "pushed", False))
            if pulled:
                self.synced.emit(pid, pulled)
            if pulled or pushed:
                self.status.emit(self._summary(pid, pulled, pushed, res.message))
            if asked_by_image and not pulled:
                self._asset_until[pid] = time.monotonic() + self.ASSET_IDLE_COOLDOWN_S
        else:
            self._error(pid, getattr(res, "message", "") or "sync failed")
        if pid in self._again:
            self._again.discard(pid)
            QTimer.singleShot(0, lambda pid=pid: self.sync(pid, "again"))

    def _error(self, pid: str, msg: str) -> None:
        self._inflight.discard(pid)
        self._asset_reason.discard(pid)
        self._fail_until[pid] = time.monotonic() + self.FAIL_BACKOFF_S
        if self._failed_msg.get(pid) != msg:
            self._failed_msg[pid] = msg
            log.warning("project %s: sync failed: %s", pid[:8], msg)
            self.status.emit(f"Project sync: {msg}")

    def _summary(self, pid: str, pulled: list, pushed: bool, message: str) -> str:
        p = self._mgr.get(pid)
        name = getattr(p, "name", "") or pid[:8]
        parts = []
        if pulled:
            n = len(pulled)
            parts.append(f"{n} file{'s' if n != 1 else ''} arrived")
        if pushed:
            parts.append("changes published")
        text = f"{name}: synced with the hub ({', '.join(parts)})"
        if message.startswith("Merged (kept"):
            text += " — " + message[len("Merged ("):].rstrip(").") + "."
        return text
