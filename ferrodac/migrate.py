"""``ferroDAC --migrate --dry-run [--out FILE]``: what this version will find and do in the
data folder, written down for a person (DESIGN §8.2, the backup floor).

There is no command that migrates: ferroDAC backs a project up and commits what is
pending by itself, before the first sync of it. This lets somebody look beforehand.

**It writes nothing but the report.** So:

- no ``ProjectManager`` and no ``Project``: they heal, migrate and scrub as they load. The
  files are read here, by the same rules as there (which folders are projects, which copy
  of a project counts).
- git only through ``_Looker``: commands that read, and nothing that they would write or
  start on the side. The merge of the next sync is computed, and what that writes goes to a
  folder of its own (``_merge``).
- no log, no settings, no store, no lock, no window. Qt only says where Documents is.

It may run beside a running ferroDAC, and what lies in the folder can be anything. What
cannot be looked at is a line in the report, never a crash.

The Windows build has no console, so the file is the output; main.py and ``python -m
ferrodac`` start this before ``ferrodac.ui.app`` is imported.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import __version__
from .core import gitbase
from .core import recordmerge as R
from .core.gitbin import probe_git
from .core.gitmerge import TEXT_MAX, TYPED_MAX, Git, GitMerge, Plan, Refused
from .core.projectgit import (
    _MIN_BUNDLE_ESTIMATE,
    BACKUP_DIR,
    BACKUP_RELEASE,
    ProjectRepo,
    _complaints,
    _fmt_bytes,
)
from .core.projects import unsafe_project_dir
from .core.reserved import is_reserved_project_id
from .core.sharedstate import TYPED, classify, open_conflicts
from .core.sharedstate.text import read as read_json
from .core.wirecheck import contained, is_safe_id

TITLE = f"What ferroDAC {BACKUP_RELEASE} will find in your data folder"
WIDTH = 92
NAMES = 10                      # file names listed per project, then only their number
_CLIPS = (".mp4", ".mov", ".webm", ".mkv", ".tmp")     # what git never takes in
_GOOD_COPY = ("Put a good copy in its place (somebody who knows git can take one from the "
              "project's history)")


# -- git, only looking ------------------------------------------------------------------

class _Looker(ProjectRepo):
    """A clone that is looked at and not touched. ``git status`` alone would rewrite the
    index (``GIT_OPTIONAL_LOCKS``), and the user's git settings can make it start
    programs: a file monitor, hooks, and filters (git-lfs writes into ``.git`` when it is
    only asked whether a file changed). An incomplete clone would fetch what it lacks. And
    where ``.git`` is broken, git looks for another one in the folders above."""

    def __init__(self, path: str):
        super().__init__(path)
        above = {os.path.dirname(os.path.abspath(path)),
                 os.path.dirname(os.path.realpath(path))}
        self._env = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
                     "GIT_CEILING_DIRECTORIES": os.pathsep.join(sorted(above))}
        self._off = ["core.fsmonitor=false", f"core.hooksPath={os.devnull}",
                     "protocol.allow=never"]
        found = self._git("config", "-z", "--name-only", "--get-regexp", r"^filter\.",
                          check=False).stdout.split("\0")
        for name in sorted({key.rpartition(".")[0] for key in found if key}):
            self._off += [f"{name}.clean=", f"{name}.process=", f"{name}.required=false"]

    def _git(self, *args, extra_env=None, **kw):
        off = [arg for setting in self._off for arg in ("-c", setting)]
        return super()._git(*off, *args, extra_env={**self._env, **(extra_env or {})},
                            **{"timeout": 120, "encoding": "utf-8", "errors": "replace",
                               **kw})


# -- text -------------------------------------------------------------------------------

def _line(value) -> str:
    """Anything as part of one line: no line ends, no control characters, nothing that
    cannot be written as UTF-8."""
    return "".join(c if c.isprintable() else "�" if "\ud800" <= c <= "\udfff" else " "
                   for c in str(value)).strip()


def _when(utc) -> str:
    """The backup's time stamp (UTC) as this PC's local time, to the minute."""
    try:
        at = datetime.fromisoformat(str(utc).replace("Z", "+00:00")).astimezone()
    except (ValueError, OSError, OverflowError):
        return _line(utc or "an unknown day")
    return f"{at.day} {at:%B %Y, %H:%M}"


def _count(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _names(paths) -> str:
    """The first of them, and how many more there are."""
    said = ", ".join(_line(p) for p in paths[:NAMES])
    return said + (f" and {len(paths) - NAMES} more" if len(paths) > NAMES else "")


def _para(text: str, first: str = "", indent: str = "") -> list:
    """``text`` wrapped; paths and names stay in one piece."""
    return textwrap.wrap(text, WIDTH, initial_indent=first, subsequent_indent=indent,
                         break_long_words=False, break_on_hyphens=False) or [first]


def _why(exc: BaseException) -> str:
    """An exception in a person's words, as far as it has any."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "git did not answer in time"
    return _line(getattr(exc, "strerror", None)
                 or "; ".join(_complaints(getattr(exc, "stderr", None)))
                 or f"{type(exc).__name__}: {exc}")


