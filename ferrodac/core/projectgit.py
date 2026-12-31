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

The "backup floor" (DESIGN §8.2): before a release that merges differently merges
anything into a clone, the clone is backed up, once (``ProjectRepo.back_up``: a local tag
plus a verified ``git bundle --all`` in ``<data root>/pre-<BACKUP_RELEASE>/``, and copies
of the two files git does not hold). And every ``sync`` and ``pull`` first removes the
``# ferrodac begin`` … ``# ferrodac end`` block a newer ferroDAC writes into
``.git/info/attributes`` (``drop_attributes_block``), so a bench rolled back to this
version merges as this version again.

Files may be written while a ``sync`` runs (git runs on a worker). ``git merge`` itself
is not safe against that: it overwrites what is written in its first milliseconds. So
every merge holds the folder's lock (``core/projectlock``), and whoever takes that lock
to write is before the merge or after it. The user does not wait for git: what the GUI
writes beside a merge is committed too and the merge done again (``_merge_settled``), and
a commit never takes a file half read (``_stage``); DESIGN §8.2, "Written during a sync".

What is not in the folder is not always deleted. A commit leaves out the files that the last
merge could not put into the folder yet, and those that are gone though nobody has deleted them
(``core/gitnotes``); the next sync puts them there. And a commit of a hub project says which hub
record is in it (``ferroDAC-Record: 17``), so that a merge can tell which of two states is the
newer one (``core/gitbase``). DESIGN §8.2, "Missing is not deleted" and "The record in a commit".

Everything is defensive: git missing or a failure never raises into the app — a commit
just doesn't happen.
"""
from __future__ import annotations

import getpass
import json
import logging
from dataclasses import dataclass, field
import os
import re
import shutil
import socket
import subprocess
import time
import uuid

from . import gitnotes
from .gitbin import GIT_MISSING
from .proc import run_hidden
from .projectlock import project_lock
from .wirecheck import check_remote_url

log = logging.getLogger(__name__)

_FMT = "%H%x1f%an%x1f%at%x1f%s"          # sha, author, unix-time, subject (US-separated)

# .git entries that mean a merge / cherry-pick / revert / rebase is unfinished
_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                "rebase-apply")

# an index.lock this old is a crashed/killed git's leftover, not a live one's
_LOCK_STALE_S = 900

# The git commands of ours that write objects a branch then points to: flushed to the disk
# (gitmerge.safe), or a power cut leaves a branch without its files.
_WRITES = frozenset(("add", "commit", "merge", "fetch"))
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

# Files written during a sync (DESIGN §8.2, "Written during a sync"): a hub record, a
# rename, a document or a procedure's plot can land in the folder between the sync's
# commit and its merge, and git then refuses the merge.
RACE_TRIES = 3              # commit what was written and merge again, at most this often
SETTLE_QUIET_S = 0.25       # … once nothing was written for this long (a burst of hub
#                             records comes 10-80 ms apart), so no half-copied file goes in
SETTLE_MAX_S = 3.0          # … and not at all when the folder is still written after this
_STAGE_PAUSES = (0.01, 0.04, 0.12, 0.3)     # between the tries to stage files as they are
# … which are for records, layouts and documents. A file over this many bytes that keeps
# changing is an export or a copy being written into the folder: each try would hash,
# compress and store all of it once more, and the commit would hold a part of it anyway
RESTAGE_MAX = 4 << 20

# git's messages in English, whatever language the PC's git speaks (LC_ALL=C also
# switches LANGUAGE off): the patterns below read them
_ENGLISH = {"LC_ALL": "C"}
# How git says that a merge stopped before it began because files changed here:
# a changed file, an untracked one in the way, the plumbing's wording of the same
# (older git), and its own `stash create`, which every real merge runs first and which
# fails when a file changes while it is read
_CHANGED_HERE = re.compile(
    r"would be (?:overwritten|removed) by merge|would lose untracked files"
    r"|not uptodate\. cannot merge|stash failed", re.IGNORECASE)
# … and what a program holding a file open, a full disk, missing rights or a name this
# PC cannot create (a path over 260 characters on Windows) look like: never a reason to
# try again at once. Only a file that "exists" where git was about to create it is the
# race again: a record's rename landed there first
_FILE_TROUBLE = re.compile(
    r"unable to (?:unlink|write|rename)"
    r"|unable to create (?:file|symlink) [^\n]*$(?<!: file exists)"
    r"|permission denied|operation not permitted|invalid argument|no space left"
    r"|read-only file system|index\.lock", re.IGNORECASE | re.MULTILINE)
# a line git writes into a conflicted file
_MARKERS = re.compile(rb"^(?:<{7,}|>{7,}) ", re.MULTILINE)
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


def trailers() -> str:
    """The trailer block every app commit ends with: the ferroDAC version that
    wrote it and the bench (``bench_id``)."""
    from .. import __version__
    version = re.sub(r"\s+", " ", str(__version__)).strip() or "unknown"
    return f"ferroDAC-Version: {version}\nBench: {bench_id()}"


def with_trailers(message: str, record: str = "") -> str:
    """``message`` with the trailer block (``trailers``) appended as its own last
    paragraph — written into the message itself, not via ``git commit --trailer``,
    which older git (Linux distributions) lacks. ``git interpret-trailers`` and
    ``%(trailers)`` read them back. ``record``: one more line of the block, which hub
    record is in the commit (``ProjectRepo.record_line``)."""
    body = (message or "").rstrip() or "checkpoint"
    return f"{body}\n\n{trailers()}" + (f"\n{record}" if record else "")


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


def _copy_stamp() -> str:
    """``<host> <YYYY-MM-DD>``: names this machine's copy of a file a first sync
    replaced with origin's (see ``ProjectRepo.sync``)."""
    host = re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname() or "").strip("-.")
    return f"{host or 'this PC'} {time.strftime('%Y-%m-%d')}"


def _merged_note(kept: list, took: list, saved: list) -> str:
    """The message of a merge that resolved conflicts (``Merged (…).``)."""
    parts = []
    if kept:
        parts.append(f"kept this copy of {', '.join(kept)}")
    if took:
        part = f"took the hub's copy of {', '.join(took)}"
        if saved:
            part += f"; this PC's copy is saved as {', '.join(saved)}"
        parts.append(part)
    return f"Merged ({'; '.join(parts)})."


