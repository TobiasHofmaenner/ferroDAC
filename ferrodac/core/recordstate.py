"""What one bench does with the hub records of ONE project: take them in, put them into the
folder, and publish. No Qt, no threads, no clock of its own.

``ProjectRecords`` decides, ``RecordStore`` is the disk below it. One worker job at a time
calls them, nobody else, so nothing in here is shared between threads. What happens elsewhere
is an event; the worker hands the events over in the order they happened and then calls
``work`` once:

    link(up)  heard(rec)  edited()  synced()  backed_up(ok)        cheap
    work() -> Done                                                  merge, replace, publish

The rules, and why it ends:

* An arriving record is merged: the base is the last record this bench had from the hub (the
  note ``applied``), the other side the files as they are.
* A bench publishes when its files say something that record does not say, and only then. A
  bench with nothing of its own has exactly the content of the record after a merge, so it
  has no reason to answer.
* A publish always has the version of the note + 1, and there is one at a time. So the hub
  takes it only if nobody was faster, and never over something this bench has not seen. The
  answer is the record itself, which the hub sends to everybody, also to its author.
* Before a file is replaced, everything that will be done is written down (the note
  ``taking``, the journal). After a crash it is carried on, so a merge is there completely or
  not at all. Git has a journal of its own, and never do both begin at once.
* A layout that is gone is deleted only if ferroDAC has noted that somebody deleted it
  (``gitnotes``). Else it is missing here, and the hub keeps it.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from . import gitnotes
from . import recordmerge as merging
from .errors import report
from .projectgit import ProjectRepo, _atomic_write, _on_disk
from .projectlock import LockTimeout, project_lock
from .projects import _safe
from .recordmerge import FOLLOWERS, PROJECT, SOURCES, VERSION, documents, is_layout
from .sharedstate import Side, classify, conflicts, dump, merge_file
from .sharedstate.text import read
from .wirecheck import contained

log = logging.getLogger("ferrodac")

#: what stands for a file that this PC cannot show: it says nothing (recordmerge), so it is
#: neither an edit nor a deletion
UNKNOWN = b""


class NoBackup(Exception):
    """Both sides changed something, and the folder has no backup yet."""


class Closed(Exception):
    """The project was removed while a job was running (``RecordStore.closed``)."""


# --- the disk ----------------------------------------------------------------------------

@dataclass
class Put:
    """What ``RecordStore.put`` could not simply do. ``moved``: {file: what it holds now}, it
    was changed since the merge read it. ``held``: {file: why}, it cannot be replaced at the
    moment. ``absent``: this PC cannot have a file of that name at all."""
    moved: dict = field(default_factory=dict)
    held: dict = field(default_factory=dict)
    absent: list = field(default_factory=list)


class RecordStore:
    """The folder of one hub project, and the notes beside it: ``<folder>.<kind>``, never in
    the folder, so never in its files or its history. All of it raises OSError when the disk
    refuses, and LockTimeout when somebody else has the folder for too long; then nothing
    was done, or the journal knows the rest.

        applied   {version, at, record, app}: the last record as received. 1.4.3 to 1.4.6
                  read and write it too, without ``app``
        offline   {base, at}: the user edited something the hub has not got. As 1.4.x has it
        base      what the base of the next merge has other than that record, and the
                  layouts that are ``absent``
        sent      the record of our last publish, until it is answered
        taking    the journal of a merge that is being put into the folder
        mine      changes of ours that are watched, and
        gone      what went away, and
        asked     which values without a name, in the open questions of the files, were typed
                  on this PC: (file, field, ``Claim.key``). All three are only there for the
                  user to look up
    """

    PATIENCE = 0.5                          # s to wait for the lock of the folder

    def __init__(self, folder: str):
        self.folder = os.path.abspath(folder)
        self._lock = project_lock(self.folder)
        #: set when the project is removed. Nothing is replaced any more; a journal stays,
        #: and is carried on should the hub list the project again
        self.closed = False

    def usable(self) -> bool:
        """Whether records can be merged into this folder at all: it is a git clone with a
        project in it, and there is a readable note of the last record."""
        return ProjectRepo(self.folder).is_repo() and \
            os.path.isfile(os.path.join(self.folder, PROJECT)) and \
            self.note("applied") is not None

    def backed_up(self) -> bool:
        return not ProjectRepo(self.folder).backup_due()

    # -- the files -------------------------------------------------------------------------
    @contextmanager
    def _alone(self, why: str) -> Iterator[None]:
        with self._lock.hold(why, timeout=self.PATIENCE):
            if self.closed:
                raise Closed
            if not os.path.isfile(os.path.join(self.folder, PROJECT)):
                # Wiped, or on a drive that is away. Read as it is, it would say that every
                # layout was deleted, and the next publish would tell everybody.
                raise FileNotFoundError(errno.ENOENT, "there is no project here", self.folder)
            yield

    def read(self) -> dict:
        """All typed files of the folder. Alone in it: never half of a git merge."""
        with self._alone("reading the project for a hub record"):
            files = ((rel, self._content(rel)) for rel in self._names())
            return {rel: raw for rel, raw in files if raw is not None}

    def _names(self) -> list:
        """The typed files there can be, layouts as they are spelled on the disk. One whose
        name the app would not write is left out: it has never been in a record either."""
        try:
            found = os.listdir(os.path.join(self.folder, "layouts"))
        except FileNotFoundError:           # git keeps no empty folder
            found = []
        return [*_FIXED, *filter(_is_ours, (f"layouts/{n}" for n in found))]

    def layouts(self) -> set:
        """The names of the layouts that are here."""
        with self._alone("looking which layouts there are"):
            return set(filter(is_layout, self._names()))

    def can_have(self, rel: str) -> bool:
        """Whether this PC can have a file of that name. It is not here; only trying tells."""
        if rel in self.put({rel: (None, UNKNOWN)}).absent:
            return False
        self.put({rel: (UNKNOWN, None)})
        return True

    def _content(self, rel: str) -> "bytes | None":
        """The bytes of a file, None when there is none. A link out of the folder (git can
        bring one) and a folder of that name are UNKNOWN: what they lead to is not the
        project's, and must not get into a record."""
        path = os.path.join(self.folder, rel)
        if not os.path.lexists(path):
            return None
        if not os.path.isfile(path) or contained(self.folder, rel) is None:
            return UNKNOWN
        with open(path, "rb") as fh:
            return fh.read()

    def put(self, changes: dict) -> Put:
        """``{file: (was, new)}``, None for no file: each file that still holds ``was`` gets
        ``new``. What takes time, writing the new files to the disk, is done before the lock
        is taken; with it there is only comparing and renaming, a few milliseconds."""
        _only_ours(changes)
        # Not beside the files: a name can be too long for that. And in a folder of its own:
        # two threads can be at this at once.
        ours, mine = self._own_dir(), f"taking-{os.getpid()}-"
        for left in os.listdir(ours):       # by an app that is not running any more
            if left.startswith("taking") and not left.startswith(mine):
                shutil.rmtree(os.path.join(ours, left), ignore_errors=True)
        ready = tempfile.mkdtemp(prefix=mine, dir=ours)
        try:
            new_file = {}
            for n, (rel, (_was, new)) in enumerate(sorted(changes.items())):
                if new is not None:
                    new_file[rel] = os.path.join(ready, str(n))
                    with open(new_file[rel], "wb") as fh:
                        fh.write(new)
                    _on_disk(new_file[rel])
            with self._alone("putting a hub record into the project"):
                got = self._replace(changes, new_file)
            for parent in {"", *map(os.path.dirname, changes)}:
                _names_on_disk(os.path.join(self.folder, parent))
            return got
        finally:
            shutil.rmtree(ready, ignore_errors=True)

    def _replace(self, changes: dict, new_file: dict) -> Put:
        got, there = Put(), set(self._names())
        # Deletions first: where "main" and "Main" are one file, a layout can only be
        # renamed from one to the other that way. project.json last: 1.4.x goes by the
        # version in it.
        for rel in sorted(changes, key=lambda r: (
                r == PROJECT, not is_layout(r), changes[r][1] is not None, r)):
            was, new = changes[rel]
            path = os.path.join(self.folder, rel)
            try:
                now = self._content(rel) if rel in there else None
                if now == new:
                    continue
                if now is None and was == UNKNOWN:
                    now = was               # not here so far; now it may be possible
                if now != was:
                    got.moved[rel] = now
                    continue
                parent = os.path.dirname(rel)
                os.makedirs(os.path.join(self.folder, parent), exist_ok=True)
                if parent and contained(self.folder, parent) is None:
                    raise OSError(errno.ELOOP, "its folder is a link out of the project")
                if rel not in there and os.path.lexists(path):
                    # a file system that does not tell "main" from "Main", and the other
                    # one is there: as its content this would be lost at once
                    other = next((r for r in got.held if r.lower() == rel.lower()), None)
                    if other is None:
                        got.absent.append(rel)
                    else:                   # it is on its way out
                        got.held[rel] = got.held[other]
                elif new is None:
                    if was != UNKNOWN:      # (``can_have`` has only tried the name)
                        self.mark([rel])
                    os.remove(path)
                else:
                    os.replace(new_file[rel], path)
            except OSError as exc:
                if rel not in there and new is not None and exc.errno in _NO_SUCH_NAME:
                    got.absent.append(rel)
                else:                       # Windows: another program has it open
                    got.held[rel] = _in_use(rel) if isinstance(exc, PermissionError) \
                        else f"{rel}: {exc.strerror or exc}"
        return got

    def marks(self) -> "set | None":
        """The files that ferroDAC has deleted, whoever wanted it: the user, a record, git.
        None: no version that notes it has been at work in this folder yet."""
        return gitnotes.marks(self.folder)

    def mark(self, files: Iterable) -> None:
        gitnotes.deleted(self.folder, *files)

    def _own_dir(self, name: str = "") -> str:
        """A folder of ours in ``.git``, which git leaves alone (``ProjectRepo.back_up`` has
        its state there too)."""
        if not ProjectRepo(self.folder).is_repo():
            raise FileNotFoundError(errno.ENOENT, "not a git repository", self.folder)
        path = os.path.join(self.folder, ".git", "ferrodac", name)
        os.makedirs(path, exist_ok=True)
        return path

    def keep(self, rel: str, data: bytes) -> str:
        """Bytes of a file that cannot be read, before they are replaced; the path they are
        kept at. The same bytes again: the same file."""
        name, ext = os.path.splitext(rel.replace("/", "-"))
        folder = self._own_dir("aside")
        path = os.path.join(folder, f"{name[:40]}-{hashlib.sha256(data).hexdigest()[:8]}{ext}")
        if not os.path.exists(path):
            _atomic_write(path, data)
        for _ in range(3):                  # it, and the folders up to .git: they may be new
            _names_on_disk(folder)
            folder = os.path.dirname(folder)
        return path

    # -- the notes ---------------------------------------------------------------------------
    def _path(self, kind: str) -> str:
        return f"{self.folder}.{kind}"

    def note(self, kind: str) -> Any:
        """A note; None when there is none, or none that can be used (that is logged)."""
        try:
            with open(self._path(kind), "rb") as fh:
                raw = fh.read()             # (an OSError here may pass: it goes on)
        except FileNotFoundError:
            return None
        try:
            return _SHAPES[kind](json.loads(raw))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            report(log, "hub project note read", key=self._path(kind))
            # there was an edit, only its time is lost
            return {} if kind == "offline" else None

    def begin(self, job: dict) -> None:
        """Writes the note ``taking`` of a merge that is about to go into the folder. While
        git is putting one in (gitput.py) it raises LockTimeout: what one deletes the other
        could bring back. Git looks for this note in the same way, before it writes its own:
        whoever is second finds the first, as looking and writing are one hold of the lock."""
        path = self._path("taking")
        ready = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(ready, "xb") as fh:
                fh.write(_json(job))
            _on_disk(ready)                 # (what takes time is done without the lock)
            with self._alone("beginning with a hub record"):
                if gitnotes.at_work(gitnotes.path(self.folder, "merge.json")):
                    raise LockTimeout(self.folder, "putting in what git brought")
                os.replace(ready, path)
        finally:
            with suppress(OSError):
                os.remove(ready)            # (gone after the rename)
        _names_on_disk(os.path.dirname(self.folder))

    def write(self, kind: str, data: Any) -> None:
        _atomic_write(self._path(kind), _json(data))
        if kind in _IN_ORDER:
            _names_on_disk(os.path.dirname(self.folder))

    def drop(self, kind: str) -> None:
        try:
            os.remove(self._path(kind))
        except FileNotFoundError:
            return
        if kind in _IN_ORDER:
            _names_on_disk(os.path.dirname(self.folder))


