"""One ferroDAC per data folder: the lock a start takes before it touches anything
in there (DESIGN §17.1). Qt-free: a start without a window uses it too.

Two ferroDACs on one data folder write the same store, tags, projects and git clones,
and the second start renames the running one's log away. So a start locks
``<data folder>/ferrodac.lock`` and keeps it for the life of the process::

    try:
        lock = take(folder)
    except InUse as exc:
        ...                      # exc.holder: who has it, as far as it can be read

**It never locks anybody out.** The lock is the operating system's: it ends with the
process, also after a crash, a kill or a power cut. That the file exists means nothing,
and neither does the process id written in it (ids are reused), so nothing here ever
decides by them. A folder that cannot be locked (read-only, no permission, a network
folder without locks) is used unlocked, as before 1.5.0: ``problem`` says why, and the
caller logs it.

**Do not delete the file**, not even when done: whoever deletes a locked file lets the
next start lock a new one beside it.

Children do not hold it: Python opens the file close-on-exec (not inheritable on
Windows), so a git or a web view that outlives a crashed ferroDAC has no part in it.

On a Windows PC Documents may be a OneDrive folder. The locked byte lies far outside the
text, so OneDrive, a backup or a virus scanner reads the file without an error, and it
changes once per start and once per close: the same as ``ferrodac.log`` beside it, which
has always been held open there. A lock does not travel through OneDrive: two PCs that
sync one folder that way are not kept apart (each has its own copy of the file).
"""

from __future__ import annotations

import errno
import json
import os
import socket
import sys
import time
from dataclasses import asdict, dataclass, replace

FILE_NAME = "ferrodac.lock"

# How long wait_and_take() stays quiet before it gives up. A ferroDAC that crashed or was
# killed can take a moment to be gone (Windows collects its error report first), and
# somebody who starts it twice by accident should not wonder for long: 3 s. One that says
# it is closing is about to be gone, and its last work takes seconds (the store writer
# gives each of its threads up to 10 s, main() a push or fetch 5 s): 10 s, then it is
# worth a word.
WAIT_S = 3.0
CLOSING_WAIT_S = 10.0
_POLL_S = 0.1

# the byte locked on Windows: 1 GiB in, far outside the text (where SQLite locks, too).
# A locked range cannot be read by others there, and the next start must read the text.
_LOCK_AT = 0x40000000
_MAX_TEXT = 4096


@dataclass(frozen=True)
class Holder:
    """Who has the data folder, as the holder wrote it; every field may be empty (the
    text is a courtesy: unreadable or odd content only makes the message vaguer)."""
    pc: str = ""
    pid: int = 0
    version: str = ""
    started: str = ""            # local time, "2026-12-24 11:20:33"
    closing: bool = False        # its window was closed; it is writing the last data

    @property
    def here(self) -> bool:
        """It runs on this PC (by the PC's name; only the message depends on it)."""
        return bool(self.pc) and self.pc.lower() == _pc_name().lower()


class InUse(Exception):
    """Another process has the data folder."""

    def __init__(self, path: str, holder: Holder):
        super().__init__(f"{path} is locked by another ferroDAC")
        self.path = path
        self.holder = holder