def hub_owned(relpath: str) -> bool:
    """Files a hub project does not own itself: the record files (``record_file``)
    are re-materialised from the hub's record (LWW by version), and every
    document's live text lives in its collaboration room, which rewrites the file
    on the next open. In a sync's merge conflict OUR copy of such a file is kept
    and the merge goes on; anything else is the user's work and a conflict there
    is reported, never auto-resolved."""
    return record_file(relpath) or _norm_rel(relpath).endswith(".md")


def keep_ours(relpath: str) -> bool:
    """The default conflict policy of ``ProjectRepo.sync``: a conflict in a file for
    which this is True is resolved with OUR copy and the merge is committed; any
    other conflict undoes the merge and is reported. True for the hub-owned files
    (``hub_owned``) and for everything under ``reports/`` — procedure outputs
    (``reports/procedures/<instance>/<event>/…``) are machine-produced from shared
    data and re-runnable (*Run again*), and two machines that ran the same
    instance on the same event (a *Build report* on both, two users clicking the
    same tag) must not block every later sync of the project. The side that
    merges last wins there and the other side fast-forwards to it, so both end
    with the same copy. The channel display names (``source_names.json``, a
    relabel two users may both edit) are kept the same way: a lost label is typed
    again, a blocked sync is not. A folder's FIRST sync (no history shared with
    origin) keeps ours only for the record files — see ``ProjectRepo.sync``."""
    if hub_owned(relpath):
        return True
    rel = _norm_rel(relpath)
    return rel.startswith("reports/") or rel == "source_names.json"


_DEFAULT_KEEP = keep_ours        # sync()'s parameter of the same name shadows the function


@dataclass
class SyncResult:
    """What ``ProjectRepo.sync`` did: ``pulled`` lists the paths origin's commits
    changed here, ``pushed`` says whether origin received anything, ``backup`` is
    the line on the backup this sync took first ("" when it took none). ``raced``: the
    folder was still being written after ``RACE_TRIES`` tries — nothing is wrong
    with the project or the hub, so the caller tries again in seconds;
    ``retried`` counts the times what was written meanwhile was committed and
    merged again."""
    ok: bool
    message: str
    pulled: list = field(default_factory=list)
    pushed: bool = False
    backup: str = ""            # what the backup this sync took says (once per clone)
    raced: bool = False
    retried: int = 0
    # What a merge found (core/gitmerge.py, core/gitput.py), for the user and for what follows:
    copies: list = field(default_factory=list)      # [(file, its copy in conflicts/, whose)]
    asked: list = field(default_factory=list)       # questions: both changed the same value
    aside: list = field(default_factory=list)       # files that could not be read, kept aside
    gone: list = field(default_factory=list)        # what the merge had to leave out
    behind: dict = field(default_factory=dict)      # {file: why it is not in the folder yet}
    missing: list = field(default_factory=list)     # gone, and nobody deleted them: put back
    repaired: list = field(default_factory=list)    # what an older ferroDAC had left out
    merged_again: list = field(default_factory=list)    # edited while the merge was made
    switch_off: list = field(default_factory=list)  # procedures that were changed: now off