#: The notes whose order counts: when ``write`` or ``drop`` returns, no power cut undoes it.
#: The journal must be there before the first file is replaced, and go after the record it
#: brought is noted; that one never without its base; and a publish is noted before the hub
#: can have it.
_IN_ORDER = ("base", "applied", "sent", "taking")

_FIXED = (PROJECT, SOURCES, *FOLLOWERS)


def _is_ours(rel: str) -> bool:
    """Whether records and this module have to do with a file. The names of layouts go
    through ``_safe``, whoever made them up, so none leads out of the folder."""
    return rel in _FIXED or is_layout(rel) and _safe(rel[8:-5]) == rel[8:-5]


def _only_ours(files: Iterable[str]) -> None:
    strange = [rel for rel in files if not _is_ours(rel)]
    if strange:
        raise ValueError(f"not a file of a record: {strange}")


#: errors that say: a file of that name cannot be here, today or tomorrow. (Windows calls a
#: path that is too long "not found".)
_NO_SUCH_NAME = {errno.ENAMETOOLONG, errno.EINVAL, errno.EILSEQ, errno.ENOENT}


def _in_use(name: str) -> str:
    return f"{name} is open in another program, or write-protected"


def reason(exc: Exception) -> str:
    """What a user is told of an error that stops a project's records. (The log has the
    error itself.)"""
    if isinstance(exc, LockTimeout):
        return f"another job is at work in the project ({exc.why})"
    if isinstance(exc, PermissionError) and exc.filename:
        return _in_use(os.path.basename(exc.filename))
    return getattr(exc, "strerror", None) or str(exc)