# -- looking ----------------------------------------------------------------------------

@dataclass
class Found:
    """One project folder, and what is to be said about it: ``facts`` ``(label, text)``,
    ``todo`` ``(what is wrong, what to do)`` for a person. ``backup`` is "due", "taken",
    "none" (needed) or "" (not known), ``size`` about how much one that is due takes,
    ``first`` what it is made before and ``more`` what else there is to know about it."""
    path: str
    place: str                              # "list", "hub copy" or "projects folder"
    name: str = ""
    pid: str = ""
    facts: list = field(default_factory=list)
    todo: list = field(default_factory=list)
    backup: str = ""
    size: int = 0
    first: str = ""
    more: str = ""

    def __post_init__(self) -> None:
        self.name = self.name or os.path.basename(os.path.normpath(self.path)) or self.path

    def say(self, label: str, text: str) -> None:
        self.facts.append((label, text))

    def no_backup(self, why: str) -> None:
        self.backup = "none"
        self.say("Backup", f"none needed: {why}")


def _json(path: str) -> tuple:
    """``(document, "")`` or ``(None, why not)`` for a JSON file, ``(None, "")`` for one
    that is not there. One that was written just now may be read half: it is read again."""
    doc, why = None, ""
    for pause in (0.1, 0.5, 0):
        try:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode):
                return None, "it is not a file"
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return None, ""
        except (OSError, ValueError) as exc:
            doc, why, fresh = None, f"it cannot be opened: {_why(exc)}", True
        else:
            doc, why = read_json(raw)
            why = f"its content is damaged ({why})" if raw.strip() and why else \
                why and "it is empty"
            fresh = time.time() - st.st_mtime < 60
        if doc is not None or not fresh:
            break
        time.sleep(pause)
    return doc, why


def _meta(folder: str) -> tuple:
    """``_json`` of the folder's project.json, which ferroDAC reads more strictly than the
    other files: one that an editor gave a byte order mark is a broken one to it."""
    path = os.path.join(folder, "project.json")
    doc, why = _json(path)
    if doc is not None:
        try:
            with open(path, "rb") as fh:
                if fh.read(3) == b"\xef\xbb\xbf":
                    return None, ('an editor saved it as "UTF-8 with BOM", and it has to be '
                                  'plain UTF-8')
        except OSError:
            pass                                # gone meanwhile
    return doc, why


