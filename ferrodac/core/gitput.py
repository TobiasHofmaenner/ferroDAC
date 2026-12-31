"""Puts a finished merge into the project folder.

``gitmerge`` has computed the merge of two commits and stored it as a commit that no branch
points to yet. Here its files go into the folder, where the user and the hub's records go on
writing meanwhile, and where the PC can lose its power at any moment. In this order:

    1  the new files, complete, in .git/ferrodac/merge/       nothing has happened yet
    2  the journal, .git/ferrodac/merge.json                  from here on it will be finished
    3  with the folder's lock, file by file: does it still
       hold what the merge was made from? Then a rename       each file is old or new
    4  behind.json: the files that could not go in
    5  git's index
    6  the branch, if nobody else has moved it
    7  the journal goes

Each step is on the disk before the next one begins. There is no way back, only forward:
``finish`` does 3 to 7 again, whatever of it is done already.

No single file stops a merge. One that another program has open, or whose name this PC cannot
have, is noted in step 4 and goes in later (``late``); until then a commit takes it as the
branch has it (``ProjectRepo.commit``).

The user interface waits for the folder's lock. So it is never held while git works or a large
file is read, and not for long at a time.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import NamedTuple

from . import gitmerge, gitnotes
from .projectgit import _atomic_write, _on_disk
from .projectlock import project_lock
from .recordmerge import PROJECT, VERSION
from .recordstate import _names_on_disk
from .sharedstate import Side, classify, merge_file, to_switch_off
from .sharedstate.files import DOCUMENT, REGENERABLE, TYPED
from .wirecheck import contained

log = logging.getLogger("ferrodac")

LARGE = 4 << 20                 # bytes; a larger file is only compared, and not with the lock held
HOLD = 0.02                     # s with the lock, for files that are not the project's own
PAUSE = 0.003                   # … and without it, or a waiting user interface does not get it
HELD = (0.1, 0.3, 0.6)          # s between the tries for a file that is held (virus scanners)
ROUNDS = 8                      # tries for a file that is written again and again
QUIET = 0.2                     # s: a file that was written less than this ago may be half written
FILTERS = 3600.0                # s for git where it runs filters: git-lfs may fetch large files
FLUSHES = 32                    # files flushed at the same time (one by one: 4 ms and more each)
KEEP_FREE = 16 << 20            # bytes left on the disk
GIVE_UP = 3600.0                # s; a merge that cannot be finished for so long is dropped
_WHY = "putting in what git brought"
PROCEDURES = "procedures/instances.json"
_ZERO_MODE, _SUBMODULE, _LINK, _RUN = "000000", "160000", "120000", "100755"


class Busy(OSError):
    """Somebody else is at work on this folder with git, or a hub record is going in. If the
    journal is there already, the rest of the merge is still to be done. Try again in a
    moment."""


class Changed(Exception):
    """One of the project's own files was edited after the merge was computed. Nothing has
    happened: commit the edit, and compute the merge anew. (Merging the edit with the result
    is worse: there a chart can have another number already.)"""


@dataclass
class Report:
    """What has happened. ``head`` and ``commit``: from where to where the branch went."""
    head: str
    commit: str
    pulled: list = field(default_factory=list)      # files that changed here, deleted ones too
    behind: dict = field(default_factory=dict)      # {file: why it is not in yet}
    merged_again: list = field(default_factory=list)    # were edited while the merge was made
    copies: list = field(default_factory=list)      # [(file, its copy in conflicts/)] of those
    aside: list = field(default_factory=list)       # (file, bytes, why) of a broken file
    missing: list = field(default_factory=list)     # were gone, by nobody's wish: back again
    switch_off: list = field(default_factory=list)  # procedures that were on here, now off


#: Instead of a digest: it is not what the merge was made from; it is a folder; it is large,
#: and not known at the moment.
CHANGED, FOLDER, UNREAD = "?", "a folder", "not read"


class File(NamedTuple):
    """One file of a merge, as the journal has it. ``was``: what it held when the merge was
    ready, ``new``: what it is to hold, as digests (None: no file). ``before``: the (mode, id)
    in git that the merge was made from, ``after``: the one it has made of it."""
    was: "str | None"
    new: "str | None"
    before: "tuple | None"
    after: "tuple | None"


@dataclass
class _Job:
    """A merge that is going into the folder: the journal."""
    head: str
    commit: str
    branch: str                 # the branch that is to move
    at: float                   # when it began
    files: dict = field(default_factory=dict)       # {file: File}
    no: dict = field(default_factory=dict)          # {file: (kind, why)}, see behind.json
    submodules: dict = field(default_factory=dict)  # {path: whether it is still there}
    merged_again: list = field(default_factory=list)
    copies: list = field(default_factory=list)
    missing: list = field(default_factory=list)     # see Report, both
    switch_off: list = field(default_factory=list)
    format: int = 1

    @classmethod
    def read(cls, raw: bytes) -> "_Job":
        job = cls(**json.loads(raw))
        if job.format != 1:
            raise ValueError("the journal of another version")
        job.files = {rel: File(was, new, before and tuple(before), after and tuple(after))
                     for rel, (was, new, before, after) in job.files.items()}
        return job

    def written(self) -> bytes:
        return json.dumps(asdict(self)).encode()


@dataclass
class _Round:
    """The files that did not simply go in."""
    held: dict = field(default_factory=dict)        # {file: why}: another program has it open
    moved: list = field(default_factory=list)       # written since the merge was computed
    lost: list = field(default_factory=list)        # the new file is not in merge/ any more
    far: list = field(default_factory=list)         # its folder is on another disk


class GitPut:
    #: for the tests: called with the name of each step, before it
    probe: "Callable[[str], None]" = staticmethod(lambda step: None)

    def __init__(self, git: "gitmerge.Git", folder: str, me: "Side | None" = None,
                 switches: "Callable[[str, list, bool], list] | None" = None):
        """``me``: who edits here, for an edit that is merged with the result. ``switches``: the
        switches of the procedures (``ProjectRepo.switches``)."""
        self.git, self.folder = git, os.path.abspath(folder)
        self.me, self.switches = me or Side(version=VERSION), switches
        self.ready = gitnotes.path(folder, "merge")
        self.journal = gitnotes.path(folder, "merge.json")
        self.lock = project_lock(self.folder)
        self._respelt: "set[str]" = set()       # (``_other_spelling``)
        self._there = Names(self.folder)        # looked up anew in each hold of the lock
        self._near: dict = {}           # {file: the new one, beside its place} (``_bring_near``)

    # -- the whole --------------------------------------------------------------------------
    def put(self, plan: "gitmerge.Plan", insist: bool = False) -> Report:
        """The files of ``plan`` go into the folder, and the branch moves to its commit. Raises
        ``Changed`` when one of the project's own files was edited meanwhile. ``insist``: then
        the edit is merged with the result, for somebody who edits without a pause.

        An error before the journal is there leaves nothing behind."""
        if self._head() != plan.head:
            raise Busy(errno.EBUSY, "somebody has just made a commit in this folder with git")
        job = _Job(plan.head, plan.commit, _branch(self.folder), time.time())
        files = {}
        for rel, (before, after) in plan.changed.items():
            if _SUBMODULE in {e[0] for e in (before, after) if e}:
                job.submodules[rel] = after is not None     # its files are another repository's
            else:
                files[rel] = before, after
        late = self._late(plan.commit)
        files.update(late)
        job.missing = [r for r, n in gitnotes.behind(self.folder).items()
                       if r in late and n["kind"] == "missing" and late[r][1]]
        for rel, (_before, after) in files.items():
            if not can_have(rel):
                if after:
                    job.no[rel] = "name", f"{rel}: this PC cannot have a file of that name"
                files[rel] = None, after        # (nor does it have one to delete)
        self._respelt = self._other_spelling(files, plan.head, plan.commit)
        new = {r: after for r, (_b, after) in files.items() if after and r not in job.no}
        job.switch_off = self._to_switch_off(plan.head, *files.get(PROCEDURES, (None, None)))
        self.probe("ready")
        try:
            shutil.rmtree(self.ready, ignore_errors=True)
            os.makedirs(self.ready, exist_ok=True)
            _names_on_disk(os.path.join(self.folder, ".git"))
            self._room(new)
            self._write_new(new, plan.commit)
            now = self._look({r: was for r, (was, _new) in files.items() if r not in job.no})
            for rel, (before, after) in files.items():
                if rel in job.no:
                    job.files[rel] = File(None, "", None, after)
                    continue
                as_it_was = now[rel].id == (before and before[1])
                job.files[rel] = File(now[rel].digest if as_it_was else CHANGED,
                                      self._digest(self._new(rel)) if after else None, before, after)
            own = set() if insist else {r for r in files.keys() - late.keys() - job.no.keys()
                                        if classify(r).name == TYPED}
            if any(job.files[r].was == CHANGED and now[r].digest != UNREAD for r in own):
                raise Changed
            _names_on_disk(self.ready)
            self.probe("journal")
            self._begin(job)
        except BaseException:
            shutil.rmtree(self.ready, ignore_errors=True)       # (a full disk would stay full)
            raise
        self.probe("journal written")
        return self._carry_out(job, now, own)

    def _to_switch_off(self, head: str, before: "tuple | None", after: "tuple | None") -> list:
        """The procedures that are switched on on this PC, and that this makes other ones.
        (``before`` is None also when the list was missing here: the user knows what was in it.)"""
        if self.switches is None or after is None:
            return []
        before = before or self.git.tree(head).get(PROCEDURES)
        ids = to_switch_off(*(self.git.blob(e[1]) if e else None for e in (before, after)))
        return self.switches(self.folder, ids, False) if ids else []

    def _late(self, commit: str) -> dict:
        """The files that have not gone in so far: what the folder has is older than the branch."""
        notes = gitnotes.behind(self.folder)
        if not notes:
            return {}
        tree, there = self.git.tree(commit), Names(self.folder)
        return {rel: (n["has"] and tuple(n["has"]), tree.get(rel)) for rel, n in notes.items()
                if not (n["kind"] == "missing" and there.has(rel)               # (put back by hand)
                        and not _is_folder(self._path(rel)))}

    def late(self) -> "Report | None":
        """The files that could not go in so far, if one of them can now. None: nothing to do."""
        behind = gitnotes.behind(self.folder)
        there = Names(self.folder, self._other_spelling(behind, "HEAD"))
        if not any(self._can_go(rel, n["kind"], there) for rel, n in behind.items()):
            return None
        head = self._head()
        return self.put(gitmerge.Plan(head, head, head)) if head else None

    def _can_go(self, rel: str, kind: str, there: "Names") -> bool:
        path = self._path(rel)
        if kind == "name":              # only a new version of it is tried again
            return False
        if kind == "twin":
            return not os.path.lexists(path) or there.has(rel)
        if kind == "folder":
            return there.of(rel.rpartition("/")[0]) is not None and not _is_folder(path)
        try:
            if os.path.lexists(path):   # (Windows refuses that while somebody has it open)
                os.replace(path, path)
            return True
        except OSError:
            return False

    def finish(self) -> "Report | None":
        """Goes on with a merge that is in the folder only in part. None: there is none, or it
        is not ours to finish any more, because somebody has made a commit or changed the branch
        meanwhile, or because it is gone from git. Then the next sync merges anew, and what is in
        already is no difference there."""
        try:
            with open(self.journal, "rb") as fh:
                job = _Job.read(fh.read())
        except FileNotFoundError:
            shutil.rmtree(self.ready, ignore_errors=True)
            return None
        except PermissionError as exc:
            raise Busy(errno.EBUSY, "the journal of the merge is open in another program") from exc
        except (OSError, ValueError, TypeError, AttributeError):
            job = None
        if gitnotes.at_work(f"{self.folder}.taking"):
            raise Busy(errno.EBUSY, "a change from the hub is still going in")
        if job is None or not self._still_ours(job):
            log.info("%s: a merge that was half in the folder is done anew", self.folder)
            self._drop()
            return None
        try:
            os.makedirs(self.ready, exist_ok=True)
            self._respelt = self._other_spelling(job.files, job.head, job.commit)
            return self._carry_out(job, {})
        except Busy:
            raise
        except Exception:
            if abs(time.time() - job.at) > GIVE_UP:     # nothing can be committed while it is there
                self._drop()
            raise

    def _still_ours(self, job: _Job) -> bool:
        if _branch(self.folder) != job.branch:
            return False
        ref = os.path.join(self.folder, ".git", *job.branch.split("/"))
        if job.head and job.branch and _is_damaged(ref):
            _atomic_write(ref, job.head.encode() + b"\n")   # the power went; git before 2.36
        if self._head() not in (job.head, job.commit):
            return False
        self.git.cmd("cat-file", "-e", job.commit + "^{tree}", check=False)
        return not self.git.last.returncode

    def _carry_out(self, job: _Job, now: dict, own: "Iterable[str]" = ()) -> Report:
        """Steps 3 to 7. ``now``: what ``_look`` has found."""
        out = Report(job.head, job.commit, switch_off=job.switch_off)
        todo, waits, rounds = job.files.keys() - job.no.keys(), list(HELD), ROUNDS
        while True:
            got = self._replace(job, todo, now, own)
            now, own = {}, ()
            for rel in got.far:
                if why := self._bring_near(rel):
                    got.held[rel] = why
            todo = {*got.held, *got.moved, *got.lost, *got.far}
            if (got.moved or got.lost or got.far) and rounds:
                rounds -= 1
                if got.lost:
                    self._write_new({r: job.files[r].after for r in got.lost}, job.commit)
                if got.moved:
                    todo |= self._once_more(job, got.moved, out)
                todo -= job.no.keys()
            elif got.held and waits:
                time.sleep(waits.pop(0))
            else:
                break
        for rel in todo:
            job.no[rel] = "held", got.held.get(rel, f"{rel}: it is being written all the time")
        for folder in _all_folders(job.files):
            _names_on_disk(os.path.join(self.folder, folder))
        for rel, stays in job.submodules.items():   # its folder, empty, as git does it: without
            with suppress(OSError):                 # one it would count as deleted
                (os.makedirs if stays else os.rmdir)(self._path(rel))
        self.probe("behind")
        write_behind(self.folder, {
            rel: {"has": f.before, "kind": kind, "why": why} for rel, (kind, why) in job.no.items()
            if (f := job.files[rel]).before != f.after})    # (all others are in: no note any more)
        self.probe("index")
        if job.commit != job.head:
            self._git_or_busy("read-tree", "-m", "-i", job.commit, config=ANY_NAME)
        self.probe("branch")
        if self._head() != job.commit:
            self._git_or_busy("update-ref", "-m", "ferroDAC: merged", "HEAD", job.commit,
                              job.head or "0" * len(job.commit))
        flush_refs(self.folder)
        self.probe("done")
        self._drop()
        self.probe("clean")
        out.behind = {rel: why for rel, (_kind, why) in job.no.items()}
        out.pulled = sorted(job.files.keys() - job.no.keys())
        out.merged_again, out.copies = job.merged_again, job.copies
        out.missing = [rel for rel in job.missing if rel not in job.no]
        return out

    def _head(self) -> str:
        return self.git.line("rev-parse", "-q", "--verify", "HEAD", check=False)

    def _git_or_busy(self, *args, **kw) -> None:
        self.git.cmd(*args, check=False, **kw)
        if self.git.last.returncode:
            said = self.git.last.stderr.decode(errors="replace").strip()
            raise Busy(errno.EBUSY, "another git program is working in this folder"
                       if ".lock" in said and "File exists" in said else said[:300])

    # -- the new files ------------------------------------------------------------------------
    def _path(self, rel: str) -> str:
        return os.path.join(self.folder, *rel.split("/"))

    def _new(self, rel: str) -> str:
        """Where the new ``rel`` waits, by a name that any disk can have."""
        return os.path.join(self.ready, _sha(rel.encode("utf-8", "surrogateescape"))[:20])

    def _room(self, files: dict) -> None:
        """Raises unless all of them fit on the disk."""
        need = sum(self.git.size(sha) for _mode, sha in files.values()) + KEEP_FREE
        if shutil.disk_usage(self.ready).free < need:
            raise OSError(errno.ENOSPC, "there is not enough room on the disk of the project")

    def _write_new(self, files: dict, commit: str) -> None:
        """``{file: (mode, id)}`` as they are to be in the folder of this PC, with its line ends
        and filters. git takes the attributes for that from the merge itself, not from the
        folder, as it works in an empty one: a file can arrive together with its attribute."""
        if not files:
            return
        there = os.path.join(self.ready, "tree")
        os.makedirs(there, exist_ok=True)
        env = {"GIT_DIR": os.path.join(self.folder, ".git"), "GIT_WORK_TREE": there,
               "GIT_INDEX_FILE": os.path.join(self.ready, "index")}
        self.git.cmd("read-tree", commit, env=env, config=ANY_NAME)
        rows = self.git.text("checkout-index", "--temp", "-z", "--stdin", env=env,
                             config=ANY_NAME, timeout=FILTERS, data=b"".join(
                                 r.encode("utf-8", "surrogateescape") + b"\0" for r in files))
        made = {rel: os.path.join(there, name) for name, _tab, rel in
                (row.partition("\t") for row in rows.split("\0") if row)}
        if made.keys() != files.keys():
            raise RuntimeError("git did not write all files: "
                               + self.git.last.stderr.decode(errors="replace").strip()[-300:])
        links = any(mode == _LINK for mode, _id in files.values()) and self.git.line(
            "config", "--type=bool", "core.symlinks", check=False) != "false"
        mode = self._usual_mode()
        flush = []
        for rel, path in made.items():
            new = self._new(rel)
            if files[rel][0] == _LINK and links:
                with open(path, "rb") as fh:
                    to = os.fsdecode(fh.read())
                self._remove(new)
                os.symlink(to, new, os.path.isdir(os.path.join(os.path.dirname(self._path(rel)), to)))
                continue
            self._set_mode(path, _may_run(mode, files[rel][0] == _RUN))
            os.replace(path, new)
            flush.append(new)
        with ThreadPoolExecutor(FLUSHES) as pool:
            list(pool.map(_on_disk, flush))
        shutil.rmtree(there, ignore_errors=True)

    def _usual_mode(self) -> int:
        """What this user's new files may be used for (git makes its temporary ones private)."""
        probe = os.path.join(self.ready, "mode")
        with open(probe, "wb"):
            pass
        return stat.S_IMODE(os.stat(probe).st_mode)

    @staticmethod
    def _set_mode(path: str, mode: int) -> None:
        if os.name == "posix" and stat.S_IMODE(os.stat(path).st_mode) != mode:
            with suppress(PermissionError):         # (a disk that has no such modes)
                os.chmod(path, mode)

    @staticmethod
    def _remove(path: str) -> None:
        with suppress(FileNotFoundError):
            os.remove(path)

    def _bring_near(self, rel: str) -> str:
        """Another disk is mounted at the file's folder, so the new file cannot simply be renamed
        into it: a copy beside its place can. (git ignores ``*.tmp``.) "" or why that failed."""
        new = self._new(rel)
        near = os.path.join(os.path.dirname(self._path(rel)), os.path.basename(new) + ".tmp")
        try:
            self._remove(near)
            shutil.copy2(new, near, follow_symlinks=False)
            if not os.path.islink(near):
                _on_disk(near)
        except OSError as exc:
            with suppress(OSError):
                self._remove(near)
            return f"{rel}: {exc.strerror or exc}"
        self._near[rel] = near
        return ""

    # -- what is in the folder ------------------------------------------------------------------
    def _list_anew(self) -> None:
        self._there = Names(self.folder, self._respelt)

    def _other_spelling(self, rels: "Iterable[str]", *commits: str) -> set:
        """Those of the files that somebody has renamed from "notes.md" to "Notes.md" in the file
        manager, on a PC where both are the same file. git goes on with the old name there, and
        so does the merge. But where git knows the new name as well, that is another file."""
        there = Names(self.folder)
        new = {r: name for r in rels if not there.has(r) and os.path.lexists(self._path(r))
               and (name := there.other_spelling(r))}
        known = {r for commit in commits for r in self.git.tree(commit)} if new else ()
        return {r for r, name in new.items() if name not in known}

    class _Found(NamedTuple):
        digest: "str | None"
        stamp: "tuple | None"           # from before it was read
        id: "str | None"                # what git would call it; None also when that is not known

    def _look(self, made_from: dict) -> dict:
        """{file: _Found}. ``made_from``: {file: the (mode, id) that the merge was made from}."""
        out, ask, there = {}, [], Names(self.folder, self._respelt)
        for rel in made_from:
            path = self._path(rel)
            seen = _stamp(path)
            if seen is None or not there.has(rel):
                out[rel] = self._Found(None, None, None)
            elif os.path.islink(path):
                to = os.fsencode(os.readlink(path))
                out[rel] = self._Found(_sha(to), seen, self.git.line("hash-object", "--stdin", data=to))
            elif os.path.isdir(path):
                out[rel] = self._Found(FOLDER, seen, FOLDER)
            else:
                try:
                    out[rel] = self._Found(self._digest(path), seen, None)
                    ask.append(rel)
                except OSError:             # Windows: another program lets nobody read it
                    out[rel] = self._Found(UNREAD, seen, UNREAD)
        ids = dict(zip(ask, self._ids(ask), strict=True))
        # With core.autocrlf git would give a file another id, although it is just what git has:
        # where that has Windows line ends, git itself leaves them alone. (So no edit is seen in
        # a file that nobody has touched.)
        was = {rel: entry[1] for rel in ask if (entry := made_from[rel]) and entry[1] != ids[rel]}
        ids.update((rel, sha) for rel, sha in zip(
            was, self._ids([*was], "--no-filters"), strict=True) if sha == was[rel])
        for rel, sha in ids.items():
            digest, seen, _id = out[rel]
            path = self._path(rel)
            with suppress(OSError):
                if sha and _stamp(path) == seen and (seen[0] > LARGE or self._digest(path) == digest):
                    out[rel] = self._Found(digest, seen, sha)
                    continue
            out[rel] = self._Found(CHANGED, seen, CHANGED)      # it was written just now
        return out

    def _ids(self, rels: list, *how: str) -> list:
        """The ids that git would give these files. None: it cannot read one."""
        odd = [r for r in rels if "\n" in r or r.startswith('"')]
        if rels and not odd:
            said = self.git.text(
                "hash-object", *how, "--stdin-paths", check=False, timeout=FILTERS,
                config=ANY_NAME,
                data=("\n".join(rels) + "\n").encode("utf-8", "surrogateescape")).split()
            if not self.git.last.returncode:
                return said
        return [self.git.line("hash-object", *how, "--", r, check=False, timeout=FILTERS,
                              config=ANY_NAME) or None for r in rels]

    @staticmethod
    def _digest(path: str) -> str:
        if os.path.islink(path):
            return _sha(os.fsencode(os.readlink(path)))
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()

    # -- replacing ----------------------------------------------------------------------------
    def _replace(self, job: _Job, todo: "Iterable[str]", now: dict, own: "Iterable[str]") -> _Round:
        """Each file of ``todo`` that still holds what it held gets what the merge made of it. If
        one of ``own`` does not, nothing happens at all (``Changed``).

        The project's own files go in together, in one hold of the lock: that is a few. The
        others in portions: a first sync can bring thousands."""
        out, seen = _Round(), {r: (f.stamp, f.digest) for r, f in now.items()}
        files = {r: job.files[r] for r in todo}
        for rel in files:
            st = _stamp(self._path(rel))
            if st and st[0] > LARGE and seen.get(rel, (None,))[0] != st:
                with suppress(OSError):
                    seen[rel] = st, self._digest(self._path(rel))
        same = Counter(map(fold, files))
        # What is deleted goes first: a new file may need its place, or the place of its folder.
        # And project.json last of the project's own: 1.4.x goes by the version in it.
        order = sorted(files, key=lambda r: (r == PROJECT, files[r].new is not None, r))
        typed = [r for r in order if classify(r).name == TYPED]
        rest = [r for r in order if classify(r).name != TYPED]
        edited = False
        while typed or rest:
            with self.lock.hold(_WHY):
                self._list_anew()
                if edited := any(self._was_edited(r, files[r], seen) for r in typed if r in own):
                    break
                while typed:
                    rel = typed.pop(0)
                    self._one(job, rel, seen, same[fold(rel)] > 1, out)
                end = None              # (the first one lists its folder, which can be a large one)
                while rest and (end is None or time.monotonic() < end):
                    rel = rest.pop(0)
                    self._one(job, rel, seen, same[fold(rel)] > 1, out)
                    end = end or time.monotonic() + HOLD
            if rest:
                time.sleep(PAUSE)
        if edited:
            self._drop()
            raise Changed
        return out

    def _was_edited(self, rel: str, file: File, seen: dict) -> bool:
        try:
            return self._now(rel, seen) not in (file.was, file.new)
        except OSError:
            return False                # (nobody can read it at the moment: held)

    def _now(self, rel: str, seen: dict) -> "str | None":
        """What the file holds. A large one is not read for that: ``seen`` has what was found in
        it shortly before, {file: (stamp, digest)}."""
        path = self._path(rel)
        if not self._there.has(rel):
            return None
        if _is_folder(path):
            return FOLDER
        st = _stamp(path)
        if st is None or st[0] <= LARGE:
            return self._digest(path)
        if rel in seen and seen[rel][0] == st:
            return seen[rel][1]
        with open(path, "rb"):          # (raises if another program lets nobody read it)
            return UNREAD

    def _one(self, job: _Job, rel: str, seen: dict, twin: bool, out: _Round) -> None:
        file = job.files[rel]
        self.probe(f"file {rel}")
        path, new = self._path(rel), self._new(rel)
        folder = rel.rpartition("/")[0]
        try:
            if self._there.of(folder) is None:
                if file.new is not None:
                    job.no[rel] = "folder", f"{rel}: something else is in the place of its folder"
                return
            now, ready = self._now(rel, seen), os.path.lexists(new)
            if now == file.new or now == FOLDER and file.new is None:
                if now and file.before and file.after and file.before[0] != file.after[0] \
                        and not os.path.islink(path):       # only whether it may be run has changed
                    self._set_mode(path, _may_run(stat.S_IMODE(os.stat(path).st_mode),
                                                  file.after[0] == _RUN))
            elif now != file.was:
                if ready or file.new is None:
                    out.moved.append(rel)
                # (else it went in before the app was closed, and was edited since)
            elif file.new is None:
                if classify(rel).name == TYPED:
                    gitnotes.deleted(self.folder, rel)
                _although_read_only(path, lambda: os.remove(path))
                self._there.gone(rel)
                self._remove_empty(folder)
            elif now is None and os.path.lexists(path):
                if fold(rel) in map(fold, out.held):
                    out.held[rel] = f"{rel}: it waits for the other name"
                else:
                    job.no[rel] = "twin", f"{rel}: this PC takes another file for the same name"
            elif not ready:
                out.lost.append(rel)
            else:
                if rel == PROCEDURES and job.switch_off and self.switches is not None:
                    self.switches(self.folder, job.switch_off, True)
                self._move_in(rel, twin)
        except PermissionError:
            out.held[rel] = f"{rel} is open in another program"
        except OSError as exc:
            if exc.errno == errno.EXDEV and rel not in self._near:
                out.far.append(rel)
            elif file.new is not None and _no_such_name(exc, path):
                job.no[rel] = "name", f"{rel}: this PC cannot have a file of that name"
            else:
                out.held[rel] = f"{rel}: {exc.strerror or exc}"

    def _move_in(self, rel: str, twin: bool) -> None:
        path, new = self._path(rel), self._near.get(rel) or self._new(rel)
        if not os.path.isdir(os.path.dirname(path)):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._list_anew()
        _although_read_only(path, lambda: os.replace(new, path))
        if self._near.pop(rel, None):
            self._remove(self._new(rel))
        self._there.new(rel)
        if twin:
            self._list_anew()
            if not self._there.has(rel):    # Linux gives a new "plan.md" on NTFS the name of the
                os.replace(path, new)       # "Plan.md" that was deleted just now, but only once
                os.replace(new, path)
                self._list_anew()

    def _remove_empty(self, folder: str) -> None:
        while folder:
            try:
                os.rmdir(self._path(folder))
            except OSError:
                return
            self._list_anew()
            folder = folder.rpartition("/")[0]

    # -- what was edited while the merge was made ------------------------------------------------
    def _once_more(self, job: _Job, moved: "Iterable[str]", out: Report) -> set:
        """Such an edit is merged with what the merge says of the file. The commit stays what it
        is; the edit is in the next one. The files that came with that: copies."""
        self._wait_for_quiet(moved)
        again = {r: f.after for r in moved if r in job.merged_again and (f := job.files[r]).after}
        self._write_new(again, job.commit)          # (what waits there has the edit before in it)
        for rel in again:
            job.files[rel] = job.files[rel]._replace(new=self._digest(self._new(rel)))
        for near in (self._near.pop(r, None) for r in moved):
            if near:
                self._remove(near)
        more, now = set(), self._look({r: job.files[r].before for r in moved})
        for rel in moved:
            file, (digest, _seen, sha) = job.files[rel], now[rel]
            if digest == FOLDER:
                job.no[rel] = "folder", f"{rel} is a folder here, and a file for the others"
                continue
            if digest in (CHANGED, UNREAD):         # written again just now
                continue
            if sha == (file.before and file.before[1]):
                job.files[rel] = file._replace(was=digest)      # written again, as it was
                continue
            new = digest                            # what is here stays …
            if digest is None:                      # deleted here: what has changed there comes
                new = file.new if (file.before and file.before[1]) != (file.after and file.after[1]) \
                    else None
            elif file.new is not None and file.new != digest \
                    and classify(rel).name != REGENERABLE:      # (a plot: the newest is right)
                got = self._merge_now(rel, file.before, out)
                if got is not None:
                    new = _sha(got)
                    self._write_ready(rel, got)
                else:                               # … and what the merge has goes to conflicts/
                    name = self._copy(rel, file.new)
                    job.files[name] = File(None, file.new, None, None)
                    job.copies.append([rel, name])
                    more.add(name)
            job.files[rel] = file._replace(was=digest, new=new)
            job.merged_again = sorted({*job.merged_again, rel})
        _names_on_disk(self.ready)
        _atomic_write(self.journal, job.written())      # before anything goes over a file
        return more

    def _wait_for_quiet(self, rels: "Iterable[str]") -> None:
        """Until none of the files was written for a moment, but no longer than a second: a
        program that empties a file first and fills it then must not be read in between."""
        for _ in range(20):
            last = max((st[1] / 1e9 for r in rels if (st := _stamp(self._path(r)))), default=0.0)
            if not -1 < time.time() - last < QUIET:
                return
            time.sleep(0.05)

    def _merge_now(self, rel: str, before, out: Report) -> "bytes | None":
        """What is in the folder merged with the merge's version, or None: keep both."""
        kind, path, new = classify(rel).name, self._path(rel), self._new(rel)
        if kind not in (TYPED, DOCUMENT) or rel.startswith(gitmerge.COPIES + "/") \
                or any(os.path.islink(p) or os.path.getsize(p) > LARGE for p in (path, new)) \
                or before and (before[0] == _LINK or self.git.size(before[1]) > LARGE):
            return None
        with open(path, "rb") as fh:
            mine = fh.read()
        with open(new, "rb") as fh:
            theirs = fh.read()
        base = self.git.blob(before[1]) if before else None
        if kind == DOCUMENT:
            return gitmerge.merge_text(self.git, base or b"", mine, theirs, "theirs")
        got = merge_file(rel, base, mine, theirs, (self.me, Side(version=VERSION)))
        out.aside += [(rel, a.data, a.why) for a in got.aside]
        return got.data if got.merged else mine

    def _write_ready(self, rel: str, raw: bytes) -> None:
        new = self._new(rel)
        with open(new + "+", "wb") as fh:
            fh.write(raw)
        self._set_mode(new + "+", stat.S_IMODE(os.stat(new).st_mode))
        _on_disk(new + "+")
        os.replace(new + "+", new)

    def _copy(self, rel: str, digest: str) -> str:
        """The merge's version of ``rel`` as a new file for conflicts/: its name there."""
        name = _copy_name(rel, digest)
        while os.path.lexists(self._path(name)) and self._digest(self._path(name)) != digest:
            name += "~"
        self._remove(self._new(name))
        try:
            os.link(self._new(rel), self._new(name), follow_symlinks=False)
        except (OSError, NotImplementedError):
            shutil.copy2(self._new(rel), self._new(name), follow_symlinks=False)
            if not os.path.islink(self._new(name)):
                _on_disk(self._new(name))
        return name

    # -- the journal ------------------------------------------------------------------------------
    def _begin(self, job: _Job) -> None:
        """Never while a hub record is going in, nor the other way round: each side looks for the
        other's journal and puts its own in place in one hold of the lock. So never do both
        begin, and wait for each other."""
        ready = self.journal + ".new"
        with open(ready, "wb") as fh:
            fh.write(job.written())
        _on_disk(ready)
        with self.lock.hold(_WHY):
            wait = gitnotes.at_work(f"{self.folder}.taking")
            if not wait:
                os.replace(ready, self.journal)
        if wait:
            os.remove(ready)
            raise Busy(errno.EBUSY, "a change from the hub is still going in")
        _names_on_disk(os.path.dirname(self.journal))

    def _drop(self) -> None:
        self._remove(self.journal)
        _names_on_disk(os.path.dirname(self.journal))
        for near in self._near.values():
            with suppress(OSError):
                self._remove(near)
        self._near = {}
        shutil.rmtree(self.ready, ignore_errors=True)