def _names_on_disk(folder: str) -> None:
    """What was renamed or removed in ``folder`` is so after a power cut, too. (Windows
    cannot flush a folder; its file system keeps the order by itself.)"""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except FileNotFoundError:
        return                              # the last layout was deleted, and its folder
    try:
        os.fsync(fd)
    except OSError as exc:                  # some network drives cannot, either
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


# The bytes of a file as JSON text: readable, and exact for any bytes.
def _json(data: Any) -> bytes:
    return json.dumps(data, default=_as_text).encode()


def _as_text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _as_bytes(text: "str | None") -> "bytes | None":
    return None if text is None else text.encode("utf-8", "surrogateescape")


# What a note has to look like: one that somebody edited, or that a disk error has damaged, is
# no note. Each raises one of the errors ``note`` catches.
def _record(rec: Any) -> dict:
    for key, kind in (("layouts", dict), ("sources", list), ("windows", list)):
        if not isinstance(rec.get(key) or kind(), kind):
            raise TypeError(f"{key} of a record is not a {kind.__name__}")
    if not all(isinstance(t, str) for t in (rec.get("layouts") or {}).values()):
        raise TypeError("a layout of a record is not text")
    return {**rec, "version": int(rec["version"])} if rec else {}


def _files(files: dict) -> dict:
    return {rel: _as_bytes(text) for rel, text in files.items()}


def _journal(n: dict) -> dict:
    _only_ours(n["files"])
    return {"was": list(n["was"]), "record": _record(n["record"]), "base": _files(n["base"]),
            "files": {rel: [_as_bytes(was), _as_bytes(new)]
                      for rel, (was, new) in n["files"].items()},
            "renamed": dict(n["renamed"]), "changed": list(n["changed"]),
            "absent": list(n["absent"])}