def _id(folder: str) -> str:
    doc, _why_not = _meta(folder)
    return doc["id"] if doc and isinstance(doc.get("id"), str) else ""


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _folders(data: str) -> tuple:
    """``(folders, cached, opened, why)``: the project folders here as ``(path, place)``,
    the ids of the hub copies in use, the folder ferroDAC works in per project
    (``{id: _key(path)}``), and why its list cannot be read ("" when it can).

    As ``ProjectManager`` (a test compares the two): the list in ``projects.json``, where
    the last folder with an id counts, and the hub copies of what is not in there. Without
    one project in the list also what lies in ``projects/``, except a folder of a project
    that has a hub copy: sharing left it behind, and nobody works in it any more."""
    reg, why = _json(os.path.join(data, "projects.json"))
    listed = (reg or {}).get("projects")
    listed = [p for p in listed if isinstance(p, str)] if isinstance(listed, list) else []
    copies = _below(os.path.join(data, "hub_cache"))
    cached = {pid: _key(p) for p in copies if (pid := os.path.basename(p)) == _id(p)
              and is_safe_id(pid) and contained(os.path.dirname(p), pid) is not None
              and not os.path.lexists(p + ".hidden")}
    found = [(p, "list") for p in listed]
    opened = {pid: _key(p) for p in listed if not unsafe_project_dir(p) and (pid := _id(p))}
    if all(is_reserved_project_id(pid) for pid in opened):
        for p in _below(os.path.join(data, "projects")):
            pid = _id(p)
            if pid in cached and not is_reserved_project_id(pid):
                continue
            if os.path.isfile(os.path.join(p, "project.json")):
                found.append((p, "projects folder"))
                opened.update({pid: _key(p)} if pid else {})
    found += [(p, "hub copy") for p in copies]
    once = {_key(p): (p, place) for p, place in reversed(found)}
    return list(reversed(once.values())), set(cached), {**cached, **opened}, why


def _below(folder: str) -> list:
    try:
        return [e.path for e in sorted(os.scandir(folder), key=lambda e: e.name)
                if e.is_dir()]
    except OSError:
        return []


def _question(entry) -> str:
    """An open question of a file (a ``_conflicts`` entry) as one line."""
    def text(v) -> str:
        said = "deleted" if v.get("deleted") else "keep it" if v.get("kept") else \
            json.dumps(v.get("value"), ensure_ascii=False, default=str)
        said = _line(said)
        by = ", ".join(_line(v[k]) for k in ("by", "bench") if v.get(k))
        return (said if len(said) <= 60 else said[:59] + "…") + (f" ({by})" if by else "")
    entry = entry if isinstance(entry, dict) else {}
    label = _line(entry.get("label") or entry.get("field") or "?")
    values = entry.get("values")
    said = [text(v) for v in values if isinstance(v, dict)] \
        if isinstance(values, list) else []
    return f"{label}: {' or '.join(said) or _line(entry.get('rule') or '?')}"


def _shared_files(f: Found) -> int:
    """Read every file of the project that ferroDAC merges, and say what is wrong or open
    in it. Returns the bytes git would hold of the folder (without clips)."""
    size = seen = bad = 0

    def closed(exc: OSError) -> None:
        if isinstance(exc, FileNotFoundError):      # gone since its name was read
            return
        f.todo.append((f"The folder {_line(exc.filename)} cannot be opened: {_why(exc)}.",
                       "See to it that your Windows or Linux user may read it."))
    for folder, dirs, files in os.walk(f.path, onerror=closed):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for name in sorted(files):
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, f.path).replace(os.sep, "/")
            if not name.lower().endswith(_CLIPS):
                try:
                    size += os.lstat(path).st_size
                except OSError:
                    pass                        # gone meanwhile
            kind = classify(rel)
            if kind.name != TYPED or kind.schema is None:
                continue
            doc, why = _json(path)
            seen += 1
            bad += bool(why)
            if why and rel != "project.json":           # (that one is said already)
                f.todo.append((f"{_line(rel)} cannot be read: {why}.",
                               f"{_GOOD_COPY}, or delete the file if nobody needs it."))
            if doc and (asked := [_question(e) for e in open_conflicts(kind.schema, doc)]):
                f.todo.append((
                    f"{_line(rel)}: people changed the same thing differently, and "
                    f"{_count(len(asked), 'question is', 'questions are')} still open. "
                    + "; ".join(asked) + ".",
                    "Set what is right in ferroDAC: that decides it."))
    f.say("Shared files", f"{seen} looked at, "
          + (f"{bad} cannot be read." if bad else "all can be read."))
    return max(size, _MIN_BUNDLE_ESTIMATE)


