"""Local git history for a project folder (DESIGN §8.2, the "clients are git clients"
foundation).

A project's *bytes* — reports, layouts, docs, exported CSVs, papers — live in its
folder; this versions them with git. Measurements are NOT here (they stay in the Zarr
data plane). Commits happen at BOUNDARIES (a recording saved, a named layout, a manual
checkpoint, settled doc edits), never per keystroke.

Not everything in the folder is versioned: a managed block in the project's .gitignore
(see ensure_ignore) keeps out new video clips (bulk media, also copied into run
bundles), *.tmp leftovers and the per-machine working session (working.json). Clips an
older version already committed stay tracked: the ignore block never untracks them, so
it never makes a pull delete one. A tracked clip superseded by a re-slice is another
matter: the app deletes it from disk, the next commit records that deletion, and
pulling that commit removes the clip on other machines too. Backups walk the folder
and include every clip on disk.

Every commit the app makes (``ProjectRepo.commit``, the merges of ``sync`` and
``pull``) carries two trailers, ``ferroDAC-Version: <version>`` and ``Bench:
ferrodac@<host>`` (``with_trailers``), so the history says which version and which
bench wrote it — viewers and benches that advertise no devices included.

``sync`` and ``pull`` merge what others have published. git only stores and transports: what
becomes of a file that both sides have changed is computed beside the folder
(``core/gitmerge``), and then the result is put in, file by file (``core/gitput``), while the
user and the hub go on writing. DESIGN §8.2, "Two commits become one".

The "backup floor" (DESIGN §8.2): before a release that merges differently merges
anything into a clone, the clone is backed up, once (``ProjectRepo.back_up``: a local tag
plus a verified ``git bundle --all`` in ``<data root>/pre-<BACKUP_RELEASE>/``, and copies
of the two files git does not hold). And every ``sync`` and ``pull`` first removes the
``# ferrodac begin`` … ``# ferrodac end`` block a newer ferroDAC writes into
``.git/info/attributes`` (``drop_attributes_block``), so a bench rolled back to this
version merges as this version again.

A commit never takes a file half read (``_stage``).

What is not in the folder is not always deleted. A commit leaves out the files that the last
merge could not put into the folder yet, and those that are gone though nobody has deleted them
(``core/gitnotes``); the next sync puts them there. And a commit of a hub project says which hub
record is in it (``ferroDAC-Record: 17``), so that a merge can tell which of two states is the
newer one (``core/gitbase``). DESIGN §8.2, "Missing is not deleted" and "The record in a commit".

Everything is defensive: git missing or a failure never raises into the app — a commit
just doesn't happen.
"""
from __future__ import annotations

import errno
import getpass
import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import gitnotes
from .gitbin import GIT_MISSING
from .proc import run_hidden
from .projectlock import project_lock
from .wirecheck import check_remote_url

log = logging.getLogger(__name__)

_FMT = "%H%x1f%an%x1f%at%x1f%s%x1f%b"    # sha, author, unix-time, subject, body (US-separated)
_TRAILER = re.compile(r"(?:ferroDAC-[A-Za-z]+|Bench|Co-authored-by|Signed-off-by): ", re.IGNORECASE)

# .git entries that mean a merge / cherry-pick / revert / rebase is unfinished
_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                "rebase-apply")

# an index.lock this old is a crashed/killed git's leftover, not a live one's
_LOCK_STALE_S = 900

# The git commands of ours that write objects a branch then points to: flushed to the disk
# (gitmerge.safe), or a power cut leaves a branch without its files.
_WRITES = frozenset(("add", "commit", "fetch"))
# … which takes a slow hard disk minutes for thousands of new files
_ADD_TIMEOUT_S = 600

# Windows: paths of more than 260 characters, too. Where Windows lets the app write such a file
# and git cannot see it, git takes it for deleted.
_LONG_PATHS = ("-c", "core.longpaths=true") if os.name == "nt" else ()

_UNRESOLVED = "unresolved merge — resolve it with git first"

# a push origin refused because it moved meanwhile (someone else pushed first)
_REJECTED = re.compile(r"\[rejected\]|non-fast-forward|fetch first|failed to push some refs")
# a fetch of a branch the remote does not have yet (a just-provisioned, empty repo)
_NO_REMOTE_REF = re.compile(r"couldn't find remote ref", re.IGNORECASE)

PUSHES = 6                  # tries to push, when somebody else was faster
EDITED = 4                  # a merge is made anew so often because the user has edited one of the
#                             project's own files meanwhile. Then the edit is merged with it.
# Between the tries to stage files as they are, when somebody writes them just now
_STAGE_PAUSES = (0.01, 0.04, 0.12, 0.3)
# … which are for records, layouts and documents. A file over this many bytes that keeps
# changing is an export or a copy being written into the folder: each try would hash,
# compress and store all of it once more, and the commit would hold a part of it anyway
RESTAGE_MAX = 4 << 20

# git's messages in English, whatever language the PC's git speaks (LC_ALL=C also
# switches LANGUAGE off): the patterns below read them
_ENGLISH = {"LC_ALL": "C"}
# `git add` reading a file that is replaced, cut or removed meanwhile
_READ_RACE = re.compile(
    r"short read while indexing|no such file or directory|unable to stat|mmap failed",
    re.IGNORECASE)

# The automatic sync runs unattended: a credential helper must never open a window
# for it. Git Credential Manager (the helper Git for Windows and the bundled MinGit
# configure) honours GCM_INTERACTIVE; GIT_TERMINAL_PROMPT=0 (in _git) covers git's
# own prompt. A manual push/pull (the History dialog) may still ask.
_UNATTENDED_ENV = {"GCM_INTERACTIVE": "never"}

# The backup before the first merge (DESIGN §8.2, "The backup floor"): the release that
# last changed how a clone is merged. Not ``__version__``: 1.5.1 must not back everything up
# again. A later release that needs a backup of its own changes this one line.
BACKUP_RELEASE = "1.5.0"
# the folder under the data root its bundles go to; also its name in the per-clone
# watermark (``.git/ferrodac/backup.json``, never tracked: git does not version its own
# directory) that says it was taken. 1.4.1 has its own there, ``f1``, and reads it again
# after a rollback: never touched here.
BACKUP_DIR = f"pre-{BACKUP_RELEASE}"
_RESIDUE = f"{BACKUP_DIR} residue"      # … the first attempt's, until one succeeds
# What git does not hold (``_IGNORE_PATTERNS``) and this release changes all the same: the
# session and which procedures are switched on, on this PC. Copies go beside the bundle.
PER_MACHINE = ("working.json", "procedures/local.json")
_STATE_DIR = "ferrodac"
_BACKUP_STATE = "backup.json"
_RESIDUE_KEEP = 2000            # residue paths kept in the watermark (the log has all)

# The per-clone block a newer ferroDAC (R1a, DESIGN §23.8) writes into
# .git/info/attributes between these marker lines; this version removes it.
_ATTR_BEGIN = "# ferrodac begin"
_ATTR_END = "# ferrodac end"
_MIN_BUNDLE_ESTIMATE = 1 << 20     # bytes; the smallest bundle size the free-space check assumes


def bench_id() -> str:
    """``ferrodac@<host>``: this bench, in the agent-id form the hub link uses
    (``ui/hubclient.py``)."""
    host = re.sub(r"\s+", " ", socket.gethostname() or "").strip()
    return f"ferrodac@{host}"


def _this_bench() -> str:
    """This bench as the merge knows it, by the ``Bench:`` line of its commits."""
    return bench_id().partition("@")[2]


def trailers() -> str:
    """The trailer block every app commit ends with: the ferroDAC version that
    wrote it and the bench (``bench_id``)."""
    from .. import __version__
    from .recordmerge import VERSION
    from .sharedstate.merge3 import numbers
    version = re.sub(r"\s+", "", str(__version__))
    if numbers(version) < numbers(VERSION):     # a checkout: "1.4.6-12-gabc12". For a merge it
        version = f"{VERSION}+{version}"        # counts what this code writes
    return f"ferroDAC-Version: {version}\nBench: {bench_id()}"


def _trailers_and(record: str) -> str:
    return trailers() + (f"\n{record}" if record else "")


def with_trailers(message: str, record: str = "") -> str:
    """``message`` with the trailer block (``trailers``) appended as its own last
    paragraph — written into the message itself, not via ``git commit --trailer``,
    which older git (Linux distributions) lacks. ``git interpret-trailers`` and
    ``%(trailers)`` read them back. ``record``: one more line of the block, which hub
    record is in the commit (``ProjectRepo.record_line``)."""
    body = (message or "").rstrip() or "checkpoint"
    return f"{body}\n\n{_trailers_and(record)}"


def without_attributes_block(data: bytes):
    """``data`` (a ``.git/info/attributes``) without the ferroDAC blocks: every
    line from a ``# ferrodac begin`` line through the next ``# ferrodac end`` line,
    both included. Every other byte is kept as it was (line endings, a missing
    final newline). A begin line with no end after it is not a block and stays,
    with everything below it. Returns the new bytes, or None when there was no
    block."""
    lines = data.splitlines(keepends=True)
    out: list = []
    changed = False
    i = 0
    while i < len(lines):
        if lines[i].strip() == _ATTR_BEGIN.encode():
            end = next((j for j in range(i + 1, len(lines))
                        if lines[j].strip() == _ATTR_END.encode()), None)
            if end is not None:
                i = end + 1
                changed = True
                continue
        out.append(lines[i])
        i += 1
    return b"".join(out) if changed else None