class FolderLock:
    """The data folder is ours until this process ends, or, with ``problem`` set, it
    could not be locked. Nothing is released when this object is garbage collected."""

    def __init__(self, path: str, fd: int | None, holder: Holder, problem: str = ""):
        self.path = path
        self.problem = problem
        self.waited_s = 0.0          # how long wait_and_take() waited for it
        self._fd = fd
        self._holder = holder

    def say_closing(self) -> None:
        """Write into the file that this ferroDAC is closing, for the message of a start
        that comes too early."""
        self._write(replace(self._holder, closing=True))

    def release(self) -> None:
        """Give the folder back before the process ends (a tool that is done, a test);
        the app never does: its threads may write until the end."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _write(self, holder: Holder) -> None:
        if self._fd is None:
            return
        try:                         # emptied first: a full disk leaves no text rather
            os.ftruncate(self._fd, 0)    # than the previous holder's
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, json.dumps(asdict(holder)).encode("ascii"))
        except OSError:
            pass


def take(folder: str) -> FolderLock:
    """Lock the data folder for this process, or raise :class:`InUse` at once."""
    from .. import __version__
    path = os.path.join(folder, FILE_NAME)
    me = Holder(pc=_pc_name(), pid=os.getpid(), version=__version__,
                started=time.strftime("%Y-%m-%d %H:%M:%S"))
    try:
        fd, writable = _open(path)
    except OSError as exc:
        return FolderLock(path, None, me, problem=str(exc))
    try:
        ours = _try_lock(fd)
    except OSError as exc:
        os.close(fd)
        return FolderLock(path, None, me, problem=str(exc))
    if not ours:
        # (a file we may not write: the holder, most likely the same user, could not
        # either, and what it says is about some earlier ferroDAC)
        holder = _read_holder(fd) if writable else Holder()
        os.close(fd)
        raise InUse(path, holder)
    lock = FolderLock(path, fd, me)
    lock._write(me)
    return lock


def wait_and_take(folder: str) -> FolderLock:
    """:func:`take`, waiting quietly for a ferroDAC that is on its way out (``WAIT_S``,
    or ``CLOSING_WAIT_S`` when it says it is closing) before raising :class:`InUse`."""
    start = time.monotonic()
    while True:
        waited = time.monotonic() - start
        try:
            lock = take(folder)
        except InUse as exc:
            if waited >= (CLOSING_WAIT_S if exc.holder.closing else WAIT_S):
                raise
        else:
            lock.waited_s = waited
            return lock
        time.sleep(_POLL_S)


def _open(path: str) -> "tuple[int, bool]":
    """The lock file, made if need be: (handle, may it be written)."""
    binary = getattr(os, "O_BINARY", 0)
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT | binary, 0o666), True
    except PermissionError as exc:
        # another account's file (ferroDAC ran once as root, say): it can be locked all
        # the same, else every start from then on would go without the lock
        try:
            return os.open(path, os.O_RDONLY | binary), False
        except OSError:
            raise exc from None


def _pc_name() -> str:
    return socket.gethostname() or ""


def _read_holder(fd: int) -> Holder:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = json.loads(os.read(fd, _MAX_TEXT).decode("utf-8"))
        return Holder(pc=_plain(raw.get("pc")), version=_plain(raw.get("version")),
                      started=_plain(raw.get("started")),
                      pid=raw["pid"] if type(raw.get("pid")) is int else 0,
                      closing=raw.get("closing") is True)
    except (OSError, ValueError, AttributeError, RecursionError):
        return Holder()


def _plain(value) -> str:
    """`value` as a short text for the message: whatever stood in the file."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable()).strip()[:80]


# _try_lock(fd): True, the lock is ours; False, somebody else has it; OSError, there is
# no lock to be had here. Only a clear "somebody has it" may ever be False: it is what
# keeps a user from starting.
if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # LockFile itself, not msvcrt.locking: that one reports "locked by another process"
    # and every kind of "access denied" as the same EACCES
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFile.argtypes = [wintypes.HANDLE] + [wintypes.DWORD] * 4
    _kernel32.LockFile.restype = wintypes.BOOL
    _ERROR_LOCK_VIOLATION = 33

    def _try_lock(fd: int) -> bool:
        if _kernel32.LockFile(msvcrt.get_osfhandle(fd), _LOCK_AT, 0, 1, 0):
            return True
        error = ctypes.get_last_error()
        if error == _ERROR_LOCK_VIOLATION:
            return False
        raise ctypes.WinError(error)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            if exc.errno == errno.EACCES and not _readable(fd):
                return False
            raise

    def _readable(fd: int) -> bool:
        """On a Windows share mounted by Linux flock() says EACCES when another PC has
        the lock, and then nobody else can read the file either (flock(2), "CIFS
        details"). An EACCES with a readable file is a system that forbids locking."""
        try:
            os.pread(fd, 1, 0)
            return True
        except OSError:
            return False