def _look(f: Found, data: str, shared: set, opened: dict, git: str) -> None:
    """Everything about one project. ``shared`` and ``opened``: see ``_folders``; ``git``:
    why git does not run."""
    if not os.path.isdir(f.path):
        f.say("Folder", _line(f.path))
        f.todo.append(("Its folder is not there.",
                       "If it lies on a drive or a network that is not connected: connect "
                       "it before you start ferroDAC, which otherwise takes the project off "
                       "its list. If you deleted it yourself, all is well."))
        return
    away = os.stat(f.path).st_dev != os.stat(data).st_dev
    f.say("Folder", _line(f.path) + ("  (another disk than the data folder)" if away
                                     else ""))
    doc, why = _meta(f.path)
    broken = (f"cannot be read: {why}" if why else "is missing" if doc is None else
              "does not say which project it is")
    doc = doc or {}
    f.pid = doc["id"] if isinstance(doc.get("id"), str) else ""
    f.name = isinstance(doc.get("name"), str) and _line(doc["name"]) or f.name
    if f.pid:
        f.facts.insert(0, ("ID", _line(f.pid)))
    hub = f.place == "hub copy"
    if unsafe_project_dir(f.path):
        f.say("Kind", "not used by ferroDAC: a system or home folder is no project.")
        return
    name = os.path.basename(f.path)
    if hub and (not is_safe_id(name) or contained(os.path.dirname(f.path), name) is None
                or f.pid not in ("", name)):
        f.say("Kind", "not used by ferroDAC: the folder does not have the name of the "
                      "project in it, or is a link to another place.")
        return
    if not f.pid:
        f.todo.append((f"ferroDAC cannot open it: its project.json {broken}.",
                       "Connect ferroDAC to the hub. If the project is still there, the hub "
                       "sends the file again; if not, somebody who knows git can take a good "
                       "copy from the project's history." if hub else f"{_GOOD_COPY}."))
        _shared_files(f)
        return
    if is_reserved_project_id(f.pid):
        f.say("Kind", "the Lab, which a newer ferroDAC made.")
        f.no_backup("this version neither opens nor syncs it.")
        return
    if hub and os.path.lexists(f.path + ".hidden"):
        f.say("Kind", "a copy of a hub project that was deleted on the hub, or removed "
                      "here.")
        f.no_backup("it is not synced any more.")
        return
    if (other := opened.get(f.pid, _key(f.path))) != _key(f.path):
        f.say("Kind", "the hub's copy of a project that you also have in a folder of your "
                      "own." if hub else "not used by ferroDAC: its list has another folder "
                                         "of the same project.")
        f.no_backup("ferroDAC works in your own folder." if hub else
                    f"ferroDAC works in {_line(other)}.")
        return
    repo = None if git else _Looker(f.path)
    remote = bool(doc.get("git_remote")) or bool(repo and repo.remote_url())
    f.say("Kind", "shared on the hub." if hub else
          "shared on the hub; this is your own copy of it." if f.pid in shared else
          "on this PC, and connected to a shared repository." if remote else
          "on this PC only.")
    # the first time something is merged into it, "" for never
    first = ("the first sync" if hub or f.pid in shared else
             "the first Pull (Project ▸ History…)" if remote else "")
    size = _shared_files(f)
    if repo is None:
        f.say("History", "not looked at, as git does not run.")
        return
    try:
        size = _history(f, repo, size, first)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        f.todo.append((f"git cannot look into this folder: {_why(exc)}.",
                       "ferroDAC cannot sync this project like that. Ask somebody who "
                       "knows git."))
        return
    _backup(f, repo, size, first)
    if f.backup in ("due", "taken") and repo.is_repo() and not repo.in_conflict():
        when = "Next Pull" if "Pull" in first else "Next sync"
        try:
            _merge(f, repo, when)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            f.say(when, f"cannot be looked at beforehand: {_why(exc)}.")