# --- notes and names ---------------------------------------------------------------------------

def write_behind(folder: str, notes: dict) -> None:
    path = gitnotes.path(folder, "behind.json")
    if notes:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write(path, json.dumps(notes).encode())
    elif os.path.exists(path):
        os.remove(path)
    else:
        return
    _names_on_disk(os.path.dirname(path))


#: git refuses names that Windows cannot have, or that lead into ``.git`` there. A colleague's odd
#: name must not stop the merge, so that is switched off, and ``can_have`` looks instead. And
#: git on Windows reads no path of more than 260 characters unless it is told to.
ANY_NAME = {"core.protectNTFS": "false", "core.protectHFS": "false", "core.longpaths": "true"}
#: every spelling of ``.git`` that some file system takes for it: "git~1", ".GIT. ", ".git::$DATA"
_GIT = re.compile(r"(\.git|git~\d+)[ .]*(:.*)?", re.IGNORECASE)
_UNSEEN = dict.fromkeys([*range(0x200c, 0x2010), *range(0x202a, 0x202f), *range(0x206a, 0x2070),
                         0xfeff])
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(f"{p}{n}" for p in ("COM", "LPT") for n in "123456789¹²³")}


def can_have(rel: str, windows: bool = os.name == "nt") -> bool:
    """Whether this PC can have a file of that name, as far as the name tells. One that leads
    into ``.git`` no PC gets: it could set up programs for git to start."""
    parts = rel.split("/")
    if any(_GIT.fullmatch(q.translate(_UNSEEN)) for p in parts for q in p.split("\\")):
        return False
    return not windows or not any(
        p.rstrip(" .") != p or set(p) & set('<>:"\\|?*') or any(c < " " for c in p)
        or p.partition(".")[0].rstrip().upper() in _RESERVED for p in parts)