_SHAPES: dict[str, Callable[[Any], Any]] = {
    # (version 0 with an empty record: created or shared here, and no hub has answered yet)
    "applied": lambda n: {**n, "record": _record(
        {**n["record"], "version": int(n["version"])} if n["record"] else {})},
    "sent": _record,
    "offline": lambda n: {"base": int(n.get("base") or 0), "at": float(n.get("at") or 0) or None},
    "base": lambda n: {**n, "files": _files(n["files"]), "absent": list(n["absent"])},
    "taking": _journal,
    "mine": lambda n: [[rel, tuple(path), new, was, at] for rel, path, new, was, at in n],
    "gone": lambda n: [[rel, dict(entry), at] for rel, entry, at in n],
    "asked": lambda n: [[str(rel), str(where), str(key)] for rel, where, key in n],
}


# --- the state machine ---------------------------------------------------------------------

@dataclass
class Done:
    """What ``work`` did, and what it wants now."""
    send: "dict | None" = None              # hand this record to the hub link
    again: "float | None" = None            # call ``work`` at this time, if nothing happens
    backup: bool = False                    # make the backup, then call ``backed_up``
    why: str = ""                           # what it waits for, when it cannot go on
    version: int = 0                        # the record that was taken in; 0: none
    changed: list = field(default_factory=list)     # files that hold something else now
    asked: list = field(default_factory=list)       # (file, entry) open in the result
    aside: list = field(default_factory=list)       # (file, where its bytes are now, why)
    absent: list = field(default_factory=list)      # layouts this PC cannot have, by name
    gone: list = field(default_factory=list)        # (file, entry) nobody here has answered
    undone: list = field(default_factory=list)      # (file, path, ours, now): put back by it
    in_question: list = field(default_factory=list)     # (file, path) of such, now or earlier,
    #                                                 that somebody is asked about instead
    renamed: dict = field(default_factory=dict)     # {file: {space: {old id: new id}}}
    went_back: bool = False                 # the hub is back at an older state