def _merge(f: Found, repo: _Looker, when: str) -> None:
    """What will be merged, copied and asked, as far as this PC has fetched. It is the merge
    that the sync computes, with what is not committed yet; but all that git writes for it,
    and that is objects, goes to a folder that is deleted in the end, however this ends."""
    def git_id(*what) -> str:
        return repo._git("rev-parse", "-q", *what, check=False).stdout.strip()
    theirs = git_id("--verify", f"refs/remotes/origin/{repo.current_branch()}")
    if not theirs:
        f.say(when, "nothing can be said yet: this PC has not fetched what the others have.")
        return
    with tempfile.TemporaryDirectory(prefix="ferrodac-", ignore_cleanup_errors=True) as folder, \
            Git(f.path, {**repo._env, "GIT_OBJECT_DIRECTORY": folder,
                         "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.join(
                             f.path, git_id("--git-path", "objects"))}) as git:
        for key, _is, value in (setting.partition("=") for setting in repo._off):
            git.config[key] = value
        records = _records(f.path)
        try:
            head = _with_changes(git, folder, git_id("--verify", "HEAD"),
                                 [path for _xy, path in repo._status()], records)
            plan = GitMerge(git, records, _ME).plan(head, theirs)
            for text in _planned(plan, git.tree(theirs)):
                f.say(when, text)
                when = ""
        except Refused as exc:
            f.todo.append((f"It cannot be synced: {_line(exc)}.".replace("..", "."),
                           "Send this report to whoever looks after ferroDAC."))


_ME = ("ferroDAC", "ferrodac@localhost")


def _records(folder: str) -> list:
    """The hub's record that this PC has taken in last, as the merge wants it."""
    try:
        rec = (_json(folder + ".applied")[0] or {})["record"]
        return [(rec["version"], R.hub_side(rec).at or 0.0, R.documents(rec))]
    except (KeyError, TypeError, ValueError, AttributeError):
        return []                               # none yet


def _with_changes(git: Git, folder: str, head: str, changed: list, records: list) -> str:
    """The commit that ferroDAC makes of what is not committed yet, before it merges; ``head``
    if there is nothing. A large file is not read here, and neither does the merge: something
    else stands for it."""
    small, large = [], []
    for rel in changed:
        try:
            st = os.lstat(os.path.join(git.path, rel))
        except (OSError, ValueError):           # deleted
            st = None
        if st and st.st_size > (TYPED_MAX if classify(rel).name == TYPED else TEXT_MAX):
            large.append((rel, st))
        elif not rel.endswith("/"):             # (that is a repository in the folder)
            small.append(rel)
    if not small and not large:
        return head
    env = {"GIT_INDEX_FILE": os.path.join(folder, "index")}
    git.cmd("read-tree", head or "--empty", env=env)
    git.cmd("update-index", "-z", "--add", "--remove", "--replace", "--stdin", env=env,
            data="".join(f"{rel}\0" for rel in small))
    ids = git.store([f"{st.st_size} {st.st_mtime_ns} {st.st_ino}".encode() for _r, st in large])
    git.cmd("update-index", "-z", "--add", "--replace", "--index-info", env=env, data="".join(
        f"100644 {sha}\t{rel}\0" for (rel, _st), sha in zip(large, ids, strict=True)))
    line = gitbase.record_line(records[0][0]) if records else ""
    return git.commit(git.line("write-tree", env=env), [head] if head else [],
                      f"Preview\n\nferroDAC-Version: {R.VERSION}\n{line}", _ME)