def _no_such_name(exc: OSError, path: str) -> bool:
    """Whether the error says that this PC cannot have a file of that name. (Windows says "not
    found" of a path that is too long for it.)"""
    return exc.errno in (errno.EINVAL, errno.ENAMETOOLONG, errno.EILSEQ) \
        or os.name == "nt" and exc.errno == errno.ENOENT and len(path) > 240


def in_the_way(folder: str, rel: str) -> bool:
    """Whether something else is where the folder ``rel`` of the project belongs: a file, or a
    link. git does not go through links either."""
    path = folder
    for part in filter(None, rel.split("/")):
        path = os.path.join(path, part)
        if not os.path.lexists(path):
            return False
        if os.path.islink(path) or not os.path.isdir(path):
            return True
    return bool(rel) and contained(folder, rel) is None     # (Windows has more kinds of links)


class Names:
    """What is in the folders of a project, each listed once, when it is asked for. ``respelt``:
    files that are the same one in other upper and lower case letters."""

    def __init__(self, folder: str, respelt: "Iterable[str]" = ()):
        self.folder, self.respelt = folder, respelt
        self._listed: dict = {}

    def of(self, folder: str) -> "set | None":
        """The names in one folder of the project. None: it cannot be one (``in_the_way``)."""
        if folder not in self._listed:
            names: "set | None" = None
            if not in_the_way(self.folder, folder):
                try:
                    names = set(os.listdir(os.path.join(self.folder, *folder.split("/"))))
                except OSError:
                    names = set()
            self._listed[folder] = names
        return self._listed[folder]

    def has(self, rel: str) -> bool:
        """Whether the file is there by its own name. Where "main" and "Main" are the same file,
        both can be opened, but only one is there. And what Windows would find by a name that
        this PC cannot have is another file, with ".git /config" one of git's own."""
        return can_have(rel) and bool(self._called(rel))

    def _called(self, rel: str) -> str:
        """The name by which the file is there, "" when it is not."""
        folder, _s, name = rel.rpartition("/")
        return rel if name in (self.of(folder) or ()) \
            else self.other_spelling(rel) if rel in self.respelt else ""

    def other_spelling(self, rel: str) -> str:
        """The file that is there by this name but for upper and lower case, "" for none."""
        folder, _s, name = rel.rpartition("/")
        return next((f"{folder}/{n}" if folder else n for n in self.of(folder) or ()
                     if n != name and fold(n) == fold(name)), "")

    def new(self, rel: str) -> None:
        folder, _s, name = rel.rpartition("/")
        (self.of(folder) or set()).add(name)

    def gone(self, rel: str) -> None:
        folder, _s, name = self._called(rel).rpartition("/")
        (self.of(folder) or set()).discard(name)


