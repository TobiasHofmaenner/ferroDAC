"""One lock per project folder, inside this process. No Qt.

Three things change the files of a project folder: git (a sync puts a colleague's changes
in), the hub (a record arrives) and the user (a setter, an autosave). Until 1.4.6 nothing
kept them apart, and a record written in the first milliseconds of a ``git merge`` was lost.
A second app on the same folder is kept out elsewhere (``core/folderlock``), so a lock inside
the process is enough.

    lock = project_lock(path)
    with lock.hold("record 17", timeout=0.5): …      a worker: alone in the folder
    with lock.brief(): …                              the GUI: a small write, never waits long

Order, for everybody: the slot in the git queue first, then the lock. Whoever holds it does so
for a few milliseconds and waits for nobody: not for git, the GUI thread, the git queue, the
network, or a second folder.
"""
from __future__ import annotations

import logging
import os
import threading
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

    PATIENCE = 0.05             # s the GUI waits

    def __init__(self, path: str):
        self.path, self._lock = path, threading.RLock()
        self.why = ""

    @contextmanager
    def hold(self, why: str, timeout: "float | None" = None):
        """A worker, alone in the folder. ``why`` is what others are told who find it held.
        ``timeout`` in seconds, None waits as long as it takes."""
        if not self._lock.acquire(timeout=-1 if timeout is None else timeout):
            raise LockTimeout(self.path, self.why or "the user interface")
        was, self.why = self.why, why
        try:
            yield
        finally:
            self.why = was
            self._lock.release()

    @contextmanager
    def brief(self):
        """A small write of the GUI (read, change, replace one file). Never waits longer than
        ``PATIENCE``, and then writes without the lock, as up to 1.4.6: whoever has it looks at
        each file again before he replaces it. Yields whether it has the lock."""
        got = self._lock.acquire(timeout=self.PATIENCE)
        if not got:
            log.warning("wrote into %s without its lock, held by: %s", self.path, self.why)
        try:
            yield got
        finally:
            if got:
                self._lock.release()