def _planned(plan: Plan, theirs: dict) -> list:
    """A merge in sentences, for the user."""
    copies = {copy for _rel, copy, _whose in plan.copies}
    new = {rel: after for rel, (_before, after) in plan.changed.items() if rel not in copies}
    if not plan.changed:
        return ["nothing new from the others, as far as this PC has fetched."]
    gone = [rel for rel, after in new.items() if after is None]
    merged = [rel for rel, after in new.items() if after and after != theirs.get(rel)]
    taken = [rel for rel, after in new.items() if after and after == theirs.get(rel)]
    out = [f"{_count(len(plan.changed), 'file')} will change here, as far as this PC has "
           "fetched."]
    if taken:
        out.append(f"As the others have {'it' if len(taken) == 1 else 'them'}: {_names(taken)}.")
    if merged:
        out.append(f"With the changes of both sides: {_names(merged)}.")
    if gone:
        out.append(f"Deleted, as the others did: {_names(gone)}.")
    if plan.repaired:
        out.append(f"What an older version had left out is put back: {_names(plan.repaired)}.")
    for each in (
            [f"{_line(rel)} is different on both sides and cannot be put together: "
             + ("theirs stays, and this PC's" if plan.first else "this PC's stays, and theirs")
             + f" is copied to {_line(copy)}." for rel, copy, _whose in plan.copies],
            [f"In {_line(rel)} both have changed the same: {_line(what)}. One of the two counts "
             "until somebody says which is right." for rel, what in plan.asked],
            [f"{_line(rel)} of one side cannot be read ({_line(why)}); the other one stays."
             for rel, _raw, why in plan.aside],
            [f"{_line(note)}." for note in plan.notes]):
        out += each[:NAMES]
        if len(each) > NAMES:
            out.append(f"And the same for {len(each) - NAMES} more.")
    return out


def _history(f: Found, repo: _Looker, size: int, first: str) -> int:
    """What git has to say; returns the bytes the backup will take, about."""
    if not repo.is_repo():
        if first:
            f.say("History", f"none yet. It begins before {first}, with all the files.")
        return size
    stopped = repo.in_conflict()
    if stopped:
        f.todo.append(("A merge was begun in this folder and never finished. The project "
                       "is not synced until it is.",
                       "Ask somebody who knows git to finish or undo it (git status in the "
                       "folder says how)."))
    changed = [p for _xy, p in repo._status()]
    if changed:
        f.say("Changes", f"{_count(len(changed), 'file')} changed since the last entry in "
              f"the project's history: {_names(changed)}."
              + (f" {'It is' if len(changed) == 1 else 'They are'} entered there before "
                 f"{first}." if first and not stopped else ""))
    size = repo._bundle_estimate()
    for p in changed:
        try:
            size += os.lstat(os.path.join(f.path, p)).st_size
        except (OSError, ValueError):
            pass                                # deleted: that is the change
    return size


def _backup(f: Found, repo: _Looker, size: int, first: str) -> None:
    note = repo.backup()
    at, bundle = _when(note.get("at")), note.get("bundle") or "?"
    if note and not note.get("head"):
        f.no_backup(f"the project was empty when it was first synced ({at}).")
    elif note:
        f.backup = "taken"
        f.say("Backup", f"made on {at}: {_line(bundle)}{_only_here(repo)}")
        if not (isinstance(bundle, str) and os.path.isfile(bundle)):
            f.todo.append((f"Its backup is gone: {_line(bundle)}.",
                           "The project itself is fine, but ferroDAC makes no second "
                           "backup. If somebody moved the file, note where it is now."))
    elif first and (why := repo.damage() and repo.damage()):    # (twice: git may be at
        # work in there, and only what stays is a complaint)
        f.say("Backup", "cannot be made.")
        f.todo.append((f"Part of its history is damaged on this PC: {_line(why)}. So its "
                       "backup cannot be made, and without one the project is not synced.",
                       "Ask somebody who knows git to repair it (git fsck in the folder "
                       "lists what is damaged)."))
    elif first:
        f.backup, f.size, f.first = "due", size, first  # (is there room: for all together)
        f.more = _only_here(repo)
    else:
        f.no_backup("nobody else changes this project.")