def _atomic_write(path: str, data: bytes) -> None:
    """``data`` to ``path`` through a unique sibling and one rename. On the disk before the
    rename: a PC that loses power right after would otherwise come back with an empty file
    under the old name, and backup.json holds what 1.4.1 noted as well."""
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _on_disk(path: str) -> None:
    """Not only in the system's cache: the PC may crash the next moment."""
    with open(path, "rb+") as fh:           # (Windows flushes only what may be written)
        os.fsync(fh.fileno())


def _listdir(folder: str) -> list:
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _pc_started() -> float:
    """When this PC was started, 0.0 when that cannot be told. (Windows with its "fast startup"
    counts on over a shutdown. So this can be too early, which only means that a lock file
    stays, and never too late.)"""
    try:
        import psutil                   # (the hub has none, and never asks)
        return float(psutil.boot_time())
    except Exception as exc:            # noqa: BLE001 — a system it does not know
        log.warning("cannot tell when this PC was started: %s", exc)
        return 0.0


def _documents(note: "dict | None") -> dict:
    """The files that the hub record of a note speaks of."""
    from .recordmerge import documents
    return documents(note["record"]) if note else {}


def _complaints(said) -> list:
    """The lines of git's output that say what is wrong ("fatal:", "error:"); without one,
    all of its lines. ``said`` may be None."""
    lines = [ln.strip() for ln in str(said or "").splitlines() if ln.strip()]
    return [ln for ln in lines if ln.startswith(("fatal:", "error:"))] or lines


def _free_bytes(path: str) -> int:
    """Free bytes on the filesystem holding ``path`` (which exists)."""
    return shutil.disk_usage(path).free


def _fmt_bytes(n: float) -> str:
    n = float(n or 0)
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} kB"


def _norm_rel(relpath: str) -> str:
    rel = relpath.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def record_file(relpath: str) -> bool:
    """``project.json``, ``sources.json`` and the named layouts
    (``layouts/<name>.json``): the files a hub project's record re-materialises
    (LWW by version) — whichever copy a merge keeps, the record rewrites it."""
    rel = _norm_rel(relpath)
    if rel in ("project.json", "sources.json"):
        return True
    return rel.startswith("layouts/") and rel.endswith(".json") and rel.count("/") == 1


def outrun(said: str) -> bool:
    """Whether a push failed with these words because origin has commits that are not here."""
    return bool(_REJECTED.search(said))


def hub_owned(relpath: str) -> bool:
    """The record files (``record_file``) and the documents. Like ``keep_ours`` only for who
    imports it: up to 1.4.6 it said whose version of a file stays when both sides had changed
    it. Today that depends on what is in the file (``core/gitmerge``)."""
    return record_file(relpath) or _norm_rel(relpath).endswith(".md")


def keep_ours(relpath: str) -> bool:
    """The rule of ``sync`` for conflicts up to 1.4.6 (see ``hub_owned``)."""
    rel = _norm_rel(relpath)
    return hub_owned(rel) or rel.startswith("reports/") or rel == "source_names.json"


class _Stop(Exception):
    """A sync goes no further. The text is for the user. ``what``: what was not done, if only a
    part was not. ``soon``: nothing is wrong, and in a moment it works."""

    def __init__(self, why: str, what: str = "", soon: bool = False):
        super().__init__(why)
        self.what, self.soon = what, soon


@dataclass
class SyncResult:
    """What a ``sync``, a ``pull`` or ``late`` did, and what there is to tell the user. A
    ``commit`` can have something as well (``ProjectRepo.did``): it finishes a merge that was
    interrupted. Also when it is not ``ok``: what it says of the files has happened."""
    ok: bool
    message: str
    pulled: list = field(default_factory=list)      # files that changed here, deleted ones too
    pushed: bool = False
    backup: str = ""            # what the backup that was taken first says (once per clone)
    raced: bool = False         # somebody else is at work: nothing is wrong, try again soon
    retried: int = 0            # merges that were made anew, because somebody wrote meanwhile
    copies: list = field(default_factory=list)      # [(file, its copy, whose: a bench,
                                                    # None: this PC's own, "": written just now)]
    asked: list = field(default_factory=list)       # new questions: [(file, what about)]
    notes: list = field(default_factory=list)       # sentences that a merge has for the user
    aside: list = field(default_factory=list)       # unreadable: [(file, where it is now, why)]
    gone: list = field(default_factory=list)        # questions nobody here has answered
    behind: dict = field(default_factory=dict)      # {file: its note in behind.json}: not in yet
    missing: list = field(default_factory=list)     # gone, and nobody deleted them: put back
    repaired: list = field(default_factory=list)    # what an older ferroDAC had left out
    merged_again: list = field(default_factory=list)    # edited while the merge was made
    switch_off: list = field(default_factory=list)  # procedures that were changed: now off
    renamed: dict = field(default_factory=dict)     # {file: {what: {number here: its new one}}}


# The ferroDAC-managed block of a project's .gitignore: everything between these marker
# lines is rewritten by ensure_ignore (the user's own lines around it are kept).
_IGNORE_BEGIN = "# >>> ferroDAC managed (edits inside this block are overwritten) >>>"
_IGNORE_BEGIN_PREFIX = "# >>> ferroDAC managed"
_IGNORE_END = "# <<< ferroDAC managed <<<"
_IGNORE_PATTERNS = (
    "*.tmp",                                     # half-written atomic-save leftovers
    "media/*.mp4", "media/*.mov", "media/*.webm", "media/*.mkv",   # new video clips
    "reports/*/media/*.mp4", "reports/*/media/*.mov",   # their run-bundle copies
    "/working.json",                             # the per-machine working session
    "/procedures/local.json",                    # per-machine procedure switches + run log
    "/procedures/local.json.*",                  # … and its set-aside copies (.corrupt-*, .partial-*)
)
# Of those, the patterns whose already-tracked files are also dropped from the index
# (kept on disk). Media is ignore-only: untracking a clip would make every pull delete
# a collaborator's copy. The procedure run log is per machine by design (DESIGN §18.4:
# a cloned project arrives with its procedures disabled), so a copy committed by hand
# leaves the index too.
_UNTRACK = ("/working.json", "/procedures/local.json", "*.tmp")