@dataclass
class _Merge:
    """What the merges of one ``sync`` or ``pull`` met (``_merge_settled``)."""
    pulled: list = field(default_factory=list)     # paths origin's commits changed here
    retried: int = 0            # committed what was written meanwhile and merged again
    wrote: bool = False         # … and one of those commits had something to commit
    raced: list = field(default_factory=list)      # gave up: what is still being written
    error: str = ""             # gave up: why the commit in between failed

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
    record_note = None
    #: folder -> [(version, when published, {path: bytes})], the hub records this PC knows
    records = None

    def __init__(self, path: str):
        self.path = path
        # why the last commit() returned None because it FAILED or REFUSED (None after
        # a commit or a clean no-op); reset at the start of every commit()
        self.last_error = None
        # the files that the last commit() put into the folder, because it had to finish a
        # merge first that was only half there: whoever watches the files wants to know
        self.pulled: list = []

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

    def conflicted_files(self) -> list:
        """Paths with unresolved merge conflicts (empty when none, or on failure)."""
        try:
            return self._names("diff", "--name-only", "-z", "--diff-filter=U")
        except Exception:                       # noqa: BLE001
            return []

    def _names(self, *args) -> list:
        """The paths a git command prints with ``-z``, as they are. Without it git
        quotes every name that is not plain ASCII ("docs/Pr\\303\\274fbericht.md"), and
        no rule for a path (``keep_ours``, what the app reloads) recognised one: two
        edits of ``docs/Prüfbericht.md`` blocked the project's sync (2026-12-23)."""
        out = self._git(*args, check=False, encoding="utf-8", errors="surrogateescape")
        return [p for p in out.stdout.split("\0") if p]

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
            files = set()
            for pat in _UNTRACK:
                # git prints index paths as their stored bytes (always UTF-8 in Git for
                # Windows, normally UTF-8 on POSIX). Decode them as UTF-8, never with the
                # locale: the Windows ANSI code page garbles a non-ASCII name (the rm
                # below then misses it) or raises on an undefined byte, and either way
                # every later commit/pull fails. surrogateescape keeps any non-UTF-8
                # byte, so each name reaches git again exactly: as UTF-16 on Windows,
                # and via os.fsencode on POSIX.
                out = self._git("ls-files", "-c", "-i", "-z", "-x", pat,
                                encoding="utf-8", errors="surrogateescape").stdout
                files.update(f for f in out.split("\0") if f)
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

        A merge that is only half in the folder is finished first (``pulled``), or this fails:
        half of a merge must not be committed as somebody's own work. Files that are not in the
        folder yet, or missing there, are not committed as deleted (``_hold_back``). And
        without a project.json there is no commit at all: the folder is not what it was."""
        from .projects import unsafe_project_dir
        self.last_error, self.pulled = None, []
        reason = unsafe_project_dir(self.path)      # never git a system/home ROOT —
        if reason:                                  # `git add -A` would scan the whole tree
            log.warning("refusing git in unsafe project dir %s: %s", self.path, reason)
            self.last_error = f"unsafe project folder: {reason}"
            return None
        t0 = None
        try:
            self.init()
            self._clear_stale_lock()
            if self.in_conflict():
                self.last_error = _UNRESOLVED
                log.warning("not committing %s: %s", self.path, _UNRESOLVED)
                return None
            try:
                self.pulled = self._finish_merge()
            except OSError as exc:
                self.last_error = ("a merge is not in the folder completely yet: "
                                   f"{exc.strerror or exc}")
                log.warning("not committing %s: %s", self.path, self.last_error)
                return None
            if self._project_is_gone():
                self.last_error = "project.json is missing in the folder; nothing was committed"
                log.warning("not committing %s: %s", self.path, self.last_error)
                return None
            t0 = time.time()                    # a lock newer than this is our git's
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
        except FileNotFoundError:
            log.warning("git not installed — project history disabled")
            self.last_error = GIT_MISSING
            return None
        except subprocess.TimeoutExpired as exc:
            self._drop_own_lock(t0)
            self.last_error = f"git timed out after {exc.timeout:g} s"
            log.warning("project commit timed out in %s", self.path)
            return None
        except Exception as exc:                # noqa: BLE001 — never break the app
            log.warning("project commit failed in %s: %s", self.path, exc)
            if getattr(exc, "returncode", 0) < 0:   # killed: its lock is left behind
                self._drop_own_lock(t0)
            # git's own reason, minus its hints
            self.last_error = (_complaints(getattr(exc, "stderr", None)) or [str(exc)])[0]
            return None

    def _stage(self) -> list:
        """`add -A` until what is staged is what the files hold; then what is staged, as
        ``_status`` has it: [] when there is nothing to commit. git sizes a file and opens
        it in two steps, so one that is replaced in between is staged cut to its old
        length, and one that shrank fails the add ("short read") or kills git (over
        32 KB: it is mapped). The status shows such a file as changed since the add (and one created since as
        untracked): it is staged again after a short pause, a few times. A file some
        program never stops writing is then taken as it is, and one that only looks
        changed (nothing wrote it since the last look) costs one more add. A file over
        ``RESTAGE_MAX`` is staged once and left out of the further tries, its own and
        those another file causes: the next commit takes the rest of it."""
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
        return GitPut(git, self.path, Side(time.time(), bench=bench_id().partition("@")[2],
                                           version=VERSION))

    def _finish_merge(self) -> list:
        """Goes on with a merge that is only half in the folder (the app was closed, the power
        went); the files that it put there. Raises an OSError if it cannot go on now."""
        if not os.path.exists(gitnotes.path(self.path, "merge.json")):
            return []
        git = self.plumbing()
        try:
            done = self._put(git).finish()
            return done.pulled if done else []
        finally:
            git.close()

    def late(self) -> list:
        """Puts files into the folder that are not where the branch has them: the rest of a
        merge that was interrupted, files that another program had open, and files that were
        missing though nobody had deleted them. The ones that changed here. For the sync, and
        for a timer; cheap when there is nothing to do. Never raises: what does not work now is
        still noted, and tried again."""
        if not self.is_repo() or not (gitnotes.behind(self.path) or os.path.exists(
                gitnotes.path(self.path, "merge.json"))) or self.in_conflict():
            return []
        git, out = self.plumbing(), []
        try:
            put = self._put(git)
            for step in (put.finish, put.late):
                if done := step():
                    out += done.pulled
        except Exception as exc:                # noqa: BLE001 — never break the app
            log.warning("project %s: some files cannot be put into the folder yet: %s",
                        self.path, exc)
        finally:
            git.close()
        return list(dict.fromkeys(out))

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
                lost = gitnotes.missing(gone, marks | self._moved(git, gone, head), head)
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
        neither the last commit nor the hub's record has it. Never raises: the commit is made."""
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
                        if getattr(gitbase, "SAY_EXACT", False) else b""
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
        exact = getattr(gitbase, "SAY_EXACT", False)
        if note is not None and not any(map(travels, held)):
            deleted = gitnotes.marks(self.path) or ()
            if all(rel in files or rel in deleted for rel in _documents(note) if is_layout(rel)):
                same = (exact or below is not None) and not news(files, note["record"], True)
                if same or below is None:
                    return f"ferroDAC-Record: {note['version']}" + " exact" * (exact and same)
        return f"ferroDAC-Record: {below}" if below else ""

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
                if self.commit(message, author=author) is None and self.last_error:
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

    def pull(self, cred=None, *, recommit: str = "", author=None):
        """Pull origin/<branch> with an explicit policy that overrides the user's
        pull.rebase / pull.ff config: fast-forward when possible, else a merge commit
        (no rebase, no editor). If the merge conflicts it is undone (`merge --abort`)
        and the conflicting files are reported — the working copy is left as it was,
        never with conflict markers. Refused while a merge is already unresolved.

        Before fetching, the managed .gitignore is brought up to date (ensure_ignore)
        and, if that changed anything, committed as 'Stop versioning per-machine files'
        (with any other pending changes): once this side no longer tracks working.json,
        merging a remote commit that un-versions it cannot delete the local file.
        The ferroDAC block of a newer version is removed from .git/info/attributes
        first (``drop_attributes_block``), and a merge commit carries the version and
        bench trailers (``with_trailers``; the merge stops before its commit, which
        is then made with them, or undone if it fails).

        `recommit`: the message of the commit the caller made just before (the
        History dialog's 'Before pull'). With it, files written since then that make
        git refuse the merge are committed under that message (by `author`) and the
        merge is done again, as in `sync` (``_merge_settled``); without it the
        refusal is reported, for a caller that wants nothing committed.
        `cred` as in `push`. Returns (ok, message)."""
        if self.in_conflict():
            return False, "Unresolved merge — resolve it with git first; nothing pulled."
        if self.remote_url():                   # (no remote → _remote_op says so)
            try:
                if self.ensure_ignore() and self.commit(
                        "Stop versioning per-machine files") is None \
                        and self.last_error:
                    return False, f"Not pulled: {self.last_error}"
            except FileNotFoundError:
                return False, GIT_MISSING
            except subprocess.TimeoutExpired:
                return False, "Not pulled: git timed out updating .gitignore."
            except Exception as exc:            # noqa: BLE001 — never break the app
                log.warning("pull prep failed in %s: %s", self.path, exc)
                why = [ln.strip() for ln in str(getattr(exc, "stderr", None) or exc)
                       .splitlines() if ln.strip()]
                return False, ("Not pulled: could not update .gitignore"
                               + (f" ({why[0]})" if why else "") + ".")
        try:
            self.drop_attributes_block()
        except OSError as exc:
            return False, ("Not pulled: cannot remove the merge rules of a newer "
                           f"ferroDAC from .git/info/attributes ({exc}).")
        # not `git pull`: the folder's lock is for the merge, not for the network before it
        ok, fetched = self._remote_op("fetch", "origin", self.current_branch(),
                                      ok_msg="Up to date.", cred=cred, extra_env=_ENGLISH)
        if not ok:
            return False, fetched
        with project_lock(self.path).hold("git merge", slow=True):
            return self._merge_pulled(fetched, recommit, author)

    def _merge_pulled(self, fetched: str, recommit: str, author):
        """The second half of ``pull``: merge what it fetched, or leave everything as it
        was. ``fetched``: git's lines about the fetch, which the user is shown as well."""
        met = _Merge()

        def merge():
            # --no-commit: a merge that needs a commit stops before it, so the commit
            # below carries the trailers (a fast-forward makes no commit at all)
            return self._merge_or_stop("--ff", "--no-edit", "--no-commit")

        try:
            r = merge() if not recommit else self._merge_settled(
                merge, lambda: self.commit(recommit, author=author), met,
                self._incoming(self._merge_base()))
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("pull's merge failed in %s: %s", self.path, exc)
            ok, msg = False, f"Not pulled: {exc}"
        else:
            if r is None:
                return False, (f"Not pulled: {met.error}" if met.error else
                               self._raced_message("pulled", met.raced))
            ok = r.returncode == 0
            said = (r.stderr or ("" if ok else r.stdout) or "").strip()
            msg = "\n".join(part for part in (fetched, said) if part)
        if ok and self._merge_pending() and not self.conflicted_files():
            return self._commit_pending_merge(msg)
        if ok or not self.in_conflict():
            return ok, msg
        files = self.conflicted_files()
        self._abort_merge()                     # (a failure is reported just below)
        named = ", ".join(files)
        if self.in_conflict():
            return False, ("The pull stopped on a conflict" +
                           (f" in {named}" if named else "") +
                           " and it could not be undone automatically — resolve it "
                           "with git.")
        if named:
            return False, (f"Not pulled: your changes and the remote's both edit "
                           f"{named}. Nothing was changed.")
        last = msg.splitlines()[-1] if msg else ""
        return False, (f"Not pulled: the merge did not complete ({last}). "
                       "Nothing was changed.")

    def _merge_or_stop(self, *args):
        """``git merge <args> FETCH_HEAD`` with the time a big project needs. One that is
        stopped all the same leaves no index.lock behind: until that counts as stale,
        neither the undo nor a commit would work."""
        t0 = time.time()
        try:
            return self._git("merge", *args, "FETCH_HEAD", check=False, timeout=120,
                             extra_env=_ENGLISH)
        except subprocess.TimeoutExpired as exc:
            self._drop_own_lock(t0)
            return subprocess.CompletedProcess(
                exc.cmd, 128, "", f"fatal: git timed out after {exc.timeout:g} s")

    # -- files written during a sync (DESIGN §8.2, "Written during a sync") ----------
    def _settle(self) -> list:
        """Wait until nothing in the folder was written for ``SETTLE_QUIET_S``: what is
        committed next must not hold a file somebody is still writing. Returns the
        files still being written after ``SETTLE_MAX_S``, else []. (The git worker
        waits, never the GUI.)"""
        end = time.monotonic() + SETTLE_MAX_S
        seen, since = self._stamps(p for _xy, p in self._status()), time.monotonic()
        writing: list = []
        while time.monotonic() - since < SETTLE_QUIET_S:
            if time.monotonic() >= end:
                return writing or sorted(seen)
            time.sleep(0.05)
            now = self._stamps(p for _xy, p in self._status())
            if now != seen:
                writing = sorted(dict(now.items() ^ seen.items()))
                seen, since = now, time.monotonic()
        return []

    def _merge_base(self) -> str:
        """The last commit HEAD and FETCH_HEAD share, "" when there is none."""
        return self._git("merge-base", "HEAD", "FETCH_HEAD", check=False).stdout.strip()

    def _incoming(self, base: str) -> set:
        """The paths a merge of FETCH_HEAD may write here: what origin changed since
        ``base`` (``_merge_base``; every file it has when that is "")."""
        args = (("diff", "--name-only", "--no-renames", "-z", base, "FETCH_HEAD") if base
                else ("ls-tree", "-r", "--name-only", "-z", "FETCH_HEAD"))
        return set(self._names(*args))

    def _merge_settled(self, merge, commit, met: _Merge, incoming: set):
        """``merge()`` — one git merge of FETCH_HEAD, returning its CompletedProcess —
        done again when git refuses it because files changed here since the last
        commit: once the folder is quiet (``_settle``) they are committed
        (``commit()``: a sha, or None) and it runs again, up to ``RACE_TRIES`` times.
        Files among ``incoming`` (the paths the merge writes) that changed are looked
        for before git is asked at all.

        Looking first is not only quicker. A real merge that a newer git (seen with
        2.53) refuses is not without effect: git resets the folder to HEAD and puts
        back what its own stash held, so a file written after that stash was made is
        lost. Whatever was written during the fetch, the long part of a sync, is
        committed before any merge starts.

        The caller holds the folder's lock, from the look at the files to the end of
        the merge. It is let go only to wait for quiet, when no merge is in progress.

        A refusal is told by git's words (asked for in English) or, should a git word
        it differently, by a file it had to write that differs from the last commit
        now. When git refuses again right after a commit found nothing to commit and
        nothing is changed, or no try had anything to commit (something keeps a file
        different), nobody is writing: then, as after any other failure, the last
        CompletedProcess is returned as it is and nothing is tried again. The tries and
        whether one had something to commit are counted in ``met``, over both merges of
        a sync whose push was rejected: a write that meets the second merge after the
        first used the tries up is still this race, and not a failure.

        Returns the last merge's CompletedProcess; None when it gave up, with
        ``met.raced`` or ``met.error`` saying why."""
        idle = False                # the last commit found nothing to commit
        r = None                    # None: git was not asked yet
        while True:
            names: list = []
            if incoming and not idle:
                names = sorted(incoming.intersection(p for _xy, p in self._status()))
            if not names:
                r = merge()
                if r.returncode == 0 or self.in_conflict():
                    return r
                names = sorted(incoming.intersection(p for _xy, p in self._status()))
                if not self._refused_for_changes(r, names) or (idle and not names):
                    return r
            what = ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
            if met.retried >= RACE_TRIES:
                if r is not None and not met.wrote:
                    return r
                met.raced = names or ["files"]
                log.info("sync of %s: %s written again during the last of %d tries",
                         self.path, what or "files", RACE_TRIES)
                return None
            met.retried += 1
            log.info("sync of %s: %s written here during the sync; committing and "
                     "merging again (%d of %d)", self.path, what or "files",
                     met.retried, RACE_TRIES)
            with project_lock(self.path).let_go():
                writing = self._settle()
            if writing:
                met.raced = writing
                log.info("sync of %s: still being written after %g s: %s", self.path,
                         SETTLE_MAX_S, ", ".join(writing[:3]))
                return None
            idle = commit() is None
            met.wrote = met.wrote or not idle
            if idle and self.last_error:
                met.error = self.last_error
                return None

    @staticmethod
    def _refused_for_changes(r, names: list) -> bool:
        """Whether the failed merge ``r`` was refused because files changed here:
        git's own words, or a plain refusal (1: a fast-forward, 2: a real merge; 128
        is a fatal error) while ``names`` — files it had to write — are changed and
        nothing says a file could not be written."""
        said = f"{r.stderr or ''}\n{r.stdout or ''}"
        if _CHANGED_HERE.search(said):
            return True
        return bool(names) and r.returncode in (1, 2) and not _FILE_TROUBLE.search(said)

    @staticmethod
    def _raced_message(what: str, names: list) -> str:
        named = ", ".join(names[:3]) + (" and more" if len(names) > 3 else "")
        many = len(names) > 1 or names == ["files"]
        return f"Not {what}: {named} {'are' if many else 'is'} still being written here."

    def _merge_pending(self) -> bool:
        return os.path.exists(os.path.join(self.path, ".git", "MERGE_HEAD"))

    def _commit_pending_merge(self, msg: str):
        """Commit the clean merge a ``pull --no-commit`` stopped before, with git's
        own merge message plus the trailers; undo it if that fails. The commit gets
        the 120 s the ``git pull`` it used to run inside had; one that times out has
        its index.lock dropped first (``_drop_own_lock``), so the undo works and the
        clone is never left mid-merge. Returns pull's (ok, message): on success the
        fetch lines and "Merged the remote's changes." (not git's "stopped before
        committing" line)."""
        try:
            with open(os.path.join(self.path, ".git", "MERGE_MSG"), encoding="utf-8",
                      errors="replace") as fh:
                text = fh.read()
        except OSError:
            text = ""
        subject = "\n".join(ln for ln in text.splitlines()
                            if not ln.startswith("#")).strip()
        why, ours, t0 = "", None, None
        try:                                    # (any failure from here: undone below)
            subject = subject or f"Merge branch '{self.current_branch()}' of origin"
            ours = self.head()
            t0 = time.time()                    # a lock newer than this is our git's
            # the 120 s of the `git pull` this commit used to run inside
            r = self._git("commit", "-q", "-m", with_trailers(subject), check=False,
                          timeout=120)
            done = r.returncode == 0 and not self._merge_pending()
            if not done:
                lines = [ln.strip() for ln in (r.stderr or r.stdout or "").splitlines()
                         if ln.strip()]
                why = (lines or [""])[0]
        except subprocess.TimeoutExpired as exc:
            done = False
            # the killed git's index.lock would make `merge --abort` fail and leave
            # the clone mid-merge, refusing every later commit and sync
            self._drop_own_lock(t0)
            why = f"git timed out after {exc.timeout:g} s"
            log.warning("pull's merge commit timed out in %s", self.path)
            try:                    # killed after it wrote the commit: it is made
                done = ours is not None and not self._merge_pending() \
                    and self.head() not in ("", ours)
            except (OSError, subprocess.SubprocessError):
                done = False
        except (OSError, subprocess.SubprocessError) as exc:
            done = False
            why = str(exc)
            log.warning("pull's merge commit failed in %s: %s", self.path, exc)
        if done:
            # git's last line is its --no-commit status ("… stopped before
            # committing as requested", in the user's language): the commit is made
            # now, so that line goes and the fetch lines before it stay
            lines = [ln for ln in (msg or "").splitlines() if ln.strip()]
            return True, "\n".join([*lines[:-1], "Merged the remote's changes."])
        self._undo_merge([])
        if self.in_conflict():
            return False, ("The pull stopped before its merge commit and it could not "
                           "be undone automatically — resolve it with git.")
        return False, ("Not pulled: the merge could not be committed"
                       + (f" ({why})" if why else "") + ". Nothing was changed.")

    def head(self) -> str:
        """HEAD's sha, or "" before the first commit (or without a repo)."""
        if not self.is_repo():
            return ""
        out = self._git("rev-parse", "-q", "--verify", "HEAD", check=False)
        return out.stdout.strip() if out.returncode == 0 else ""

    def sync(self, cred=None, *, keep_ours=None, author=None,
             message: str = "Synced with hub", backup_dir: str = "",
             backup_name: str = "", backup_keep_free: int = 0) -> SyncResult:
        """Integrate with origin and publish, in one go: commit pending work (so the
        merge starts from a clean tree and nothing uncommitted can be lost), fetch,
        merge origin's branch (fast-forward when possible, else a merge commit — no
        rebase, no editor; unrelated histories are allowed, because a hub project's
        cache folder has history from before it had a remote), then push. A push
        origin rejects because it moved meanwhile is retried once after a fresh
        fetch + merge.

        Conflicts: a file for which ``keep_ours(relpath)`` is True (default: the
        module's ``keep_ours`` — the hub-owned files, every document and the
        procedure outputs under ``reports/``) is resolved with OUR version — the hub re-materialises it
        from its record, or the collaboration room rewrites it on the next open —
        and the merge is committed; any other conflict undoes the merge
        (``merge --abort``) and is reported with the file names, the working copy
        left exactly as it was, never with conflict markers.

        A FIRST sync — this folder's history and origin's share no commit (a hub
        cache folder that never had a remote, a bench that had no git) — keeps
        ours only for the record files (``record_file``, which the record rewrites
        anyway): this folder's README, documents, reports and channel names were
        made without the team's history (a starter README, a stale label), so for
        those ``keep_ours`` would push them over the team's copy. There origin's
        copy is taken and this folder's is saved beside it as
        ``<name> (copy from <host> <date>)<ext>`` (committed and published with the
        merge, so nothing is lost; an untouched starter README is not saved).

        Files written meanwhile (a hub record, a rename, a document): when git refuses
        the merge because of them they are committed too and the merge is done again
        (``_merge_settled``). A folder that keeps changing gives ``raced``: nothing
        failed, the caller tries again in seconds.

        The backup floor (DESIGN §8.2): every sync first removes the ferroDAC
        block a newer version wrote into ``.git/info/attributes``
        (``drop_attributes_block``). With ``backup_dir`` (the app passes
        ``<data root>/pre-1.5.0``, ``BACKUP_DIR``), the first sync of this clone since
        ``BACKUP_RELEASE`` commits pending work as usual and then backs it up
        (``back_up``, the bundle named after ``backup_name``, leaving
        at least ``backup_keep_free`` bytes free on that disk) before it fetches
        anything; if the backup fails, the sync stops there and says why (the next
        sync tries again). ``SyncResult.backup`` carries the line to
        show once. The merge commits carry the version and bench trailers
        (``with_trailers``). Never raises."""
        keep = _DEFAULT_KEEP if keep_ours is None else keep_ours
        backup = ""

        met = _Merge()
        missing: list = []                      # files that are gone, and nobody deleted them

        def result(ok, msg, pushed=False, **kw) -> SyncResult:
            # also of a sync that failed later: what it had merged is in the folder
            behind = {f: n["why"] for f, n in gitnotes.behind(self.path).items()
                      if n["kind"] != "missing"}
            return SyncResult(ok, msg, list(dict.fromkeys(met.pulled)), pushed,
                              backup=backup, retried=met.retried, behind=behind,
                              missing=missing, **kw)

        try:
            # inside the try: without git, remote_url() raises (FileNotFoundError)
            if self.in_conflict():
                return SyncResult(False, "Unresolved merge — resolve it with git first; "
                                         "nothing synced.")
            if not self.remote_url():
                return SyncResult(False, "No remote set — add one first.")
            try:
                self.drop_attributes_block()
            except OSError as exc:
                return SyncResult(False, "Not synced: cannot remove the merge rules of "
                                         f"a newer ferroDAC from .git/info/attributes "
                                         f"({exc}).")
            self.init()
            self._clear_stale_lock()
            if backup_dir:
                ok, line = self.back_up(backup_dir, backup_name, backup_keep_free,
                                        author=author, message=message)
                if not ok:
                    return SyncResult(False, f"Not synced: {line}")
                backup = line
            if self.is_dirty():
                if self.commit(message, author=author) is None and self.last_error:
                    return SyncResult(False, f"Not synced: {self.last_error}")
                met.pulled += self.pulled
            missing = [f for f, n in gitnotes.behind(self.path).items() if n["kind"] == "missing"]
            met.pulled += self.late()
            note = ""                                    # a conflict the merge resolved
            for attempt in (1, 2):
                ok, msg, remote_head = self._integrate(cred, keep, author, message, met)
                if not ok:
                    return result(False, msg, raced=bool(met.raced))
                if msg.startswith("Merged ("):
                    note = msg
                if remote_head and remote_head == self.head():
                    return result(True, note or "Up to date.")
                if not self.head():                      # nothing here, nothing there
                    return result(True, "Nothing to sync yet.")
                ok, msg = self._remote_op("push", "-u", "origin", self.current_branch(),
                                          ok_msg="Pushed.", cred=cred,
                                          extra_env=_UNATTENDED_ENV)
                if ok:
                    return result(True, f"{note} Pushed.".strip(), True)
                if attempt == 1 and _REJECTED.search(msg):
                    continue                             # origin moved: merge it, push again
                return result(False, f"Not pushed: {msg}")
            return result(False, "Not pushed: origin kept moving.")
        except FileNotFoundError:
            return result(False, GIT_MISSING)
        except subprocess.TimeoutExpired:
            return result(False, "Not synced: git timed out.")
        except Exception as exc:                # noqa: BLE001 — never break the app
            log.warning("project sync failed in %s: %s", self.path, exc)
            return result(False, f"Not synced: {exc}")

    def _integrate(self, cred, keep, author, message: str, met: _Merge):
        """fetch + merge origin's branch; (ok, message, origin's head or "" when the
        remote has no such branch yet). ``message``: of a commit of files written
        meanwhile. ``met`` gets the paths origin's commits changed and what
        ``_merge_settled`` had to do."""
        branch = self.current_branch()
        ok, msg = self._remote_op("fetch", "origin", branch, ok_msg="Fetched.", cred=cred,
                                  extra_env=_UNATTENDED_ENV)
        if not ok:
            if _NO_REMOTE_REF.search(msg):
                return True, "Remote is empty.", ""
            return False, f"Not synced: {msg}", ""
        with project_lock(self.path).hold("git merge", slow=True):
            return self._merge_fetched(keep, author, message, met)

    def _merge_fetched(self, keep, author, message: str, met: _Merge):
        """The second half of ``_integrate``, with the same results: merge what it
        fetched. Alone in the folder, from the first look at its files to the commit."""
        remote_head = self._git("rev-parse", "-q", "--verify", "FETCH_HEAD",
                                check=False).stdout.strip()
        if not self.head():                     # nothing committed here yet: the branch
            r = self._merge_or_stop("--ff-only")         # becomes origin's
            if r.returncode != 0:
                return False, f"Not synced: {(r.stderr or r.stdout).strip()}", remote_head
            met.pulled += self._changed_since("")
            return True, "Up to date.", remote_head
        pre = []
        if author and author[0] and author[1]:
            pre = ["-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}"]
        # a FIRST sync: nothing in common with origin (a cache folder that never had
        # a remote, a bench without git until now) — see sync(). An error counts
        # as first too: its policy is the one that never overwrites the team's copy
        base = self._merge_base()
        first = not base
        subject = self._fetched_merge_subject()
        before = ""                             # HEAD as the merge that ran last met it

        def merge():
            nonlocal before
            before = self.head()
            # -m: git's own merge message plus the trailers (--no-log: a merge.log
            # shortlog is in the subject already and must not land below them)
            return self._git(*pre, "merge", "--ff", "--no-edit", "--no-log",
                             "--allow-unrelated-histories", "-m", with_trailers(subject),
                             "FETCH_HEAD", check=False, extra_env=_ENGLISH)

        r = self._merge_settled(merge, lambda: self.commit(message, author=author), met,
                                self._incoming(base))
        if r is None:
            return False, (f"Not synced: {met.error}" if met.error else
                           self._raced_message("synced", met.raced)), remote_head
        if r.returncode == 0:
            met.pulled += self._changed_since(before)
            return True, "Merged.", remote_head
        if not self.in_conflict():
            # git's first error names the file; a real merge ends with "Merge with
            # strategy ort failed." below it, which says nothing
            lines = [ln.strip() for ln in (r.stderr or r.stdout or "").splitlines()
                     if ln.strip()]
            errors = [ln for ln in lines if ln.startswith(("error:", "fatal:"))]
            why = (errors or lines[-1:] or ["unknown reason"])[0]
            return False, (f"Not synced: the merge did not complete ({why}). "
                           "Nothing was changed."), remote_head
        files = self.conflicted_files()
        theirs = [f for f in files if not keep(f)]
        take = [f for f in files if keep(f) and not record_file(f)] if first else []
        if theirs or not files:
            self._abort_merge()
            named = ", ".join(theirs or files)
            if self.in_conflict():
                return False, ("The sync stopped on a conflict" +
                               (f" in {named}" if named else "") +
                               " and it could not be undone automatically — resolve it "
                               "with git."), remote_head
            return False, (f"Not synced: your changes and the hub's both edit {named}. "
                           "Nothing was changed."), remote_head
        kept = [f for f in files if f not in take]
        took: list = []
        saved: list = []
        try:
            for f in kept:                               # keep-ours: keep our copy
                if self._keep_newest(f):                 # … as of now, not of the commit
                    self._git("add", "--", f)
                elif self._git("checkout", "--ours", "--", f, check=False).returncode == 0:
                    self._git("add", "--", f)
                else:                                    # no copy of ours: we deleted it
                    self._git("rm", "-q", "-f", "--", f, check=False)
            stamp = _copy_stamp() if take else ""
            for f in take:                               # a first sync: theirs + our copy
                copy = self._take_theirs(f, stamp)
                if copy is None:                         # origin had no copy: ours stays
                    kept.append(f)
                    continue
                took.append(f)
                if copy:
                    saved.append(copy)
            # the resolution goes into the message (git's "# Conflicts:" list would
            # end up below the trailers), the trailers last
            note = _merged_note(kept, took, saved)
            self._git(*pre, "commit", "-q", "-m", with_trailers(f"{subject}\n\n{note}"),
                      check=False)
        except Exception:                        # a timeout, a full disk: never leave the
            self._undo_merge(saved)              # folder mid-merge (it would block every
            raise                                # later sync); sync() reports it
        if self.in_conflict():
            self._undo_merge(saved)
            return False, ("Not synced: the merge could not be completed. "
                           "Nothing was changed."), remote_head
        met.pulled += self._changed_since(before)
        return True, _merged_note(kept, took, saved), remote_head

    def _keep_newest(self, rel: str) -> bool:
        """Put our copy of the conflicted file ``rel`` in place of what the merge left
        there (git keeps that as AUTO_MERGE), unless a hub record or an edit rewrote
        the file since: that is our newest copy, and it stays. ``git checkout --ours``
        puts the older, committed copy over it. A file that still holds conflict
        markers is never taken for an edit, whatever a line-ending conversion makes of
        the comparison. False when git cannot tell (an older git keeps no AUTO_MERGE,
        a side deleted the file, it is a link or a program): then `checkout --ours`
        decides."""
        from .projects import put_file
        path = os.path.join(self.path, rel)
        left, ours = self._as_written(f"AUTO_MERGE:{rel}"), self._as_written(f":2:{rel}")
        try:
            if left is None or ours is None or os.path.islink(path) \
                    or os.stat(path).st_mode & 0o111 and os.name != "nt":
                return False
            with open(path, "rb") as fh:
                now = fh.read()
            if now == left:
                put_file(path, ours)
                return True
        except OSError:
            return False
        if _MARKERS.search(now):
            return False
        log.info("sync of %s: %s was written during the merge; keeping that copy",
                 self.path, rel)
        return True

    def _abort_merge(self) -> None:
        """``merge --abort`` that also works, and loses nothing, when files are written
        next to the conflict (a hub record between the merge and its undo).

        git refuses to undo a merge over a file it merged that was written since: the
        folder then stayed mid-merge, conflict markers in the user's file, every later
        commit and sync refused until somebody used git by hand. A *conflicted* file
        written since it resets without a word: that write was gone. So the conflicted
        files and the ones written since are staged as they are, what was written is
        remembered, and it is put back once the merge is undone. A write after the
        staging makes the file differ from what is staged: git refuses, and once the
        folder is quiet (``_settle``) the same is done again, ``RACE_TRIES`` times. The
        folder's lock stays held while it waits here: nobody who takes it may find the
        files of half a merge.

        Never raises; the caller asks ``in_conflict()`` whether the merge is gone (a
        file another program holds open can still keep it)."""
        conflicted: set = set()         # … when the undo began
        written: set = set()            # since the merge, by somebody else than git
        late: dict = {}                 # … and the bytes to put back (None: deleted)
        try:
            for n in range(1 + RACE_TRIES):
                if n:
                    self._settle()      # (still written after that: tried all the same)
                state = self._status()
                staged = {p for xy, p in state if xy[0] not in " ?"}
                unmerged = {p for xy, p in state if "U" in xy or xy in ("AA", "DD")}
                # (also one the merge deleted that is there again: "D " and "??")
                conflicted |= unmerged
                written |= {p for xy, p in state
                            if xy[1] != " " and p in staged} - unmerged
                if conflicted | written:
                    # (plumbing: takes the names literally, and a file that is gone)
                    self._git("update-index", "--add", "--remove", "--",
                              *sorted(conflicted | written), check=False,
                              errors="replace")
                    try:
                        if unmerged:
                            written |= self._rewritten(unmerged)
                        late = {p: self._content(p) for p in written
                                if not os.path.islink(os.path.join(self.path, p))}
                    except OSError as exc:      # held by another program: nothing is
                        log.info("cannot undo the merge in %s yet: %s", self.path, exc)
                        continue                # undone that could not be put back
                self._git("merge", "--abort", check=False, errors="replace")
                if not self.in_conflict():
                    break
            else:                       # not undone: conflicts again, for whoever
                if conflicted:          # resolves them by hand
                    self._git("update-index", "--unresolve", "--", *sorted(conflicted),
                              check=False)
        except Exception as exc:                # noqa: BLE001 — the caller reports it
            log.warning("merge --abort failed in %s: %s", self.path, exc)
        for rel, raw in late.items():
            try:
                self._put_back(rel, raw)
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("%s: %s was written while a merge was undone and could not "
                            "be put back: %s", self.path, rel, exc)

    def _rewritten(self, conflicted) -> set:
        """Which of the ``conflicted`` files, staged as they are now, no longer hold what
        the merge left in them (its AUTO_MERGE tree). One with conflict markers in it
        is git's, whatever a line-ending conversion makes of the comparison. Empty
        when git cannot tell (an older git keeps no AUTO_MERGE)."""
        out = self._git("--literal-pathspecs", "diff-index", "--cached", "--name-only",
                        "--no-renames", "-z", "AUTO_MERGE", "--", *sorted(conflicted),
                        check=False, encoding="utf-8", errors="surrogateescape")
        differ = {p for p in out.stdout.split("\0") if p} if out.returncode == 0 else set()
        return {p for p in differ if not _MARKERS.search(self._content(p) or b"")}

    def _content(self, rel: str):
        """The bytes of the project's file ``rel``, None when there is none."""
        try:
            with open(os.path.join(self.path, rel), "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def _put_back(self, rel: str, raw) -> None:
        """``raw`` (None: no file) as the file ``rel`` again, in place of the last
        commit's copy that the undo of a merge put there. Anything else there now is a
        still newer write: that one stays."""
        from .projects import put_file
        undone, now = self._as_written(f"HEAD:{rel}"), self._content(rel)
        if now != undone or now == raw:
            return
        path = os.path.join(self.path, rel)
        if raw is None:
            os.remove(path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)   # (went with its last file)
            put_file(path, raw)
        log.info("%s: %s was written while a merge was undone; kept", self.path, rel)

    def _as_written(self, blob: str):
        """The bytes git writes into a file for ``blob`` (``<tree>:<path>``, line endings
        and filters applied), or None."""
        r = run_hidden(["git", "-C", self.path, "cat-file", "--filters", blob],
                       capture_output=True, timeout=120,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        return r.stdout if r.returncode == 0 else None

    def _fetched_merge_subject(self) -> str:
        """The message git itself gives a merge of FETCH_HEAD (``Merge branch 'main'
        of <url>``, from ``git fmt-merge-msg``), without the trailers."""
        fetch_head = os.path.join(self.path, ".git", "FETCH_HEAD")
        r = self._git("fmt-merge-msg", "-F", fetch_head, check=False,
                      encoding="utf-8", errors="replace")
        text = (r.stdout or "").strip() if r.returncode == 0 else ""
        return text or f"Merge branch '{self.current_branch()}' of origin"

    def _undo_merge(self, saved: list) -> None:
        """Back to the committed tree (``_abort_merge``: nothing of ours is lost) and
        drop the copies a first sync saved for it."""
        self._abort_merge()                              # (failed: the next sync says so)
        for c in saved:                                  # new files: ours is in HEAD
            try:
                os.remove(os.path.join(self.path, c))
            except OSError:
                pass

    def _take_theirs(self, rel: str, stamp: str):
        """A first sync's conflict on ``rel`` (the user's content): origin's copy
        wins and this folder's is saved beside it — unless it is the untouched
        starter README. Returns the saved copy's path ("" when none was saved), or
        None when origin had no copy to take (ours is kept then)."""
        from .projects import is_readme_starter
        ours = self._stage_blob(rel, 2)
        if self._git("checkout", "--theirs", "--", rel, check=False).returncode != 0:
            if self._git("checkout", "--ours", "--", rel, check=False).returncode == 0:
                self._git("add", "--", rel)
            return None              # (neither: the commit fails, the merge is undone)
        self._git("add", "--", rel)
        if ours is None or (_norm_rel(rel) == "README.md" and is_readme_starter(ours)):
            return ""
        copy = self._free_copy_path(rel, stamp)
        path = os.path.join(self.path, copy)
        with open(path, "xb") as fh:
            try:
                fh.write(ours)
            except BaseException:
                fh.close()
                os.remove(path)                          # ours is still in HEAD
                raise
        self._git("add", "--", copy)
        return copy

    def _stage_blob(self, rel: str, stage: int):
        """The bytes of ``rel`` at merge stage ``stage`` (2 = ours, 3 = theirs), or
        None when that side has no such file."""
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        r = run_hidden(["git", "-C", self.path, "cat-file", "blob", f":{stage}:{rel}"],
                       capture_output=True, env=env, timeout=120)
        return r.stdout if r.returncode == 0 else None

    def _free_copy_path(self, rel: str, stamp: str) -> str:
        """``dir/<stem> (copy from <stamp>)<ext>`` for ``rel``, numbered if taken."""
        rel = _norm_rel(rel)
        folder, _, base = rel.rpartition("/")
        stem, ext = os.path.splitext(base)               # (".hidden" is all stem)
        n = 1
        while True:
            tag = f"copy from {stamp}" + (f" {n}" if n > 1 else "")
            cand = f"{folder}/{stem} ({tag}){ext}" if folder else f"{stem} ({tag}){ext}"
            if not os.path.lexists(os.path.join(self.path, cand)):
                return cand
            n += 1

    def _changed_since(self, before: str) -> list:
        """Paths that differ between commit `before` ("" = nothing) and HEAD."""
        head = self.head()
        if not head or head == before:
            return []
        return self._names(*(("diff", "--name-only", "-z", before, head) if before
                             else ("ls-files", "-z")))

    def _remote_op(self, *args, ok_msg="", cred=None, extra_env=None):
        """One git command that talks to origin (fetch, push): ``(ok, what it said)``. It
        can take minutes, so never with the folder's lock held."""
        if not self.remote_url():
            return False, "No remote set — add one first."
        cargs, cenv = _credential_helper(cred)
        try:
            r = self._git(*cargs, *args, check=False, timeout=120, stoppable=True,
                          extra_env={**(extra_env or {}), **cenv})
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
        """Recent history: [{sha, author, time, message}] (newest first)."""
        if not self.is_repo():
            return []
        try:
            out = self._git("log", f"-{int(limit)}", f"--pretty=format:{_FMT}",
                            check=False).stdout
        except Exception:                       # noqa: BLE001
            return []
        rows = []
        for line in out.splitlines():
            p = line.split("\x1f")
            if len(p) == 4:
                rows.append({"sha": p[0], "author": p[1],
                             "time": int(p[2]) if p[2].isdigit() else 0, "message": p[3]})
        return rows