def _is_folder(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _all_folders(files: "Iterable[str]") -> set:
    """The folders of these files, and those above them."""
    out = {""}
    for rel in files:
        while (rel := rel.rpartition("/")[0]) and rel not in out:
            out.add(rel)
    return out


def _although_read_only(path: str, do: "Callable[[], None]") -> None:
    """Windows neither replaces nor deletes a file that is write-protected. git does, and so
    do we: what a person means by it is not to change it by accident."""
    try:
        do()
    except PermissionError:
        try:
            mode = os.lstat(path).st_mode
        except OSError:
            mode = stat.S_IWRITE
        if mode & stat.S_IWRITE or stat.S_ISLNK(mode):
            raise
        os.chmod(path, stat.S_IMODE(mode) | stat.S_IWRITE)
        try:
            do()
        except OSError:
            with suppress(OSError):
                os.chmod(path, stat.S_IMODE(mode))
            raise


def _may_run(mode: int, yes: bool) -> int:
    """Everybody who may read it may run it, or nobody."""
    return mode | (mode & 0o444) >> 2 if yes else mode & ~0o111


def _copy_name(rel: str, digest: str) -> str:
    """As ``gitmerge`` calls its copies; there the bench is named that the version is from, and
    this one is from the merge."""
    return gitmerge.copy_name(rel, f"merged {time.strftime('%Y-%m-%d', time.gmtime())} {digest[:8]}")


def fold(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).casefold()


def _stamp(path: str) -> "tuple | None":
    """(size, time, inode, time of the last change of name or mode), None: no file."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# --- git's own files -----------------------------------------------------------------------------

def _branch(folder: str) -> str:
    """"refs/heads/main", or "" when no branch is checked out."""
    try:
        with open(os.path.join(folder, ".git", "HEAD"), encoding="utf-8") as fh:
            return fh.read().partition("ref: ")[2].strip()
    except (OSError, ValueError):
        return ""


def _is_damaged(ref: str) -> bool:
    """A file with the id of a commit that a power cut has left empty, or full of zeros."""
    try:
        with open(ref, "rb") as fh:
            raw = fh.read(100).strip()
    except OSError:
        return False
    return not raw.startswith(b"ref: ") and not (len(raw) >= 40 and raw.isalnum())


def flush_refs(folder: str) -> None:
    """The index, the branch, and what was fetched of it. (git before 2.36 does not do that.)"""
    git, branch = os.path.join(folder, ".git"), _branch(folder)
    for ref in ("index", branch, branch.replace("refs/heads/", "refs/remotes/origin/")):
        path = os.path.join(git, *ref.split("/"))
        if ref and os.path.isfile(path):
            with suppress(PermissionError):         # (a virus scanner has it open)
                _on_disk(path)
            _names_on_disk(os.path.dirname(path))
    _names_on_disk(git)
