"""One lock per project folder, inside this process. No Qt.

Three things change the files of a project folder: git (a sync merges a colleague's
commits), the hub (a record arrives) and the user (a setter, an autosave). Until 1.4.6
nothing kept them apart, and a record written in the first milliseconds of a
``git merge`` was lost. A second app on the same folder is kept out elsewhere
(``core/folderlock``), so a lock inside the process is enough.

    lock = project_lock(path)
    with lock.hold("record 17", timeout=0.5): …      a worker: alone in the folder
    with lock.hold("git merge", slow=True):           longer than a few ms: nobody of the GUI waits
        with lock.let_go(): …                         the network, waiting for others
    with lock.brief(): …                              the GUI: a small write, never waits long

Order, for everybody: the slot in the git queue first, then the lock. Whoever holds it waits
for nobody: not for the GUI thread, the git queue, the network, or a second folder.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager

log = logging.getLogger(__name__)
_LOCKS: dict = {}
_GUARD = threading.Lock()


class LockTimeout(Exception):
    """The folder is held by somebody else (``why``: for what), and the caller did not want to
    wait longer."""

    def __init__(self, path: str, why: str):
        super().__init__(f"{path} is held by: {why}")
        self.why = why


def project_lock(path: str) -> "ProjectLock":
    """The lock of the folder ``path``: the same object however the path is written."""
    key = os.path.normcase(os.path.realpath(path))
    with _GUARD:
        return _LOCKS.setdefault(key, ProjectLock(key))


class ProjectLock:
    """See the module. Re-entrant: who holds it may take it again in the same thread."""

    PATIENCE = 0.05             # s the GUI waits for a holder that is not slow

    def __init__(self, path: str):
        self.path, self._lock = path, threading.RLock()
        self._owner, self._depth = 0, 0     # the thread that has it, and how many times
        self.slow, self.why = False, ""

    def _take(self, timeout: float) -> bool:
        if not self._lock.acquire(timeout=timeout):
            return False
        self._owner, self._depth = threading.get_ident(), self._depth + 1
        return True

    def _give(self) -> None:
        self._depth -= 1
        self._owner = self._owner if self._depth else 0
        self._lock.release()

    @contextmanager
    def hold(self, why: str, timeout: "float | None" = None, slow: bool = False):
        """A worker, alone in the folder. ``why`` is what others are told who find it held.
        ``timeout`` in seconds, None waits as long as it takes; ``slow``: it may take longer
        than a few milliseconds, so the GUI must not wait for it."""
        if not self._take(-1 if timeout is None else timeout):
            raise LockTimeout(self.path, self.why or "the user interface")
        was = self.slow, self.why
        self.slow, self.why = slow or self.slow, why
        try:
            yield
        finally:
            self.slow, self.why = was
            self._give()

    @contextmanager
    def let_go(self):
        """Not held in here, however often this thread has taken it. Nothing, if it has not."""
        n = self._depth if self._owner == threading.get_ident() else 0
        was = self.slow, self.why
        if n:
            self.slow, self.why = False, ""
        for _ in range(n):
            self._give()
        try:
            yield
        finally:
            for _ in range(n):
                self._take(-1)
            if n:
                self.slow, self.why = was

    @contextmanager
    def brief(self):
        """A small write of the GUI (read, change, replace one file). Waits only for a holder
        that is not slow, and never longer than ``PATIENCE``. Beside a slow one, git's own
        merge, it writes at once, as up to 1.4.6; the sync finds such a write
        (``_merge_settled``, ``_keep_newest``). Yields whether it has the lock."""
        end = time.monotonic() + self.PATIENCE
        while not (got := self._take(0.002)):
            if self.slow or time.monotonic() > end:
                break
        if not got and not self.slow:
            log.warning("wrote into %s without its lock, held by: %s", self.path, self.why)
        try:
            yield got
        finally:
            if got:
                self._give()