def _only_here(repo: _Looker) -> str:
    """What to add about the backup of a clone that cannot be made again from it."""
    return ("" if not repo.is_shallow() else
            " (It works only together with this folder, which holds just the newest part of "
            "the project's history: a shallow clone.)")


def look(data: str, git: "str | None" = None) -> tuple:
    """``(projects, things to do that belong to no project)`` of the data folder
    ``data``. ``git``: why git does not run ("" when it does; None: find out)."""
    folders, shared, opened, why = _folders(data)
    if git is None:
        probe = probe_git()
        git = "" if probe.ok else probe.error
    todo = []
    if why:
        todo.append((f"The list of your projects ({_line(os.path.join(data, 'projects.json'))}"
                     f") cannot be read: {why}. ferroDAC shows only those it finds in the "
                     "data folder.",
                     "Put a good copy of the file in its place before you start ferroDAC, "
                     "which then writes a new list. If you have none, add the folders of "
                     "your projects to ferroDAC again."))
    if git:
        todo.append((f"{_line(git)}. ferroDAC needs git for the history of the projects "
                     "and for their sync.", "Install git, or use the Windows release, "
                                            "which brings its own."))
    found = []
    for path, place in folders:
        f = Found(path, place)
        try:
            _look(f, data, shared, opened, git)
        except Exception as exc:                # noqa: BLE001 — a line in the report
            f.todo.append((f"It could not be looked at: {_why(exc)}.",
                           "Send this report to whoever looks after ferroDAC."))
        found.append(f)
    _room(found, data, todo)
    return sorted(found, key=lambda f: (not f.todo, f.name.lower(), f.path)), todo


def _room(found: list, data: str, todo: list) -> None:
    """The backups to come share the data folder's disk with the data store, which keeps
    some of it free (store/retention.py): one that does not fit stops the sync."""
    from .store.retention import FLOOR_BYTES, free_bytes
    due = [f for f in found if f.backup == "due"]
    need = sum(f.size for f in due)
    free = free_bytes(data)
    fits = free - need >= FLOOR_BYTES
    for f in due:
        f.say("Backup", f"will be made before {f.first}, about {_fmt_bytes(f.size)}. "
              + ("There is room for it." if fits or free - f.size >= FLOOR_BYTES else
                 "There is not enough room for it.") + f.more)
    if due and not fits:
        todo.append((
            f"There is not enough room for the backups on the disk of the data folder: "
            f"they need about {_fmt_bytes(need)}, {_fmt_bytes(free)} are free, and "
            f"{_fmt_bytes(FLOOR_BYTES)} of that are kept for the measurement data. A "
            "project without its backup is not synced.",
            f"Free about {_fmt_bytes(need + FLOOR_BYTES - free)} there."))


# -- the report -------------------------------------------------------------------------