def _with_managed_block(text: str) -> str:
    """`text` (a .gitignore) with the managed block current: an existing block is
    replaced in place, else the block is appended. The block is found by pairing
    the markers in file order: the first end marker that has a begin line before
    it, with the last begin line above that end marker. An end marker with no begin
    before it (a hand-deleted begin line, a stray copy) is not a block, and a begin
    line with no end after it is left alone with the user lines below it — either
    way the appended block pairs up on the next call, so the result is stable.
    Every other line is kept, in the file's own (LF or CRLF) line-ending style."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    block = [_IGNORE_BEGIN, *_IGNORE_PATTERNS, _IGNORE_END]
    begin = end = last_begin = None
    for i, ln in enumerate(lines):
        if ln.startswith(_IGNORE_BEGIN_PREFIX):
            last_begin = i
        elif ln.strip() == _IGNORE_END and last_begin is not None:
            begin, end = last_begin, i
            break
    if begin is not None:
        lines[begin:end + 1] = block
    else:
        if lines and lines[-1].strip():
            lines.append("")                     # a blank line before the block
        lines += block
    return nl.join(lines) + nl


# userinfo (user[:pass]@) in an http(s) URL — a credential baked into a remote URL
_USERINFO = re.compile(r"^(https?://)[^/@]*@", re.IGNORECASE)


def strip_credentials(url: str) -> str:
    """Drop any `user:token@` userinfo from an http(s) remote URL, leaving the bare
    `https://host/path` — so a credential never lands in .git/config, project.json,
    a backup, or a zip. The token is injected ephemerally at git time instead."""
    return _USERINFO.sub(r"\1", url or "")


def _credential_helper(cred) -> tuple:
    """Build the `-c` args + extra env that feed git an HTTPS credential for ONE
    command via a helper that reads the secret from the ENVIRONMENT — so the token
    never appears in argv (visible to `ps`), in .git/config, or on disk. `cred` is
    `(username, password)` or None → ([], {})."""
    if not cred or not cred[1]:
        return [], {}
    user, password = cred
    helper = ('!f() { test "$1" = get && '
              'printf "username=%s\\npassword=%s\\n" "$FD_GIT_USER" "$FD_GIT_PASS"; }; f')
    args = ["-c", "credential.helper=",              # clear any inherited helper
            "-c", f"credential.helper={helper}",
            "-c", "credential.useHttpPath=false"]
    return args, {"FD_GIT_USER": user or "", "FD_GIT_PASS": password or ""}


class ProjectRepo:
    """A thin git wrapper over a project directory."""

    #: set once by the app, before the first sync (the hub image never sets them):
    #: folder -> what ``<id>.applied`` notes about the last hub record taken in, or None
    record_note: Any = None
    #: folder -> [(version, when published, {path: bytes})], the hub records this PC knows
    records: Any = None
    #: (folder, ids of procedures, off) -> those of them that are switched on on this PC.
    #: ``off``: and now they are not any more
    switches: Any = None

    def __init__(self, path: str):
        self.path = path
        # why the last commit() returned None because it FAILED or REFUSED (None after
        # a commit or a clean no-op); reset at the start of every commit()
        self.last_error = None
        self.did = SyncResult(True, "")     # what the last call did in the folder
        self._since = 0.0                   # when the last git began that locks the index

    # -- low-level -----------------------------------------------------------
    def _git(self, *args, check=True, timeout=30, extra_env=None, encoding=None,
             errors=None, stoppable=False, stdout=subprocess.PIPE):
        # GIT_TERMINAL_PROMPT=0 → never block on a credential prompt (fail fast instead);
        # a default 30 s ceiling so a local op (add/status/commit) can't hang the caller
        # forever (a huge repo, a slow disk). Network ops (push/pull) pass a larger
        # explicit timeout. A timed-out git is killed and leaves .git/index.lock behind;
        # commit() removes that lock (see _drop_own_lock).
        # Output is decoded with the locale encoding unless `encoding`/`errors` say
        # otherwise (the ANSI code page in the Windows build, which runs without UTF-8
        # mode); a caller that hands paths git printed back to git passes UTF-8.
        # run_hidden: no console window flashes up per git in the windowed build.
        # stoppable: the app ends it soon after its window is closed (core/proc.py),
        # and that reads as a timeout. For a git that waits for a server, not for one
        # that commits or merges here.
        # stdout: DEVNULL for what nobody reads and may be gigabytes.
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(extra_env or {})}
        conf = [*_LONG_PATHS]
        if not _WRITES.isdisjoint(args):
            from .gitmerge import safe
            for key, value in safe("git", many="add" in args).items():
                conf += ["-c", f"{key}={value}"]
        return run_hidden(["git", "-C", self.path, *conf, *args], check=check,
                          stdout=stdout, stderr=subprocess.PIPE, text=True,
                          encoding=encoding, errors=errors, env=env, timeout=timeout,
                          stoppable=stoppable)

    def is_repo(self) -> bool:
        return os.path.isdir(os.path.join(self.path, ".git"))

    def init(self) -> None:
        """Create the repo if absent, and ensure a commit identity (so commits work
        even with no global git config — including in a freshly cloned project)."""
        if not self.is_repo():
            os.makedirs(self.path, exist_ok=True)
            self._git("init", "-q", "-b", "main")   # consistent branch name for push/pull
        if not self._git("config", "user.name", check=False).stdout.strip():
            user = (getpass.getuser() or "ferroDAC").strip() or "ferroDAC"
            self._git("config", "user.name", user)
            self._git("config", "user.email", f"{user}@ferrodac.local")

    def _index_lock(self) -> str:
        return os.path.join(self.path, ".git", "index.lock")

    def _clear_stale_lock(self) -> None:
        """Remove .git/index.lock if it is older than _LOCK_STALE_S (a git that crashed
        or was killed), so one dead process can't fail every later commit. A fresh
        lock may belong to a live git (a terminal, another tool) and is never touched.

        After a power cut there can be others, too, and git itself never removes one ("remove
        the file manually"): any lock file from before this PC was started is nobody's."""
        gitdir = os.path.join(self.path, ".git")
        found = [os.path.join(gitdir, n) for n in _listdir(gitdir) if n.endswith(".lock")]
        for folder, _dirs, names in os.walk(os.path.join(gitdir, "refs")):
            found += [os.path.join(folder, n) for n in names if n.endswith(".lock")]
        started = _pc_started() if found else 0.0
        for lock in found:
            try:
                if os.path.getmtime(lock) < started:
                    os.remove(lock)
                    log.warning("removed %s, left by a git before this PC was started", lock)
            except OSError as exc:
                log.warning("could not remove stale %s: %s", lock, exc)
        lock = self._index_lock()
        try:
            age = time.time() - os.path.getmtime(lock)
        except OSError:
            return                                  # no lock — the normal case
        if age <= _LOCK_STALE_S:
            return
        try:
            os.remove(lock)
            log.warning("removed a stale git index.lock (%.0f s old) in %s", age, self.path)
        except OSError as exc:
            log.warning("could not remove stale git index.lock in %s: %s", self.path, exc)

    def _drop_own_lock(self, t0) -> None:
        """After a git we started at `t0` timed out (and was killed): remove the
        index.lock it left, recognised by an mtime at/after t0 (1 s slack for coarse
        filesystem timestamps). An older lock is not ours and stays."""
        lock = self._index_lock()
        try:
            if t0 is not None and os.path.getmtime(lock) >= t0 - 1:
                os.remove(lock)
                log.warning("removed the index.lock left by a timed-out git in %s",
                            self.path)
        except OSError:
            pass                                    # no lock / already gone

    # -- high-level ----------------------------------------------------------
    def in_conflict(self) -> bool:
        """True while a merge, cherry-pick, revert or rebase is unfinished, or the
        index holds unmerged entries — the state in which `add -A` would commit
        conflict markers. False when there is no repo (or git can't tell)."""
        if not self.is_repo():
            return False
        gitdir = os.path.join(self.path, ".git")
        if any(os.path.exists(os.path.join(gitdir, n)) for n in _IN_PROGRESS):
            return True
        try:
            return bool(self._git("ls-files", "-u", check=False).stdout.strip())
        except Exception:                       # noqa: BLE001 — git missing / timed out
            return False

    def is_dirty(self) -> bool:
        """True if there are uncommitted changes (or nothing committed yet). A file that the
        last merge could not put into the folder yet differs from the branch and is none."""
        if not self.is_repo():
            return os.path.isdir(self.path) and bool(os.listdir(self.path))
        try:
            if behind := gitnotes.behind(self.path):
                return any(p not in behind or behind[p]["kind"] == "missing"
                           and os.path.lexists(os.path.join(self.path, p))     # (put back by hand)
                           for _xy, p in self._status())
            return bool(self._git("status", "--porcelain").stdout.strip())
        except Exception:                       # noqa: BLE001
            return False

    def ensure_ignore(self) -> bool:
        """Make the project's .gitignore carry the current ferroDAC-managed block
        (user lines kept; written atomically, and only when it changes), then drop
        already-tracked per-machine files (_UNTRACK: the root working.json, the
        procedure run log procedures/local.json, *.tmp) from the index, forced so a
        stale staged version can't block it — the files stay on disk, content
        untouched. Returns True if it changed the .gitignore or
        the index. Git failures raise (callers handle them)."""
        changed = False
        path = os.path.join(self.path, ".gitignore")
        try:
            with open(path, "rb") as fh:
                old = fh.read()
        except FileNotFoundError:
            old = b""
        new = _with_managed_block(old.decode("utf-8", errors="surrogateescape")
                                  ).encode("utf-8", errors="surrogateescape")
        if new != old:
            # a unique sibling (*.tmp, so never committed), created with the usual
            # umask-derived mode, then atomically renamed over .gitignore
            tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                with open(tmp, "xb") as fh:
                    fh.write(new)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            changed = True
        if self.is_repo():
            # git prints index paths as their stored bytes (always UTF-8 in Git for
            # Windows, normally UTF-8 on POSIX). Decode them as UTF-8, never with the
            # locale: the Windows ANSI code page garbles a non-ASCII name (the rm
            # below then misses it) or raises on an undefined byte, and either way
            # every later commit/pull fails. surrogateescape keeps any non-UTF-8
            # byte, so each name reaches git again exactly: as UTF-16 on Windows,
            # and via os.fsencode on POSIX.
            out = self._git("ls-files", "-c", "-i", "-z",
                            *(x for pat in _UNTRACK for x in ("-x", pat)),
                            encoding="utf-8", errors="surrogateescape").stdout
            files = {f for f in out.split("\0") if f}
            if files:
                # forced: a commit stopped after `add -A` (timeout, hook failure, a
                # killed app) plus a later autosave leaves a staged version matching
                # neither HEAD nor the file, which an unforced `rm --cached` refuses
                # forever. --cached only drops the index entry; the file stays.
                self._git("--literal-pathspecs", "rm", "-q", "--cached", "-f", "--",
                          *sorted(files))
                changed = True
        return changed

    def commit(self, message: str, author=None):
        """Stage everything not ignored and commit if there's anything to commit (the
        managed .gitignore is brought up to date first, see ensure_ignore). `author`
        is an optional (name, email) attributing the commit to the real user (else the
        repo's configured identity). Returns the new sha, or None (nothing to commit /
        failure).

        Refuses (None, `last_error` set, nothing staged) while a merge/rebase is
        unresolved — `add -A` would commit the conflict markers. Removes a stale
        index.lock first, and the lock its own git left if that git timed out or was
        killed. A file written while git reads it is staged again, whole
        (``_stage``). The message gets the version and bench trailers
        (``with_trailers``) and says which hub record is in it (``record_line``).

        A merge that is only half in the folder is finished first (``did`` says what that
        changed), or this fails: half of a merge must not be committed as somebody's own work.
        Files that are not in the folder yet, or missing there, are not committed as deleted
        (``_hold_back``). And without a project.json there is no commit at all: the folder is
        not what it was."""
        self._begin()
        sha = self._commit(message, author)
        self._end()
        return sha

    def _commit(self, message: str, author=None):
        from .projects import unsafe_project_dir
        self.last_error = None
        reason = unsafe_project_dir(self.path)      # never git a system/home ROOT —
        if reason:                                  # `git add -A` would scan the whole tree
            log.warning("refusing git in unsafe project dir %s: %s", self.path, reason)
            self.last_error = f"unsafe project folder: {reason}"
            return None
        try:
            self.init()
            self._clear_stale_lock()
            if self.in_conflict():
                raise _Stop(_UNRESOLVED)
            self._finish_merge()
            if self._project_is_gone():
                raise _Stop("project.json is missing in the folder; " + (
                    "restart ferroDAC to get it back" if self._record_note() is not None
                    else "nothing was committed"))      # (then there is no hub to get it from)
            self._since = time.time()
            # The last hub record in this folder, from before the files are looked at: so the
            # commit has at least that one in it, and never less than it says.
            note = self._record_note()
            self.ensure_ignore()
            staged = self._stage()
            if not staged:
                return None                     # clean → nothing to record
            held = self._hold_back(staged)
            if held and not self._git("diff", "--cached", "--quiet", check=False).returncode:
                return None                     # nothing else has changed
            pre = []
            if author and author[0] and author[1]:
                pre = ["-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}"]
            self._git(*pre, "commit", "-q", "-m", with_trailers(message, self._staged_line(
                note, held)))
            self._tidy_marks()
            return self._git("rev-parse", "HEAD").stdout.strip()
        except Exception as exc:                # noqa: BLE001 — never break the app
            self.last_error = self._failed(exc)
            log.warning("not committed in %s: %s", self.path, self.last_error)
            return None

    def _stage(self) -> list:
        """`add -A` until what is staged is what the files hold; then what is staged, as
        ``_status`` has it: [] when there is nothing to commit. git sizes a file and opens
        it in two steps, so one that is replaced in between is staged cut to its old
        length, and one that shrank fails the add ("short read") or kills git (over
        32 KB: it is mapped). The status shows such a file as changed since the add (and
        one created since as untracked): it is staged again after a short pause, a few
        times. A file some program never stops writing is then taken as it is, and one
        that only looks changed (nothing wrote it since the last look) costs one more add.
        A file over ``RESTAGE_MAX`` is staged once and left out of the further tries, its
        own and those another file causes: the next commit takes the rest of it."""
        before, state = None, []
        large: set = set()
        for pause in (*_STAGE_PAUSES, None):
            t0 = time.time()
            rest = ["--", ".", *(f":(exclude,literal){p}" for p in sorted(large))]
            try:
                self._git("add", "-A", *(rest if large else ()), extra_env=_ENGLISH,
                          timeout=_ADD_TIMEOUT_S)
                state = self._status()
            except subprocess.CalledProcessError as exc:
                killed = exc.returncode < 0
                if killed:
                    self._drop_own_lock(t0)
                if pause is None or not (killed or _READ_RACE.search(exc.stderr or "")):
                    raise
                log.info("a file in %s was written while git read it: staging again",
                         self.path)
                time.sleep(pause)
                continue
            now = self._stamps(p for xy, p in state if xy[1] != " ")
            large.update(p for p, st in now.items() if st and st[1] > RESTAGE_MAX)
            now = {p: st for p, st in now.items() if p not in large}
            if not now or now == before or pause is None:
                break
            before = now
            time.sleep(pause)
        return [(xy, p) for xy, p in state if xy[0] not in " ?"]

    # -- files that are not where the branch has them (core/gitnotes, core/gitput) -------
    def plumbing(self):
        """The git commands that work on objects and lists of files. ``close`` it."""
        from .gitmerge import Git
        return Git(self.path)

    def _put(self, git):
        from .gitput import GitPut
        from .recordmerge import VERSION
        from .sharedstate import Side
        return GitPut(git, self.path, Side(time.time(), bench=_this_bench(), version=VERSION),
                      type(self).switches)

    def _finish_merge(self) -> None:
        """Goes on with a merge that is only half in the folder (the app was closed, the power
        went). Raises an OSError if it cannot go on now."""
        if os.path.exists(gitnotes.path(self.path, "merge.json")):
            self._since = time.time()
            try:
                with self.plumbing() as git:
                    self._took(self._put(git).finish())
            except OSError as exc:
                raise OSError(exc.errno, "a merge is not in the folder completely yet: "
                              f"{exc.strerror or exc}") from exc

    def _put_late(self) -> None:
        """The files that could not go into the folder so far. What does not work now is still
        noted, and tried again; it stops nobody."""
        if gitnotes.behind(self.path):
            self._since = time.time()
            try:
                with self.plumbing() as git:
                    self._took(self._put(git).late())
            except Exception as exc:            # noqa: BLE001 — see above
                log.warning("project %s: some files cannot be put into the folder yet: %s",
                            self.path, self._failed(exc))
                self.did.raced = False

    def late(self) -> SyncResult:
        """Puts files into the folder that are not where the branch has them: the rest of a
        merge that was interrupted, files that another program had open, and files that were
        missing though nobody had deleted them. For the start of the app, and for a timer; the
        sync does it, too. Cheap when there is nothing to do. Never raises."""
        did = self._begin()
        try:
            if self.is_repo() and not self.in_conflict():
                self._finish_merge()
                self._put_late()
            did.ok = True
        except Exception as exc:                # noqa: BLE001 — never break the app
            did.message = self._failed(exc)
            log.warning("project %s: %s", self.path, did.message)
        return self._end()

    def delete(self, files: list, message: str, author=None) -> list:
        """Deletes ``files`` for everybody, although they were taken for missing before: with a
        mark each (``core/gitnotes``), and a commit. Those that are gone now; another program
        can hold one. Raises nothing for a file; ``last_error`` is that of the commit."""
        lock, gone = project_lock(self.path), []
        for i in range(0, len(files), 20):          # (nobody waits for hundreds of them)
            with lock.hold("deleting files for everybody"):
                for rel in files[i:i + 20]:
                    gitnotes.deleted(self.path, rel)
                    try:
                        os.remove(os.path.join(self.path, *rel.split("/")))
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        log.warning("%s cannot be deleted: %s", rel, exc)
                        gitnotes.unmark(self.path, [rel])
                        continue
                    gone.append(rel)
        self.commit(message, author)
        return gone

    def _project_is_gone(self) -> bool:
        """The folder of a project that others have too was wiped, or its disk is away."""
        return not os.path.lexists(os.path.join(self.path, "project.json")) \
            and bool(self.remote_url()) \
            and not self._git("cat-file", "-e", "HEAD:project.json", check=False).returncode

    def _hold_back(self, staged: list) -> set:
        """What of the ``staged`` changes is none of the user's is taken back again: in the
        index these files are then as in the last commit. The files.

        They are the ones that the last merge could not put into the folder (behind.json), and
        those that are gone though nobody has deleted them. The latter are noted in behind.json
        as well, and so the next sync puts them back (``late``). Only where there is somebody
        else: a project without origin has no sync, and nobody who would lose a file."""
        from .gitput import ANY_NAME, Names, write_behind
        before = gitnotes.behind(self.path)
        gone = {p for xy, p in staged if xy[0] == "D"}
        if not before and not (gone and self.remote_url()):
            return set()
        git = self.plumbing()
        try:
            head, there = git.tree(self.head()), Names(self.path)
            marks = gitnotes.marks(self.path)
            notes = {rel: n for rel, n in before.items()
                     if head.get(rel) != (n["has"] and tuple(n["has"])) and not (
                         n["kind"] == "missing" and (rel in (marks or ()) or there.has(rel)))}
            gone -= notes.keys()
            if marks is None:           # A mark means nothing yet. Then a layout is missing if
                known = () if os.path.exists(os.path.abspath(self.path) + ".offline") \
                    else _documents(self._record_note())    # the hub has it, and no edit is unsent
                lost = {rel for rel in gone if rel.startswith("layouts/") and rel in known}
            else:
                lost = gitnotes.missing(gone, marks | self._moved(git, gone, head), head,
                                        {p for xy, p in staged if xy[0] == "A"})
            notes.update({rel: {"has": None, "kind": "missing", "why": f"{rel} was missing"}
                          for rel in sorted(lost)})
            entries = {rel: head.get(rel) for rel in notes}
            for rel, n in notes.items():
                if n["kind"] == "twin":
                    entries.update(self._twins(git, rel, head, there))
            if entries:
                nothing = "0", "0" * len(self.head())
                git.cmd("update-index", "-z", "--index-info", config=ANY_NAME, data="".join(
                    "{} {}\t{}\0".format(*(entry or nothing), rel) for rel, entry in sorted(
                        entries.items())).encode("utf-8", "surrogateescape"))
            if notes != before:
                write_behind(self.path, notes)
            if lost:
                log.warning("project %s: %d file(s) are missing and nobody has deleted them: %s",
                            self.path, len(lost), ", ".join(sorted(lost)[:10]))
            return set(entries)
        finally:
            git.close()

    @staticmethod
    def _moved(git, gone: set, head: dict) -> set:
        """Those of the files ``gone`` that are in the folder under another name now, unchanged:
        somebody has renamed or tidied up a folder. (Not the project's own: ferroDAC renames
        those, and the hub's record still has the old name.)"""
        if len(gone) < gitnotes.AT_ONCE:
            return set()
        rows = git.text("diff-index", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev",
                        "--diff-filter=A", "HEAD").split("\0")
        new = {row.split(" ")[3] for row in rows if row.startswith(":")}
        return {rel for rel in gone if head[rel][1] in new
                and gitnotes.classify(rel).name != gitnotes.TYPED}

    @staticmethod
    def _twins(git, rel: str, head: dict, there) -> dict:
        """Where "main.json" and "Main.json" are one file, git stages an edit of the one that is
        there under the name of the other. What the index has to say of the one that is there."""
        from .gitput import fold
        folder = rel.rpartition("/")[0]
        names = (f"{folder}/{n}" if folder else n for n in there.of(folder) or ())
        return {twin: (head.get(twin, ("100644",))[0], git.line("hash-object", "-w", "--", twin))
                for twin in names if twin != rel and fold(twin) == fold(rel)}

    def _tidy_marks(self) -> None:
        """A mark goes when nobody can take its file for missing any more: it is there again, or
        neither the last commit nor the hub's record has it. Never raises: the commit is made.

        While the hub has not answered our last publish, or a record is going in, nobody knows
        yet what the hub's record has (recordstate.py, the notes ``sent`` and ``taking``)."""
        from .gitput import Names
        try:
            if not (marks := gitnotes.marks(self.path)):
                gitnotes.begin(self.path)
                return
            git = self.plumbing()
            try:
                known = git.tree("HEAD").keys() | _documents(self._record_note()).keys()
            finally:
                git.close()
            if any(os.path.exists(f"{os.path.abspath(self.path)}.{note}")
                   for note in ("sent", "taking")):
                known |= marks
            # (whoever deletes a file marks it and deletes it in one hold of the lock)
            with project_lock(self.path).hold("tidying up notes of deleted files"):
                there = Names(self.path)
                gitnotes.unmark(self.path, [r for r in marks if r not in known or there.has(r)])
        except Exception as exc:                # noqa: BLE001 — the next commit does it
            log.warning("project %s: notes of deleted files not tidied up: %s", self.path, exc)

    # -- which hub record a commit has in it (core/gitbase reads it) ---------------------
    def _record_note(self) -> "dict | None":
        """What this PC has noted of the last hub record that went into the folder
        (``record_note``), None when there is none."""
        ask = type(self).record_note
        try:
            note = ask(self.path) if ask is not None else None
            return note if note and note["version"] > 0 and note["record"] else None
        except Exception as exc:                # noqa: BLE001 — then the commit does not say it
            log.warning("project %s: cannot read which hub record it has: %s", self.path, exc)
            return None

    def _staged_line(self, note: "dict | None", held: set) -> str:
        """``record_line`` for what is staged."""
        if note is None:
            return ""
        from . import gitbase
        from .gitmerge import TYPED_MAX, travels
        git, files = self.plumbing(), {}
        try:
            for row in filter(None, git.text("ls-files", "-s", "-z", "--", "project.json",
                                             "sources.json", "layouts").split("\0")):
                (mode, sha, _stage), rel = row.partition("\t")[0].split(" "), row.partition("\t")[2]
                if travels(rel) and mode != "120000":
                    # (what is in them only matters for the word "exact")
                    files[rel] = git.blob(sha, TYPED_MAX) or b"" \
                        if gitbase.SAY_EXACT else b""
            return self.record_line(note, files, held)
        finally:
            git.close()

    def record_line(self, note: "dict | None", files: dict, held=(),
                    below: "int | None" = None) -> str:
        """The line of a commit's message that says which hub record is in it, "" for none.
        ``note``: ``_record_note`` from before the files were read. ``files``: those of the
        commit that records carry, {file: bytes}. ``held``: files that it has as the last commit
        had them, because the folder has not (``_hold_back``).

        ``N``: the commit has all of record N, and maybe more. ``N exact`` (gitbase.SAY_EXACT):
        and nothing else. No line when a part of the record is not in it: a layout that this PC
        cannot have, or that nobody has deleted.

        ``below``: for a merge, the highest record that a commit below it names, 0 for none. A
        record can come in after the commit that the merge was made from. So a merge is only
        said to have the note's record if it says exactly that, and else has ``below``."""
        from . import gitbase
        from .gitmerge import travels
        from .recordmerge import is_layout, news
        exact = gitbase.SAY_EXACT
        if note is not None and not any(map(travels, held)):
            deleted = gitnotes.marks(self.path) or ()
            if all(rel in files or rel in deleted for rel in _documents(note) if is_layout(rel)):
                same = (exact or below is not None) and not news(files, note["record"], True)
                if same or below is None:
                    return gitbase.record_line(note["version"], same)
        return gitbase.record_line(below) if below else ""

    def _status(self) -> list:
        """``[(XY, path), …]``: git status' two letters for every file that differs
        from the last commit, each untracked file by itself and a renamed one as the
        deleted and the new file it is on disk. Paths are decoded as in
        ``ensure_ignore`` (UTF-8, any other byte kept)."""
        out = self._git("-c", "status.renames=false", "status", "--porcelain", "-z",
                        "-uall", encoding="utf-8", errors="surrogateescape",
                        extra_env=_ENGLISH).stdout
        parts = iter(out.split("\0"))
        state = []
        for entry in parts:
            if not entry:
                continue
            state.append((entry[:2], entry[3:]))
            if entry[0] in "RC" or entry[1] in "RC":
                next(parts, None)                   # a rename's old name follows it
        return state

    def _stamps(self, paths) -> dict:
        """path -> (mtime, size), None for a file that is gone."""
        stamps: dict = {}
        for rel in paths:
            try:
                st = os.stat(os.path.join(self.path, rel))
                stamps[rel] = (st.st_mtime_ns, st.st_size)
            except (OSError, ValueError):
                stamps[rel] = None
        return stamps

    def bundle(self, dest: str) -> bool:
        """Pack the WHOLE repo (all refs + full history) into a single bundle file at
        `dest` — a self-contained git repo in one file, for the archival backup
        (DESIGN §20.2). Returns False if git is missing or nothing is committed yet."""
        if not self.is_repo():
            return False
        try:
            self._git("bundle", "create", dest, "--all")
            return True
        except FileNotFoundError:
            log.warning("git not installed — history bundle skipped")
            return False
        except Exception as exc:                # noqa: BLE001 — empty repo / failure
            log.warning("project bundle failed in %s: %s", self.path, exc)
            return False

    # -- the backup floor (DESIGN §8.2) ---------------------------------------------
    def _state_path(self, name: str) -> str:
        return os.path.join(self.path, ".git", _STATE_DIR, name)

    def drop_attributes_block(self) -> bool:
        """Remove the ferroDAC block (``# ferrodac begin`` … ``# ferrodac end``) that
        a newer ferroDAC writes into this clone's ``.git/info/attributes``: its merge
        rules are not this version's, so a bench rolled back to this version merges
        as this version again. Everything else in the file stays byte for byte; a
        file left with nothing in it is removed (git's own ``init`` writes none).
        Returns True when it changed the file. A file that cannot be read counts as
        no block (git skips such a file too, with a warning, so no rules of it are in
        effect); an OSError writing or removing a block that was found propagates —
        ``sync``/``pull`` report it."""
        path = os.path.join(self.path, ".git", "info", "attributes")
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return False
        except OSError as exc:
            log.warning("cannot read %s (%s): git cannot either, so it holds no rules "
                        "in effect; left as it is", path, exc)
            return False
        rest = without_attributes_block(data)
        if rest is None:
            return False
        if rest:
            _atomic_write(path, rest)
        else:
            os.remove(path)
        log.info("removed the ferroDAC merge rules of a newer version from %s", path)
        return True

    def backup(self) -> dict:
        """The watermark of ``BACKUP_RELEASE``'s backup (in ``.git/ferrodac/backup.json``:
        when, by which version, tag, bundle, copied files, residue), or {} while none
        was taken. An unreadable file counts as none, so the backup is taken (again)."""
        entry = self._backup_state().get(BACKUP_DIR)
        return entry if isinstance(entry, dict) else {}

    def backup_due(self) -> bool:
        """Whether this folder is still to be backed up before anything is merged into
        it (``back_up``). Reads one small file and runs no git: the GUI thread may ask."""
        return os.path.isdir(self.path) and not self.backup()

    def back_up(self, backup_dir: str, backup_name: str = "", backup_keep_free: int = 0,
                *, author=None, message: str = f"Before ferroDAC {BACKUP_RELEASE}"):
        """Back this folder up if that is still due (``backup_due``). For whoever is about
        to merge something into it: ``sync`` and the History dialog's Pull do it before
        they fetch, and a hub record that is merged into the files needs it as well.

        Pending work is committed first (with ``message``, by ``author``), so that it is
        in the backup, which ``take_backup`` then takes. Returns ``(ok, line)``: the line
        to show once, "" when nothing was due. Not ok: nothing may be merged, the line
        says why, and the next call tries again. Runs git, for minutes on a big project:
        never on the GUI thread, and on the folder's git queue. Never raises."""
        try:
            if not self.backup_due():
                return True, ""
            if self.in_conflict():
                return False, _UNRESOLVED
            before = self.head()
            # (_status, not is_dirty: a git that cannot say what is pending is no "nothing")
            pending = self._status() if self.is_repo() else os.listdir(self.path)
            if pending:
                if self._commit(message, author) is None and self.last_error:
                    why, repair = self.last_error, self._repair()
                    return False, f"{why.rstrip('.')}.{repair}" if repair else why
            elif not self.is_repo():
                return True, ""                 # an empty folder, not a project yet
            return self.take_backup(backup_dir, backup_name, before,
                                    keep_free=backup_keep_free)
        except FileNotFoundError:
            return False, GIT_MISSING
        except subprocess.TimeoutExpired:
            return False, "git timed out during the backup."
        except Exception as exc:                # noqa: BLE001 — never break the app
            # all of git's lines: the first of a damaged index is "bad signature", and only
            # the last one says that it is about the index
            why = "; ".join(_complaints(getattr(exc, "stderr", None))) or exc
            log.warning("project backup failed in %s: %s", self.path, why)
            return False, f"the backup failed: {why}"

    def damage(self) -> str:
        """Why git cannot read all of this folder's history, in its own words, "" when it
        can. A crash often leaves an empty object or branch file behind, which nobody
        notices for as long as no commit needs it: a backup needs all of them. So this
        does what the backup does, and throws the bundle away. Writes nothing, and takes
        as long as the backup."""
        if not self.is_repo():
            return ""
        r = self._git("bundle", "create", "-", "--all", check=False, timeout=900,
                      stoppable=True, extra_env=_ENGLISH, stdout=subprocess.DEVNULL)
        if r.returncode == 0 or "empty bundle" in (r.stderr or ""):    # nothing committed
            return ""
        return (_complaints(r.stderr) or [f"git bundle: exit code {r.returncode}"])[0]

    def _repair(self) -> str:
        """What to add to the reason of a backup that failed: who can help, where the
        folder's history is damaged. That does not pass, so every later try fails too."""
        try:
            damaged = self.damage()
        except (OSError, subprocess.SubprocessError):
            return ""
        return ("" if not damaged else
                " Part of the project's history is damaged on this PC. Ask somebody who "
                f"knows git to repair it: git fsck in {self.path} lists what is damaged.")

    def is_shallow(self) -> bool:
        """Whether this clone holds only the newest part of the history (made by hand with
        ``git clone --depth``): a bundle of it cannot be cloned."""
        return os.path.isfile(os.path.join(self.path, ".git", "shallow"))

    def _backup_state(self) -> dict:
        """backup.json as a dict: {} when there is none, or none readable."""
        try:
            with open(self._state_path(_BACKUP_STATE), encoding="utf-8") as fh:
                state = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("unreadable %s in %s (%s): read as empty", _BACKUP_STATE,
                        self.path, exc)
            return {}
        return state if isinstance(state, dict) else {}

    def _update_backup_state(self, **entries) -> None:
        """Set entries of backup.json (None removes one), keeping the others. A file
        that does not parse as an object is set aside under a name of its own
        (``backup.json.corrupt-<stamp>``, numbered), never overwritten."""
        path = self._state_path(_BACKUP_STATE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        state = self._backup_state()
        if not state and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    usable = isinstance(json.load(fh), dict)
            except (OSError, ValueError):
                usable = False
            if not usable:
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                aside, n = f"{path}.corrupt-{stamp}", 1
                while os.path.lexists(aside):
                    n += 1
                    aside = f"{path}.corrupt-{stamp}-{n}"
                os.rename(path, aside)          # (a fresh name: nothing replaced)
                log.warning("unreadable %s in %s set aside as %s", _BACKUP_STATE,
                            self.path, os.path.basename(aside))
        for key, value in entries.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        _atomic_write(path, (json.dumps(state, indent=2, ensure_ascii=False) + "\n")
                      .encode("utf-8"))

    def _residue(self, before: str) -> list:
        """``["A\tpath", …]``: what the commit at HEAD changed, when HEAD moved past
        ``before`` (the sync's commit of pending work) — [] when it did not.
        Plumbing (``diff-tree --root``), which no ``log.*``/``diff.*`` config of the
        user changes: porcelain ``git show`` prints nothing for a root commit (the
        residue of a folder that had no .git) under ``log.showRoot=false``."""
        head = self.head()
        if not head or head == before:
            return []
        out = self._git("diff-tree", "--root", "-r", "--no-commit-id", "--no-renames",
                        "--name-status", "-z", head,
                        encoding="utf-8", errors="replace").stdout
        parts = out.split("\0")                 # status, path, status, path, …
        return [f"{parts[i]}\t{parts[i + 1]}" for i in range(0, len(parts) - 1, 2)
                if parts[i]]

    def _bundle_estimate(self) -> int:
        """Bytes a bundle of every ref will take at most, about: the packed plus
        the loose objects (``git count-objects -v``; loose ones pack smaller)."""
        out = self._git("count-objects", "-v", check=False).stdout or ""
        kib = 0
        for ln in out.splitlines():
            key, _, value = ln.partition(":")
            if key.strip() in ("size", "size-pack") and value.strip().isdigit():
                kib += int(value.strip())
        # Never below 1 MiB: count-objects reports whole KiB, and on Windows a small
        # repo's loose objects count at their file size (no block size), so a tiny
        # repo reads as 0 KiB there and the free-space check would never bite.
        return max(kib * 1024, _MIN_BUNDLE_ESTIMATE)

    def take_backup(self, dest_dir: str, name: str = "", before=None,
                    keep_free: int = 0):
        """The backup before ``BACKUP_RELEASE`` first merges anything into this clone: a
        local tag ``ferrodac-pre-<release>-<UTC stamp>`` on HEAD (never pushed: a sync
        pushes only its branch) and ``git bundle create --all`` of every ref into
        ``dest_dir/<name>-<stamp>.bundle``, checked with ``git bundle verify``. The files
        of ``PER_MACHINE`` that exist are copied into the folder ``<name>-<stamp>`` beside
        it, laid out as in the project. How to go back with them: DESIGN §8.2.

        ``before`` is HEAD from before the commit of pending work (the residue; "" for a
        folder that had no commit, None when no such commit was made): what that commit
        holds is logged and kept in the watermark — the first attempt's list: pending work
        a retry commits is this version's own, and only logged. Nothing committed at
        all → there is nothing to back up, and the watermark says so. ``keep_free``
        (bytes; the app passes the data store's free-space floor, since the bundles
        go to the store's disk) refuses a bundle that would leave less free than
        that on ``dest_dir``'s disk.

        Returns ``(ok, line)``: the line for the user, or why it failed (a timed-out
        ``bundle create``/``verify`` included). The watermark is written only after
        the bundle verifies, so a failure is retried by the next sync; a failure
        leaves no tag, no partial bundle and no copies behind. Raises nothing but
        FileNotFoundError (git missing) and a TimeoutExpired of a quick step, which
        ``back_up`` reports."""
        from .. import __version__
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        entry: dict = {"release": BACKUP_RELEASE, "version": str(__version__),
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        head = self.head()
        files = self._residue(before) if before is not None else []
        residue = self._backup_state().get(_RESIDUE)       # an earlier attempt's
        residue = residue if isinstance(residue, dict) and residue else None
        if files:
            log.info("first sync of %s by ferroDAC %s: the uncommitted work it found "
                     "is commit %s, %d file(s): %s", self.path, __version__,
                     head[:12], len(files), "; ".join(files))
        if files and residue is None:            # the first attempt: the residue
            residue = {"commit": head, "files": files[:_RESIDUE_KEEP],
                       "count": len(files)}
            try:                                 # kept for a retry after a failure:
                self._update_backup_state(**{_RESIDUE: residue})   # the commit is made
            except OSError as exc:
                log.warning("could not note the residue commit in %s: %s",
                            self.path, exc)
        if residue:
            entry["residue"] = residue
        entry["head"] = head
        if not head:                     # nothing committed: nothing a sync could
            try:                         # overwrite here, nothing to back up
                self._update_backup_state(**{BACKUP_DIR: entry, _RESIDUE: None})
            except OSError as exc:
                return False, ("the backup before this version's first sync failed: "
                               f"cannot record it in .git/ferrodac/backup.json ({exc})"
                               "; nothing was fetched or pushed.")
            log.info("first sync of %s by ferroDAC %s: nothing committed, no backup "
                     "needed", self.path, __version__)
            return True, ""
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip("-.") \
            or re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(
                os.path.normpath(self.path))).strip("-.") or "project"
        tag = f"ferrodac-{BACKUP_DIR}-{stamp}"
        n = 1
        while self._git("rev-parse", "-q", "--verify", f"refs/tags/{tag}",
                        check=False).returncode == 0:
            n += 1
            tag = f"ferrodac-{BACKUP_DIR}-{stamp}-{n}"
        copies = first = os.path.join(os.path.abspath(dest_dir), f"{safe}-{stamp}")
        n = 1
        while os.path.lexists(copies) or os.path.lexists(copies + ".bundle"):
            n += 1
            copies = f"{first}-{n}"
        bundle = copies + ".bundle"
        kept: list = []                          # of PER_MACHINE, what was there to copy
        tagged = False

        def undo():
            for p in (bundle, bundle + ".lock"):
                try:
                    os.remove(p)
                except OSError:
                    pass
            shutil.rmtree(copies, ignore_errors=True)
            if tagged:
                try:
                    self._git("update-ref", "-d", f"refs/tags/{tag}", head, check=False)
                except (OSError, subprocess.SubprocessError) as exc:   # a stray local
                    log.warning("could not drop tag %s in %s: %s",     # tag, no harm
                                tag, self.path, exc)

        def failed(what: str, r=None, exc=None, more: str = "") -> tuple:
            undo()
            why = ""
            if r is not None:
                why = (_complaints(r.stderr or r.stdout) or [""])[0]
            elif exc is not None:
                why = str(exc)
            msg = (f"the backup before this version's first sync failed: {what}"
                   + (f" ({why})" if why else "") + "; nothing was fetched or pushed."
                   + more)
            log.warning("project %s: %s", self.path, msg)
            return False, msg

        try:
            os.makedirs(os.path.dirname(bundle), exist_ok=True)
        except OSError as exc:
            return failed(f"cannot create {os.path.dirname(bundle)}", exc=exc)
        if keep_free > 0:
            need = self._bundle_estimate()
            try:
                free = _free_bytes(os.path.dirname(bundle))
            except OSError as exc:
                return failed(f"cannot tell the free space on {os.path.dirname(bundle)}",
                              exc=exc)
            if free - need < keep_free:
                return failed(f"not enough free space on {os.path.dirname(bundle)} "
                              f"(about {_fmt_bytes(need)} needed, {_fmt_bytes(free)} "
                              f"free, and the data store keeps {_fmt_bytes(keep_free)} "
                              "free) — free some space")
        try:
            # a lightweight tag, written as a plain ref: no signing config applies,
            # and "" as the old value refuses to move a tag that exists already
            r = self._git("update-ref", f"refs/tags/{tag}", head, "", check=False)
            if r.returncode != 0:
                return failed("git could not tag HEAD", r)
            tagged = True
            # stoppable: undone then, and made again before the next sync
            try:
                r = self._git("bundle", "create", bundle, "--all", check=False,
                              timeout=900, stoppable=True)
            except subprocess.TimeoutExpired as exc:
                return failed(f"git timed out writing {bundle} "
                              f"(after {exc.timeout:g} s)")
            if r.returncode != 0 or not os.path.isfile(bundle):
                return failed(f"git could not write {bundle}", r, more=self._repair())
            try:
                r = self._git("bundle", "verify", bundle, check=False, timeout=600,
                              stoppable=True)
            except subprocess.TimeoutExpired as exc:
                return failed(f"git timed out verifying {bundle} "
                              f"(after {exc.timeout:g} s)")
            if r.returncode != 0:
                return failed(f"{bundle} does not verify", r)
            for rel in PER_MACHINE:
                try:
                    if os.path.isfile(src := os.path.join(self.path, rel)):
                        os.makedirs(os.path.dirname(dst := os.path.join(copies, rel)),
                                    exist_ok=True)
                        shutil.copyfile(src, dst)
                        _on_disk(dst)
                        kept.append(rel)
                except OSError as exc:
                    return failed(f"cannot copy {rel} into {copies}", exc=exc)
            try:                                 # before the watermark: a crash must not
                _on_disk(bundle)                 # leave one that stands for no backup
            except OSError as exc:
                return failed(f"cannot write {bundle}", exc=exc)
            entry.update(tag=tag, bundle=bundle)
            if kept:
                entry.update(copies=copies, copied=kept)
            try:
                self._update_backup_state(**{BACKUP_DIR: entry, _RESIDUE: None})
            except OSError as exc:
                return failed("cannot record it in .git/ferrodac/backup.json", exc=exc)
        except BaseException:
            undo()
            raise
        log.info("first sync of %s by ferroDAC %s: backed up first — tag %s, bundle %s "
                 "(verified)%s; how to go back: DESIGN.md, \"The backup floor\"",
                 self.path, __version__, tag, bundle,
                 f", {' and '.join(kept)} copied into {copies}" if kept else "")
        line = f"backed up before this version's first sync: {bundle}"
        if residue:
            k = int(residue.get("count") or len(residue.get("files") or ()))
            line += (f"; {k} file{'s' if k != 1 else ''} not committed before "
                     "went into one commit first (the log lists them)")
        if self.is_shallow():
            line += ("; this folder holds only the newest part of the project's history "
                     "(a shallow clone), so the bundle is of use only in this folder")
        return True, line + "."

    # -- remote (push / pull to any git URL — the "native" dial) -------------
    def remote_url(self) -> str:
        if not self.is_repo():
            return ""
        out = self._git("remote", "get-url", "origin", check=False)
        return out.stdout.strip() if out.returncode == 0 else ""

    def set_remote(self, url: str, allow_local: bool = True) -> None:
        """Point 'origin' at a git URL. Any embedded `user:token@` credential is
        STRIPPED before it touches .git/config — we never store secrets on disk; the
        hub credential is injected ephemerally at push/pull time instead. (SSH URLs
        and bare HTTPS pass through unchanged.)

        The URL is checked first (wirecheck.check_remote_url): an option-shaped or
        `<transport>::` URL raises ValueError before any git runs or a repo is
        created. `allow_local` (default True, for a remote the user typed) also
        admits local paths and file://; pass False for a hub-supplied URL. The URL
        follows `--` in git's argv, so git can never read it as an option."""
        url = check_remote_url(strip_credentials(url), allow_local=allow_local)
        self.init()
        if self.remote_url():
            self._git("remote", "set-url", "--", "origin", url)
        else:
            self._git("remote", "add", "--", "origin", url)

    def sanitize_origin(self) -> bool:
        """Self-heal: if origin still carries an embedded credential (provisioned
        before this fix, and sitting in .git/config → backups/zips), rewrite it
        credential-free. Returns True if it changed anything. Cheap + idempotent."""
        cur = self.remote_url()
        clean = strip_credentials(cur)
        if cur and clean != cur:
            self._git("remote", "set-url", "--", "origin", clean, check=False)
            log.info("scrubbed an embedded credential from %s origin URL", self.path)
            return True
        return False

    def current_branch(self) -> str:
        out = self._git("rev-parse", "--abbrev-ref", "HEAD", check=False)
        br = out.stdout.strip() if out.returncode == 0 else ""
        return br if br and br != "HEAD" else "main"

    def push(self, cred=None):
        """Push the current branch to origin (sets upstream). `cred` is an optional,
        ephemeral `(username, password)` injected for this one command (never stored).
        Refused, without contacting the remote, while a merge is unresolved.
        Returns (ok, message)."""
        if self.in_conflict():
            return False, "Unresolved merge — resolve it with git first; nothing pushed."
        return self._remote_op("push", "-u", "origin", self.current_branch(),
                               ok_msg="Pushed.", cred=cred)

    def head(self) -> str:
        """HEAD's sha, or "" before the first commit (or without a repo)."""
        if not self.is_repo():
            return ""
        out = self._git("rev-parse", "-q", "--verify", "HEAD", check=False)
        return out.stdout.strip() if out.returncode == 0 else ""

    def sync(self, cred=None, *, keep_ours=None, author=None,
             message: str = "Synced with hub", backup_dir: str = "",
             backup_name: str = "", backup_keep_free: int = 0) -> SyncResult:
        """Bring the folder and origin together: commit pending work (with ``message``), fetch,
        merge origin's branch, push.

        The merge is computed beside the folder (``core/gitmerge``: by the kind of each file, not
        by its lines alone) and then put in file by file (``core/gitput``). So files may be
        written meanwhile, no file is ever half merged, and there are no conflict markers: where
        both sides have changed the same thing, one version stays and the other one is in
        ``conflicts/``, or a question in the file itself. ``SyncResult`` says which.

        Somebody else can be faster with his push. Then his commits are merged, too, and it is
        tried again, up to ``PUSHES`` times. ``raced``: somebody else is at work here or at
        origin, and nothing is wrong; the caller tries again in seconds.

        With ``backup_dir`` (the app passes ``<data root>/pre-1.5.0``, ``BACKUP_DIR``) the
        folder is backed up first if that is still due (``back_up``: the files are named after
        ``backup_name``, and at least ``backup_keep_free`` bytes stay free on that disk). If
        that fails, nothing is merged. ``cred``: (user, password) for origin, not stored
        anywhere. ``keep_ours`` was a rule for conflicts up to 1.4.6. It is not asked any more.
        Never raises."""
        return self._exchange(True, cred, author, message,
                              (backup_dir, backup_name, backup_keep_free))

    def pull(self, cred=None, *, author=None, message: str = "Before pull",
             backup_dir: str = "", backup_name: str = "",
             backup_keep_free: int = 0) -> SyncResult:
        """``sync`` without the push."""
        return self._exchange(False, cred, author, message,
                              (backup_dir, backup_name, backup_keep_free))

    def _exchange(self, push: bool, cred, author, message: str, backup: tuple) -> SyncResult:
        did, what = self._begin(), "synced" if push else "pulled"
        try:
            did.message, did.ok = self._merge_and_push(push, cred, author, message, backup), True
        except Exception as exc:    # noqa: BLE001  # silent-ok: it is logged, and the app shows it
            why = self._failed(exc)
            did.message = why if why == GIT_MISSING else \
                f"Not {getattr(exc, 'what', '') or what}: {why}"
            (log.info if did.raced else log.warning)("project %s: %s", self.path, did.message)
        return self._end()

    def _merge_and_push(self, push: bool, cred, author, message: str, backup: tuple) -> str:
        """What ``sync`` and ``pull`` do; what there is to say about it. ``did`` has the rest."""
        if self.in_conflict():
            raise _Stop(_UNRESOLVED)
        if not self.remote_url():
            raise _Stop("no remote is set, add one first")
        from .gitput import _branch, _is_damaged
        if not _branch(self.path) and not _is_damaged(os.path.join(self.path, ".git", "HEAD")):
            raise _Stop("the project's folder is not on a branch (somebody has checked out an "
                        f'older state with git). Run "git checkout main" in {self.path} first.')
        self.drop_attributes_block()            # (a newer version's merge rules)
        self.init()
        self._clear_stale_lock()
        self._finish_merge()
        if backup[0]:
            ok, line = self.back_up(*backup, author=author, message=message)
            if not ok:
                raise _Stop(line, soon=self.did.raced)
            self.did.backup = line
        # (Where a working.json was versioned once, a colleague's commit takes it out. It must
        # not be deleted here with that: so it is taken out here first.)
        if self.is_dirty() or self.head() and self.ensure_ignore():
            self._commit_pending(message, author)
        self._put_late()
        if self.did.merged_again:               # with what the user has made of the old ones
            self._commit_pending(message, author)
        merged, refused = False, []
        for n in range(PUSHES):
            theirs = self._fetch(cred, quiet=push)
            merged |= self._merge(theirs, cred, author, message)
            came, head = len(self.did.pulled), self.head()
            note = "Merged." if merged else \
                f"{came} file{'s' if came > 1 else ''} arrived." if came else ""
            if not push:
                return note or ("Up to date." if theirs else "The remote is empty.")
            if theirs == head:
                return note or ("Up to date." if head else "Nothing to sync yet.")
            ok, said = self._remote_op("push", "-u", "origin", self.current_branch(),
                                       ok_msg="Pushed.", cred=cred, extra_env=_UNATTENDED_ENV)
            if ok:
                self.did.pushed = True
                return f"{note} Pushed.".strip()
            refused.append(theirs)
            if not outrun(said) or refused.count(theirs) > 2:       # (nobody was faster)
                raise _Stop(said, what="pushed")
            # All benches hear of a hub record in the same moment, and then commit and push:
            # who is random is not in step with the others the next time
            time.sleep(random.uniform(0.05, 0.3) * ((n + 1) // 2))
        raise _Stop("others were faster every time", what="pushed", soon=True)

    def _commit_pending(self, message: str, author) -> None:
        if self._commit(message, author) is None and self.last_error:
            raise _Stop(self.last_error, soon=self.did.raced)

    def _fetch(self, cred, quiet: bool) -> str:
        """The newest commit of origin's branch, "" when it has none yet. ``quiet``: nobody is
        there who could be asked for a password."""
        from .gitput import _is_damaged, flush_refs
        branch = self.current_branch()
        there = os.path.join(self.path, ".git", "refs", "remotes", "origin", *branch.split("/"))
        if _is_damaged(there):                  # (empty after a power cut: git cannot go on)
            os.remove(there)
        ok, said = self._remote_op("fetch", "origin", branch, cred=cred,
                                   extra_env=_UNATTENDED_ENV if quiet else None)
        flush_refs(self.path)
        if not ok:
            if _NO_REMOTE_REF.search(said):
                return ""
            raise _Stop(said)
        return self._git("rev-parse", "-q", "--verify", "FETCH_HEAD").stdout.strip()

    def _merge(self, theirs: str, cred, author, message: str) -> bool:
        """Merges the commit ``theirs`` and puts the result into the folder. Whether there was
        something to merge on both sides."""
        if not theirs or theirs == self.head():
            return False
        from . import gitmerge, gitput
        subject, did = self._fetched_merge_subject(), self.did
        self._whole_history(theirs, cred)
        me = author if author and author[0] and author[1] else None
        records = type(self).records
        with self.plumbing() as git:
            put = self._put(git)
            left = EDITED
            while True:
                if self.is_dirty():             # written since the last commit, or while it merged
                    self._commit_pending(message, author)
                note = self._record_note()
                plan = gitmerge.GitMerge(
                    git, records(self.path) if records is not None else (), me,
                    lambda files, named, note=note: _trailers_and(
                        self.record_line(note, files, below=named)),
                    subject).plan(self.head(), theirs, _this_bench())
                if not plan.how:
                    return False
                self._since = time.time()
                try:
                    self._took(put.put(plan, insist=not left))
                    break
                except gitput.Changed:
                    did.retried += 1
                    left -= 1
                except OSError:
                    if os.path.exists(put.journal):     # the rest follows (_finish_merge)
                        self._planned(plan)
                    raise
        self._planned(plan)
        if did.merged_again and self.is_dirty():        # an edit during the merge is in it now
            did.retried += 1
            self._commit_pending(message, author)
        return plan.how == "merge"

    def _whole_history(self, theirs: str, cred) -> None:
        """A clone made with ``--depth`` can lack the commit that both sides have in common."""
        if self.is_shallow() and self.head() \
                and self._git("merge-base", "HEAD", theirs, check=False).returncode:
            ok, said = self._remote_op("fetch", "--unshallow", "origin", cred=cred,
                                       extra_env=_UNATTENDED_ENV)
            if self.is_shallow():
                raise _Stop("this folder has only the newest part of the history, and the rest "
                            "could not be fetched" + ("" if ok else f" ({said})"))

    def _fetched_merge_subject(self) -> str:
        """The message git itself gives a merge of FETCH_HEAD: ``Merge branch 'main' of
        <url>``."""
        fetch_head = os.path.join(self.path, ".git", "FETCH_HEAD")
        r = self._git("fmt-merge-msg", "-F", fetch_head, check=False,
                      encoding="utf-8", errors="replace")
        text = (r.stdout or "").strip() if r.returncode == 0 else ""
        return text or f"Merge branch '{self.current_branch()}' of origin"

    # -- what was done (``did``) ----------------------------------------------------------
    def _begin(self) -> SyncResult:
        self.did = SyncResult(False, "")
        return self.did

    def _end(self) -> SyncResult:
        did = self.did
        # (a merge that was made anew, because somebody was faster, can do without a copy)
        did.copies = [c for c in dict.fromkeys(did.copies)
                      if os.path.lexists(os.path.join(self.path, c[1]))]
        did.behind = self.behind()
        return did

    def behind(self) -> dict:
        """The files that could not go into the folder yet, with their notes (behind.json). (Not
        those that are missing: the next sync puts them back.)"""
        return {rel: n for rel, n in gitnotes.behind(self.path).items() if n["kind"] != "missing"}

    def _planned(self, plan) -> None:
        """What a merge has found (``gitmerge.Plan``)."""
        did = self.did
        did.notes += [x for x in plan.notes if x not in did.notes]
        did.copies += plan.copies
        did.asked += [x for x in plan.asked if x not in did.asked]
        did.gone += [x for x in plan.gone if x not in did.gone]
        did.repaired += [x for x in plan.repaired if x not in did.repaired]
        did.renamed.update(plan.renamed)
        self._keep_aside(plan.aside)

    def _took(self, got) -> None:
        """What was put into the folder (``gitput.Report``, None: nothing)."""
        if got is not None:
            did = self.did
            did.copies += [(rel, copy, "") for rel, copy in got.copies]
            for name in ("pulled", "missing", "merged_again", "switch_off"):
                setattr(did, name, list(dict.fromkeys(getattr(did, name) + getattr(got, name))))
            self._keep_aside(got.aside)

    def _keep_aside(self, rows) -> None:
        """The bytes of files that could not be read, before nothing has them any more."""
        if rows:
            from .recordstate import RecordStore
            store = RecordStore(self.path)
            self.did.aside += [(rel, store.keep(rel, raw), why) for rel, raw, why in rows]

    def _failed(self, exc: Exception) -> str:
        """Why git's work has come to an end, for the user. ``did.raced`` when it can go on in
        a moment. The lock file goes that a git of ours has left."""
        if isinstance(exc, _Stop):
            self.did.raced = exc.soon
            return str(exc)
        if isinstance(exc, FileNotFoundError) and exc.filename in (None, "git"):
            return GIT_MISSING
        if isinstance(exc, subprocess.TimeoutExpired) or getattr(exc, "returncode", 0) < 0:
            self._drop_own_lock(self._since)
        if isinstance(exc, subprocess.TimeoutExpired):
            return f"git timed out after {exc.timeout:g} s"
        if isinstance(exc, OSError):
            # (Windows: a virus scanner has one of our own files open, for a moment)
            self.did.raced = isinstance(exc, PermissionError) or exc.errno == errno.EBUSY
            return (exc.strerror or str(exc)) + (f": {exc.filename}" if exc.filename else "")
        why = (_complaints(getattr(exc, "stderr", None)) or [str(exc)])[0]      # not its hints
        if ".lock" in why and "File exists" in why:
            self.did.raced, why = True, "another git program is working in this folder"
        return why

    def _remote_op(self, *args, ok_msg="", cred=None, extra_env=None):
        """One git command that talks to origin (fetch, push): ``(ok, what it said)``. It
        can take minutes, so never with the folder's lock held."""
        if not self.remote_url():
            return False, "No remote set — add one first."
        cargs, cenv = _credential_helper(cred)
        try:
            r = self._git(*cargs, *args, check=False, timeout=120, stoppable=True,
                          extra_env={**_ENGLISH, **(extra_env or {}), **cenv})
        except FileNotFoundError:
            return False, GIT_MISSING
        except subprocess.TimeoutExpired:
            return False, "Timed out (network or credentials?)."
        out = (r.stderr or r.stdout or "").strip()
        return (r.returncode == 0, out or ok_msg)

    @staticmethod
    def clone(url: str, dest: str, cred=None, allow_local: bool = False) -> str:
        """Clone a git URL to dest (raises on failure). For 'check out a shared
        project'. `url` is stored credential-free in the new clone's config; `cred`
        (username, password), if given, authenticates this one clone ephemerally —
        the token never lands in the clone's .git/config.

        The URL must pass wirecheck.check_remote_url (ValueError, and no git runs,
        if not): by default only network forms (http(s), ssh, scp-like), as a
        shared record's URL must be; `allow_local` also admits local paths and
        file://. URL and dest follow `--`, so neither can be read as an option."""
        url = check_remote_url(strip_credentials(url), allow_local=allow_local)
        cargs, cenv = _credential_helper(cred)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **cenv}
        r = run_hidden(["git", *_LONG_PATHS, *cargs, "clone", "--", url, dest],
                       capture_output=True, text=True, env=env, timeout=300,
                       stoppable=True)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "clone failed").strip())
        return dest

    def log(self, limit: int = 100) -> list:
        """Recent history: [{sha, author, time, message, notes}] (newest first). ``notes``: the
        lines below the message, without the trailers. A merge says there what it has done with
        what both sides had changed."""
        if not self.is_repo():
            return []
        try:
            out = self._git("log", "-z", f"-{int(limit)}", f"--pretty=format:{_FMT}",
                            check=False, encoding="utf-8", errors="replace").stdout
        except Exception:                       # noqa: BLE001
            return []
        rows = []
        for entry in out.split("\0"):
            p = entry.split("\x1f", 4)
            if len(p) == 5:
                rows.append({"sha": p[0], "author": p[1],
                             "time": int(p[2]) if p[2].isdigit() else 0, "message": p[3],
                             "notes": [ln for ln in p[4].splitlines()
                                       if ln.strip() and not _TRAILER.match(ln)]})
        return rows