class ProjectRecords:
    """See the module. ``me``: who works here, on which bench (a ``Side`` without a time).
    ``now``: a clock that only runs forward, for the waits, ``wall``: the PC's, for the
    stamps a person sees (it may be wrong, and jump). ``rng``: a ``random.Random``.

    The store must be ``usable``. An OSError or a LockTimeout from the constructor: the disk
    refuses, or the folder is taken at the moment; try again later."""

    ANSWER = (1.0, 3.0)                     # s before news that are no edit go up. Else all
    #                                         benches answer the same record at the same time
    LONGEST = 300.0                         # s, for every wait that doubles
    WAIT = 30.0                             # s for the hub's answer to a publish
    RETRY = (1.0, 5.0, 30.0)                # s until the disk is tried again
    ROUNDS = 5                              # merges of a file that changes all the time
    REMEMBER = 20                           # records, for a hub that went back and for git
    MINE, GONE = 300, 50                    # rows in the notes of that name

    def __init__(self, store: Any, me: Side, now: Callable[[], float], rng: Any,
                 wall: Callable[[], float]):
        self.store, self.me, self.now, self.rng, self.wall = store, me, now, rng, wall
        got = store.note("applied")
        self.note: dict = {"version": 0, **got["record"]}
        docs = documents(self.note)
        self.base = docs                    # what the next merge starts from
        #: Layouts the hub has and this folder has not, though nobody deleted them: this PC
        #: cannot have the name, or somebody else took the file away
        self.absent: frozenset = frozenset()
        base = store.note("base")
        if base and _name(self.note) in base["for"]:
            self.base = {r: v for r, v in {**docs, **base["files"]}.items() if v is not None}
            self.absent = frozenset(base["absent"])
        self.sent: "dict | None" = store.note("sent")   # our last publish, unanswered
        if self.sent and self.sent["version"] <= self.note["version"]:
            self._drop_sent()               # it was answered on the way of 1.4.x
        offline = store.note("offline")
        self.own = offline is not None      # the user edited something the hub has not got
        self.own_at = (offline or {}).get("at")
        if first := "app" not in got:
            self._first_start()
        if not docs and self.sent:          # Made or shared here, and no hub has answered:
            self.base = documents(self.sent)        # what it has can only come from this
        self.taking: "dict | None" = store.note("taking")
        #: The last records this PC has heard of, also those that were overtaken before they
        #: went in: ``[(version, when the hub made it, documents)]``, oldest first. Git's
        #: merge reads it on another thread: the list is only ever replaced as a whole.
        self.known: list = []
        self._know(self.note)
        if self.taking and _name(self.note) == self.taking["was"]:
            self._know(self.taking["record"])
        # -- in memory only
        self.up = self.listed = False       # the hub has sent the project on this link
        self.new: "dict | None" = None      # its newest record, not taken in yet
        self.due: "float | None" = None     # when to look whether to publish
        self.waiting: "float | None" = None     # until when, for the answer to our publish
        self.own_sent = False               # the own edit is in the record on its way
        self.answers = 0                    # publishes since the last own edit
        self.deaf = 0                       # publishes in a row that nobody answered
        self.tried = 0                      # times in a row that the disk refused
        self.no_backup: "float | None" = None   # it failed: not before this time again
        self.older = [(self.note["version"], docs)]     # the last records, oldest first
        #: layouts that are left out of our publish on its way
        self.deleted = self._layouts().difference(documents(self.sent)) if self.sent else set()
        self.put_back = False               # to be tried with the next work: the absent ones
        self.look = True                    # whether the questions in the files are others now
        if self.taking is None:             # (else half of a merge is in the folder)
            self._look_for_layouts(first)

    def _first_start(self) -> None:
        """The last record was taken in by the way of 1.4.x, which notes less. It counts
        project.json up with a publish, and that is all: a higher version there than in the
        note means the hub has our publish, or not."""
        if self.sent is None and not self.own:
            files = self.store.read()
            v = (read(files[PROJECT])[0] or {}).get("version")
            if isinstance(v, int) and v > self.note["version"]:
                self.sent = merging.record_of(files, self.note, v, _iso(self.wall()))
                self.store.write("sent", self.sent)

    def _look_for_layouts(self, first: bool) -> None:
        """At the start: which layouts are gone though nobody deleted them. It is noted before
        the next edit, which would make a deletion of it. (``first``: 1.4.x says nothing about
        one that it could not write, so there an edit proves nothing.)"""
        here = self.store.layouts()
        gone = self._vanished(here)
        if first:
            gone |= {r for r in self._layouts() - here - gone if not self.store.can_have(r)}
        deleted = self._layouts() - here - gone - self.absent
        if self.own and deleted and self.store.marks() is None:
            # an older version has noted that there was an edit, not which: it may be this one
            self.store.mark(deleted)
        if not gone <= self.absent:
            log.warning("project %s: not in the folder, and not deleted: %s", self.store.folder,
                        ", ".join(sorted(gone)))
            self._noted(self.note, self.base, self.absent | gone)

    def _layouts(self) -> set:
        """The files of the layouts that the hub's last record has."""
        return {f"layouts/{_safe(name)}.json" for name in self.note.get("layouts") or ()}

    def _vanished(self, here: Iterable) -> set:
        """Layouts of the hub's record that are not among ``here`` and that nobody deleted. A
        virus scanner took one away, or somebody has tidied up the folder. Everybody would lose
        them if that went up. (Without any marks yet: nobody did if no edit of ours is unsent.)"""
        gone, marks = self._layouts().difference(here, self.deleted), self.store.marks()
        return (set() if self.own else gone) if marks is None else gone - marks

    @property
    def busy(self) -> bool:
        """A merge is half in the folder: no git sync now."""
        return self.taking is not None

    def unsent(self) -> bool:
        """Whether there is something here that the hub's last record does not have. It reads
        the folder: unlike ``work`` it raises what the store raises."""
        return self.own or bool(merging.news(self._said(), self.note))

    # -- events --------------------------------------------------------------------------------
    def link(self, up: bool) -> None:
        """The connection to the hub is there, or gone."""
        self.up, self.listed, self.waiting = up, False, None

    def edited(self) -> None:
        """The user changed something a record carries."""
        self.own, self.own_sent, self.own_at = True, False, self.wall()
        self.answers, self.due = 0, self.now()
        self.look = True                    # (it may have been the answer to a question)
        self._try(self.store.write, "offline", {"base": self.note["version"], "at": self.own_at})

    def synced(self) -> None:
        """A git sync changed something that a record carries. (What it deleted is marked.)"""
        self.look = True
        if self.due is None:
            self.due = self._soon()

    def closed(self, questions: Iterable) -> None:
        """A git sync brought files without these questions (``recordmerge.unanswered``)."""
        self._note_gone(questions)

    def heard(self, rec: dict) -> None:
        """A record from the hub: every one, in the order of the link."""
        if not self.listed:                 # the first on this link: look whether the files
            self.due = self._soon()         # say more, whatever is noted about an edit
            self.put_back = True
        self.listed, self.deaf = True, 0
        self._know(rec)
        sent = self.sent
        if sent and rec["version"] == sent["version"] and (
                _name(rec) == _name(sent)
                # (the hub's stamp is another one after a restart)
                or not merging.news(documents(rec), sent, own=True)):
            self.waiting = None
            noted = self._try(self._accepted, rec)
            self.due = self._soon()
            if noted:
                self.new = None
                return
        elif sent and rec["version"] >= sent["version"]:
            self.waiting = None             # somebody was faster
        self.new = rec

    def closing(self, taken: int) -> None:
        """The app closes. The hub has answered that it has our publish of version ``taken``,
        and its record has not come back. Without this the next start could not tell whether
        the hub has had it, and would ask about a value that somebody changed knowing ours."""
        if self.taking is None and self.sent and \
                self.note["version"] < self.sent["version"] == taken:
            self._try(self._accepted, self.sent)

    def _know(self, rec: dict) -> None:
        """(A hub that was restored starts again with smaller numbers: what was above goes.)"""
        if rec["version"] > 0:
            last = self.known[-1][2] if self.known else {}
            self.known = [*(k for k in self.known if k[0] < rec["version"]), (
                rec["version"], merging.hub_side(rec).at or 0.0, _shared(documents(rec), last)
            )][-self.REMEMBER:]

    def backed_up(self, ok: bool) -> None:
        """The backup that ``Done.backup`` asked for is there, or could not be made."""
        self.no_backup = None if ok else self.now() + self.LONGEST

    def _accepted(self, rec: dict) -> None:
        """Our publish, back from the hub: from now on that is what the hub says."""
        docs = documents(rec)
        self._watch(documents(self.note), docs)
        self._noted(rec, docs, self.absent)
        self._drop_sent()
        if self.own and self.own_sent:      # and nothing was edited since
            self._nothing_own()

    # -- work ----------------------------------------------------------------------------------
    def work(self) -> Done:
        """The only call that takes time: at most one record in, then at most one out."""
        done = Done()
        try:
            if self.taking is not None:
                self._put_in(done)
            if self.own:
                self._count_ahead()
            if self.look:
                self._note_asked(self._read())
                self.look = False
            if self.new is not None:
                self._take_in(done)
            if self.put_back and self.absent:
                self._put_back(done)
            self._publish(done)
        except Closed:
            return Done()
        except NoBackup:
            done.why = "there is no backup of the project yet"
            done.backup = self.no_backup is None or self.now() >= self.no_backup
            done.again = None if done.backup else self.no_backup
        except LockTimeout as exc:
            log.info("hub record: %s", exc)
            done.why, done.again = reason(exc), self.now() + self.RETRY[0]
        except OSError as exc:
            report(log, "hub record", key=self.store.folder)
            done.why = reason(exc)
            done.again = self.now() + self.RETRY[min(self.tried, len(self.RETRY) - 1)]
            self.tried += 1
        else:
            self.tried = 0
        return done

    def _read(self) -> dict:
        return {**dict.fromkeys(self.absent, UNKNOWN), **self.store.read()}

    def _said(self) -> dict:
        """The files as they go up."""
        files = self._read()
        return {**dict.fromkeys(self._vanished(files), UNKNOWN), **files}

    # -- a record is taken in --------------------------------------------------------------------
    def _take_in(self, done: Done) -> None:
        rec: Any = self.new
        docs, last = documents(rec), self.note["version"]
        base, newer = self.base, rec["version"] > last
        # (the deployed hub sends the address of a new repository at the same version)
        same = not newer and not merging.news(
            docs, {**self.note, "git_remote": _remote(rec)}, own=True)
        if same and (rec["version"] < last or _remote(rec) == _remote(self.note)):
            self._noted(rec, base, self.absent)     # sent again, or as it was before
            self._sent_until(rec)
            self.new = None
            return
        if not (newer or same):
            # The hub was restored from a backup: this record does not come after ours. The
            # base is the one it was made from: of those before it the closest, else the
            # record itself (then everything that differs here counts as ours).
            done.went_back = True
            old = [d for v, d in reversed(self.older) if v < rec["version"]
                   or v == rec["version"] and not merging.differences(d, docs)]    # that one
            base = min(old, key=lambda d: len(merging.differences(d, docs))) if old else docs
            self._drop_sent()
        files = self._read()
        said = documents(merging.record_of(files, self.note, 0))
        ours = self.own or bool(merging.differences(said, base))
        if ours and not merging.news(files, rec, own=True):
            got, base = merging.Merge(dict(files)), docs    # both came to the same
        else:
            if ours and not self.store.backed_up():
                raise NoBackup
            got = merging.take_in(files, base, rec, self._side(self.own_at), self._maybe(rec))
            base = merging.next_base(base, docs, got.files)
        meta = read(got.files[PROJECT])[0] or {}
        got.files[PROJECT] = dump(classify(PROJECT), {
            **meta, "version": rec["version"] + int(self.own)})
        done.aside = self._keep_aside(got.aside)
        done.asked, done.gone = got.asked, merging.unanswered(files, got.files, docs)
        self._note_gone(done.gone)
        self._note_asked(got.files, self._maybe(rec))   # (before ``_undone`` forgets them)
        if not done.went_back:
            done.undone = self._undone(docs, got.files)
        self._ask_instead(got.files, done)
        job = {"was": _name(self.note), "record": rec, "renamed": got.renamed,
               "base": _apart(base, docs), "changed": [], "absent": [],
               "files": {r: [files.get(r), got.files.get(r)]
                         for r in sorted(files.keys() | got.files.keys())
                         if files.get(r) != got.files.get(r)}}
        self.store.begin(job)
        self.taking = job
        self._put_in(done)

    def _maybe(self, rec: dict) -> "dict | None":
        """Our last publish, when the hub may have taken it before ``rec``."""
        between = self.sent and self.note["version"] < self.sent["version"] <= rec["version"]
        return self.sent if between else None

    def _side(self, at: "float | None") -> Side:
        return replace(self.me, at=at or self.wall(), version=VERSION)

    def _put_in(self, done: Done) -> None:
        """Carry out what the journal says: after a merge, and after a crash.

        A file that no longer holds what the merge was made from was changed meanwhile: by
        an edit, or a git merge. That change is merged with what the merge made of the file,
        and its base is what the merge was made from.

        While another program holds a file open, the journal goes on for that file alone. The
        others are done, and if they stayed in it, what the user deletes from one of them now
        would come back with the next try."""
        job: Any = self.taking
        rec = job["record"]
        if _name(self.note) not in (job["was"], _name(rec)):
            self._drop_taking()             # a 1.4.x has taken records in meanwhile
            return
        for _ in range(self.ROUNDS):
            got = self.store.put(job["files"])
            if not got.moved:
                break
            files = dict(job["files"])
            for rel, now in got.moved.items():
                was, new = files[rel]
                m = merge_file(rel, was, now, new, (self._side(None), merging.hub_side(rec)))
                done.aside += self._keep_aside((rel, a.data, a.why) for a in m.aside)
                files[rel] = [now, m.data if m.merged else now]
            job = self._journal({**job, "files": files})    # before anything goes over it
        else:
            raise OSError(errno.EBUSY, "the project is being changed all the time",
                          self.store.folder)
        if got.held:
            if got.held.keys() != job["files"].keys():
                self._journal({
                    **job, "files": {r: job["files"][r] for r in got.held},
                    "changed": sorted({*job["changed"], *job["files"]}),
                    "absent": sorted({*job["absent"], *got.absent})})
            raise OSError(errno.EBUSY, "; ".join(got.held.values()))
        docs = documents(rec)
        done.absent = sorted({*job["absent"], *got.absent})
        # one that is not mentioned in this merge is still where it was, as far as it exists
        still = {r for r in self.absent if r in docs and r not in job["files"]}
        base = {**docs, **job["base"]}
        self._noted(rec, {r: v for r, v in base.items() if v is not None},
                    still.union(done.absent))
        self._sent_until(rec)
        self._drop_taking()
        done.version, done.renamed = rec["version"], job["renamed"]
        done.changed = sorted({*job["changed"], *job["files"]}.difference(done.absent))
        if self.new is not None and self.new["version"] == rec["version"]:
            self.new = None
        self.due = self._soon()

    def _put_back(self, done: Done) -> None:
        """The hub has just said that it still has them: the layouts that are missing here are
        written again. Once per link: a name that this PC cannot have stays absent. (It needs
        no journal: what a crash leaves out is still noted as absent.)"""
        docs = documents(self.note)
        got = self.store.put({r: (None, docs[r]) for r in self.absent & docs.keys()})
        if got.held:
            raise OSError(errno.EBUSY, "; ".join(got.held.values()))
        self.put_back = False
        done.absent = sorted({*done.absent, *got.absent})
        back = self.absent.difference(got.absent)
        if back:
            self._noted(self.note, self.base, got.absent)
            done.version = self.note["version"]
            done.changed = sorted(back.union(done.changed))

    def _journal(self, job: dict) -> dict:
        self.store.write("taking", job)
        self.taking = job
        return job

    def _keep_aside(self, rows: Iterable) -> list:
        return [(rel, self.store.keep(rel, data), why) for rel, data, why in rows if data]

    def _count_ahead(self) -> None:
        """While an own edit is unsent, project.json is one version ahead of the note, as a
        1.4.x leaves it. Only that one reads it: after a rollback it publishes the edit,
        which it would otherwise replace with the next record."""
        raw = self.store.read()[PROJECT]
        doc, ahead = read(raw)[0], self.note["version"] + 1
        if doc is not None and doc.get("version") != ahead:
            # (moved or held: at the next call)
            self.store.put({PROJECT: [raw, dump(classify(PROJECT), {**doc, "version": ahead})]})

    # -- publishing --------------------------------------------------------------------------------
    def _soon(self) -> float:
        many = 0 if self.own else min(self.answers, 12)
        return self.now() + min(self.LONGEST, self.rng.uniform(*self.ANSWER) * 2.0 ** many)

    def _publish(self, done: Done) -> None:
        now = self.now()
        if self.waiting is not None and now >= self.waiting:
            self.waiting = None
            self.deaf += 1
            self.due = now + min(self.LONGEST, 2.0 ** self.deaf)
        if not (self.up and self.listed):
            return                          # the hub has not said yet what it has
        if self.waiting is not None or self.due is None or now < self.due:
            done.again = self.due if self.waiting is None else self.waiting
            return
        files = self._said()
        if not merging.news(files, self.note, self.own):
            if self.own:
                self._nothing_own()
            self.due, self.answers = None, 0
            return
        sent = merging.record_of(files, self.note, self.note["version"] + 1, _iso(self.wall()))
        self.store.write("sent", sent)      # before anybody can have it
        self.sent, self.own_sent, self.due = sent, self.own, None
        self.waiting = now + self.WAIT
        self.answers += 1
        done.send, done.again = sent, self.waiting

    # -- notes ---------------------------------------------------------------------------------------
    def _noted(self, rec: dict, base: dict, absent: Iterable) -> None:
        """``rec`` is the last record of the hub from now on, ``base`` what the next merge
        starts from."""
        docs, last = documents(rec), self.older[-1][1]
        apart, absent = _apart(base, docs), frozenset(absent)
        if apart or absent:                 # First, and for both: a power cut now must not
            self.store.write("base", {      # leave a record without its base.
                "for": [_name(self.note), _name(rec)], "files": apart, "absent": sorted(absent)})
        if self.note is not rec:
            self.store.write("applied", {"version": rec["version"], "at": self.wall(),
                                         "record": rec, "app": VERSION})
        self.note, self.base, self.absent = rec, dict(base), absent
        self.deleted &= docs.keys()
        self.older = [*((v, d) for v, d in self.older if v < rec["version"]),
                      (rec["version"], _shared(docs, last))][-self.REMEMBER - 1:]
        if not (apart or absent):
            self.store.drop("base")

    def _sent_until(self, rec: dict) -> None:
        """What became of our last publish is known, once a record of its version is noted."""
        if self.sent and rec["version"] >= self.sent["version"]:
            self._drop_sent()

    def _drop_sent(self) -> None:
        self.store.drop("sent")
        self.sent = None

    def _drop_taking(self) -> None:
        self.store.drop("taking")
        self.taking = None

    def _nothing_own(self) -> None:
        self.store.drop("offline")
        self.own = False

    def _try(self, fn: Callable, *args: Any) -> bool:
        """For a note that the work can do without: a full disk must not stop an event."""
        try:
            fn(*args)
            return True
        except OSError:
            report(log, "hub project note save", key=self.store.folder)
            return False

    # What went away, for the user to look up. The bench never changes a value because of
    # these, so they cannot start an exchange.
    def _watch(self, before: dict, after: dict) -> None:
        """Our publish is what the hub says: remember what we changed with it, and what was
        there before."""
        mine = {(row[0], row[1]): row for row in self.store.note("mine") or ()}
        for (rel, path), (_old, new) in merging.changes(before, after).items():
            was = [*mine.pop((rel, path), (0, 0, 0, []))[3],
                   *(merging.value(d, rel, path) for _v, d in self.older)]
            mine[rel, path] = [rel, path, new, [v for v in dict.fromkeys(was) if v != new][
                -self.REMEMBER:], self.wall()]
        self._try(self.store.write, "mine", list(mine.values())[-self.MINE:])

    def _undone(self, docs: dict, files: dict) -> list:
        """What of that a record has put back."""
        mine = self.store.note("mine") or []
        left, undone = merging.taken_back(mine, docs, files)
        self._note_gone((rel, {"field": list(path), "here": ours, "now": now})
                        for rel, path, ours, now in undone)
        if len(left) != len(mine):
            self._try(self.store.write, "mine", left)
        return undone

    def _note_asked(self, files: dict, maybe: "dict | None" = None) -> None:
        """Which values of the open questions in ``files`` are ours, though they carry no name:
        a hub record does not say who made it. It has to be looked up while it is known what
        was typed here, and kept until the question is closed. ``maybe``: a publish of ours
        that the hub may have taken without our hearing of it."""
        had = self.store.note("asked") or []
        typed = [*([rel, tuple(e["field"]), e.get("here")] for rel, e, _ in
                   self.store.note("gone") or () if isinstance(e.get("field"), list)),
                 *(self.store.note("mine") or ()),          # (of two, the later counts)
                 *([rel, path, new] for (rel, path), (_, new) in (
                     merging.changes(documents(self.note), documents(maybe)) if maybe else {}).items())]
        now = []
        for rel, entry in merging.open_questions(files):
            mark = next(iter(conflicts.read({conflicts.KEY: [entry]}).values()))
            nameless = {c.key for c in mark.claims.values() if not (c.by or c.bench)}
            ours = nameless & {key for r, where, key in had if (r, where) == (rel, mark.path)}
            if nameless - ours:
                ours.update(merging.typed_here(rel, files[rel], entry, typed))
            now += [[rel, mark.path, key] for key in sorted(ours)]
        if now != had:
            self._try(self.store.write, "asked", now)

    def _ask_instead(self, files: dict, done: Done) -> None:
        """A record has put something of ours back, and the next one brings it as a question: whose
        PC had not seen ours has merged it now. It stands there then, with our value in it, and
        whoever answers decides about it. So it is not gone, and will not be."""
        kept = self.store.note("gone") or []
        rows = [(rel, tuple(e["field"]), (e.get("here"), e.get("now")))
                for rel, e, _at in kept if isinstance(e.get("field"), list)]
        if not rows:
            return
        noted = {(rel, where) for rel, where, _key in self.store.note("asked") or ()}
        ours = [(rel, entry) for rel, entry in merging.open_questions(files)
                if (rel, entry["field"]) in noted
                or any(v.get("bench") == self.me.bench for v in entry["values"])]
        done.in_question = [(rel, path) for rel, path, pair in rows if any(
            where == rel and merging.is_about(rel, files[rel], entry, path, pair)
            for where, entry in ours)]
        if done.in_question:
            asked = {*done.in_question}
            done.undone = [u for u in done.undone if (u[0], tuple(u[1])) not in asked]
            self._try(self.store.write, "gone", [
                row for row in kept if not isinstance(row[1].get("field"), list)
                or (row[0], tuple(row[1]["field"])) not in asked])

    def _note_gone(self, entries: Iterable) -> None:
        kept = self.store.note("gone") or []
        new = [[rel, entry, self.wall()] for rel, entry in entries
               if not any(row[:2] == [rel, entry] for row in kept)]
        if new:
            self._try(self.store.write, "gone", [*kept, *new][-self.GONE:])


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _name(rec: dict) -> list:
    """What tells two records of a project apart: a hub restored from a backup counts the
    same versions again."""
    return [rec["version"], rec.get("modified", "")]


def _remote(rec: dict) -> str:
    return rec.get("git_remote") or ""


def _shared(docs: dict, last: dict) -> dict:
    """``docs``; what is the same in ``last`` is in memory once. (Most layouts are.)"""
    return {r: last[r] if last.get(r) == v else v for r, v in docs.items()}


def _apart(base: dict, docs: dict) -> dict:
    return {r: base.get(r) for r in sorted(base.keys() | docs.keys())
            if base.get(r) != docs.get(r)}