def report(data: str, git: "str | None" = None) -> tuple:
    """``(text, how many things somebody has to do something about)``."""
    now = datetime.now()
    found, todo = look(data, git) if os.path.isdir(data) else ([], [])
    names = [f.name for f in found]
    things = [("", *t) for t in todo] + [
        (f.name + (f" ({_line(f.path)})" if names.count(f.name) > 1 else "") + ": ",
         *t) for f in found for t in f.todo]
    n = len(things)
    out = [TITLE, "=" * len(TITLE), "",
           "This is a preview. Nothing was changed.", "",
           f"Data folder  {_line(data)}",
           f"Looked at    {now.day} {now:%B %Y, %H:%M}, by ferroDAC {__version__}",
           "Result       " + ("Everything is fine. There is nothing you have to do."
                              if not n else
                              f"{_count(n, 'thing needs', 'things need')} your attention. "
                              "The list is at the end, under Summary."), ""]
    out += _para(f"From {BACKUP_RELEASE} on, when two people change the same file of a "
                 "project, ferroDAC puts both changes together; until now it kept one of "
                 "the two. Before it does so in a project for the first time, it makes a "
                 f"backup of that project by itself, in the folder {BACKUP_DIR} of the data "
                 "folder, so that there is a way back. You do not have to do anything for "
                 "that. Of a file that cannot be put together, a picture for example, one "
                 "version stays in its place and the other one is copied into the folder "
                 "conflicts of the project. Measured data is not touched by any of this.")
    head = f"Projects ({len(found)})"
    out += ["", "", head, "-" * len(head)]
    for f in found:
        out += ["", _line(f.name)]
        for what, _do in f.todo:
            out += _para(what, "  !  ", "     ")
        for label, text in f.facts:
            out += _para(text, f"     {label:<14}", " " * 19)
    if not found:
        out += ["", "There are none here."]
    out += ["", "", "Summary", "-------", ""]
    if things:
        out += ["Please see to this:", ""]
        for i, (whose, what, do) in enumerate(things, 1):
            out += _para(whose + what, f"{i:>3}. ", "     ") + _para(do, "     -> ", " " * 8)
            out.append("")
    due = [f for f in found if f.backup == "due"]
    taken, none = (sum(f.backup == k for f in found) for k in ("taken", "none"))
    if due:
        size = _fmt_bytes(sum(f.size for f in due))
        out += [f"- 1 project gets its backup by itself, about {size}." if len(due) == 1 else
                f"- {len(due)} projects get their backup by themselves, together about "
                f"{size}."]
    if taken:
        out += [f"- {_count(taken, 'project has its', 'projects have their')} backup "
                "already."]
    if none:
        out += [f"- {_count(none, 'project needs', 'projects need')} no backup."]
    if not n:
        out += ["- There is nothing you have to do."]
    return "\n".join(out) + "\n", n


ABOUT = (f"Nothing was changed. ferroDAC {BACKUP_RELEASE} needs no migration by hand: it "
         "backs a project up by itself, before it first syncs it.\n"
         "To see beforehand what it will find: ferroDAC --migrate --dry-run")


def _is_ours(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(TITLE)) == TITLE.encode()
    except OSError:
        return False


def _say(text: str) -> None:
    """Print where there is a console (a windowed exe has no stdout)."""
    if sys.stdout is not None:
        enc = sys.stdout.encoding or "ascii"
        print(text.encode(enc, "replace").decode(enc), flush=True)


def main(argv=None) -> int:
    """The command line. 0: nothing to do, 1: something needs attention, 2 (from
    argparse): a wrong command line, a report that cannot be written included."""
    from .datafolder import default_data_folder
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))     # (it tidies up, then)
    cli = argparse.ArgumentParser(prog="ferroDAC", allow_abbrev=False)
    cli.add_argument("--migrate", action="store_true", required=True,
                     help="with --dry-run: write down what this version will find and do")
    cli.add_argument("--dry-run", action="store_true", help="look only, change nothing")
    cli.add_argument("--out", metavar="FILE", help="the report (default: a new file in the "
                                                   "data folder)")
    args = cli.parse_args(argv)
    data = default_data_folder()
    out = os.path.abspath(args.out or os.path.join(
        data, f"ferroDAC-{BACKUP_RELEASE}-preview-{time.strftime('%Y%m%d-%H%M%S')}.txt"))
    if os.path.lexists(out) and not _is_ours(out):      # a slip: --out project.json
        cli.error(f"{out} exists and is not an earlier report: not overwritten")
    text, n = report(data) if args.dry_run else (f"{TITLE}\n\n{ABOUT}\n", 0)
    if args.dry_run or args.out or sys.stdout is None:
        try:
            if not args.out:
                os.makedirs(data, exist_ok=True)
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            cli.error(f"cannot write {out}: {_why(exc)}")
    _say(ABOUT if not args.dry_run else
         f"{_count(n, 'thing needs', 'things need') if n else 'Nothing needs'} your "
         f"attention. The report: {out}")
    return 1 if n else 0


if __name__ == "__main__":
    raise SystemExit(main())
