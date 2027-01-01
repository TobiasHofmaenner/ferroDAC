"""What git has stored of a project, read and written without the folder.

    with Git(folder) as git:
        git.commits("^" + base, head)       the commits of a range, oldest first
        git.tree(commit)                    {path: (mode, id)} of all its files
        git.blob(id, limit)                 the content of one of them
        git.store([bytes, ...])             contents -> their ids
        git.write_tree(files)               {path: (mode, id)} -> the id of a tree
        git.commit(tree, parents, text)     -> the id of a commit

Objects only: no file of the project, no index and no branch is touched, and what nobody
refers to in the end git forgets by itself. (``cmd`` can do more; gitput.py uses it.)

Only commands that git 2.30 has. Paths go through a pipe and never on the command line, and
so do ids where there can be many: Windows has room for 32,000 characters there. What the
user has set for git does not count where it would change the outcome: two benches that merge
the same two commits have to get the same.
"""

from __future__ import annotations

import functools
import heapq
import os
import queue
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from . import gitbase
from .proc import end, run_hidden, start_hidden
from .sharedstate.merge3 import numbers

PATIENCE = 120.0                # s: longer no command takes that only reads or writes objects
CACHE = 32 << 20                # bytes of small files that are remembered

Entry = tuple[str, str]         # of a file in a commit: (mode, id)
Files = Mapping[str, Entry]

_VERSION = re.compile(r"^ferroDAC-Version:[ \t]*(\S+)", re.MULTILINE)
_BENCH = re.compile(r"^Bench:[ \t]*(?:ferrodac@)?(\S+)", re.MULTILINE)
_ID = re.compile(r"\b[0-9a-f]{40}(?:[0-9a-f]{24})?\b")

#: variables that send git to another repository (those that git itself takes out when it
#: goes to one): a ferroDAC that was started from a hook of git has them
_ELSEWHERE = frozenset((
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_DIR", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE", "GIT_WORK_TREE"))
_ENV = {"LC_ALL": "C",                          # its messages, in English
        "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",     # nobody is there to ask
        "GIT_NO_REPLACE_OBJECTS": "1"}          # `git replace` is one PC's view of a history
_CONFIG = {
    "i18n.commitEncoding": "utf-8", "i18n.logOutputEncoding": "utf-8",
    "core.hooksPath": os.devnull, "core.fsmonitor": "false",    # starts nothing on the side
    "core.splitIndex": "false",                 # (its shared part would lie in .git)
    # A name that Windows or a Mac cannot have must not stop the merge for all others. So a
    # path is no danger only as long as nobody writes it into a folder: gitput.can_have.
    "core.protectNTFS": "false", "core.protectHFS": "false",
}


class Refused(Exception):
    """This repository cannot be merged by the app. The text is for the user."""


class GitFailed(subprocess.CalledProcessError):
    """A git command that failed; as text what git said about it."""

    def __str__(self) -> str:
        lines = [x.strip() for x in self.stderr.splitlines() if x.strip()] or ["failed"]
        return f"git {self.cmd}: " + next(
            (x for x in lines if x.startswith(("fatal:", "error:"))), lines[-1])


def damaged(sha: str) -> Refused:
    return Refused(f"a part of the history is damaged or missing ({sha})")


@functools.lru_cache(maxsize=8)
def _version(git: str) -> tuple:
    said = run_hidden([git, "--version"], capture_output=True, text=True, timeout=PATIENCE).stdout
    return tuple(map(int, re.findall(r"\d+", said)[:2]))


def safe(git: str = "git", many: bool = False) -> dict:
    """The settings with which this git has its objects on the disk before it says so. It does
    not by itself, and after a power cut a branch can point to a commit that is not there.

    ``many``: for a command that may write thousands (``add``). Before git 2.36 each object is
    flushed by itself, 4 ms and more, so there it stays as it is."""
    if _version(git) >= (2, 36):
        return {"core.fsync": "all", "core.fsyncMethod": "batch"}
    return {} if many else {"core.fsyncObjectFiles": "true"}


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple
    tree: str
    at: float
    by: str
    bench: str                  # who has no ferroDAC: the author's name
    version: "str | None"       # None: 1.4.0, or no ferroDAC
    record: "int | None"        # the hub record that is in it (gitbase.record_named)
    exact: bool


class Git:
    """One repository. ``env``: variables for every command (a dry run stores its objects
    elsewhere); ``git``: the program. Not for two threads at a time.

    What is damaged or missing in the history is ``Refused``, another failure ``GitFailed``,
    a git that does not come to an end ``subprocess.TimeoutExpired``."""

    def __init__(self, path: str, env: "dict | None" = None, git: str = "git"):
        self.path, self.git = path, git
        self.env = {**{k: v for k, v in os.environ.items() if k not in _ELSEWHERE},
                    **_ENV, **(env or {})}
        self.config = {**safe(git), **_CONFIG}
        self.last = subprocess.CompletedProcess((), 0, b"", b"")    # what cmd() ran last
        self.calls = 0                                              # processes so far
        self._readers: dict = {}
        self._kept: dict = {}
        self._room = CACHE

    def __enter__(self) -> "Git":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """End the processes that wait for questions. (A later question starts new ones.)"""
        while self._readers:
            self._readers.popitem()[1].close()

    # -- commands -------------------------------------------------------------------------
    def _line(self, config: dict, args: tuple) -> list:
        return [self.git, "-C", self.path, *(x for k, v in config.items()
                                             for x in ("-c", f"{k}={v}")), *args]

    def cmd(self, *args, data: "bytes | str | None" = None, check: bool = True, ok: tuple = (0,),
            env: "dict | None" = None, config: "dict | None" = None,
            timeout: float = PATIENCE) -> bytes:
        """What the command prints; ``last`` has the rest. ``ok``: the exit codes that are an
        answer; without ``check`` all are."""
        self.calls += 1
        self.last = run_hidden(
            self._line({**self.config, **(config or {})}, args),
            input=_bytes(data) if isinstance(data, str) else data, capture_output=True,
            env={**self.env, **(env or {})}, timeout=timeout, helpers=True)
        if check and self.last.returncode not in ok:
            said = self.last.stderr.decode("utf-8", "replace")
            if found := _ID.search(said):       # all ids here come from git itself
                raise damaged(found[0])
            raise GitFailed(self.last.returncode, args[0], self.last.stdout, said)
        return self.last.stdout

    def text(self, *args, **kw) -> str:
        return self.cmd(*args, **kw).decode("utf-8", "surrogateescape")

    def line(self, *args, **kw) -> str:
        return self.text(*args, **kw).strip()

    # -- reading --------------------------------------------------------------------------
    def blob(self, sha: str, limit: "int | None" = None) -> "bytes | None":
        """The content of a file; None when it is larger than ``limit`` (it is not read)."""
        raw = self._kept.get(sha)
        if limit is not None and (self.size(sha) if raw is None else len(raw)) > limit:
            return None
        if raw is not None:
            return raw
        raw = self._ask("--batch", sha)
        if len(raw) < CACHE // 16:
            self._room -= len(raw)
            if self._room < 0:
                self._kept.clear()
                self._room = CACHE - len(raw)
            self._kept[sha] = raw
        return raw

    def size(self, sha: str) -> int:
        return self._ask("--batch-check", sha)

    def _ask(self, how: str, sha: str) -> Any:
        """One process answers all questions of a kind. If it has died since the last one
        (somebody has ended it), another one is asked; if it dies of this one, the object is
        damaged."""
        for _ in range(2):
            reader = self._readers.get(how)
            if reader is None:
                self.calls += 1
                reader = self._readers[how] = _Reader(
                    self._line(self.config, ("cat-file", how)), self.env)
            try:
                return reader.ask(sha)
            except EOFError:
                self._readers.pop(how).close()
            except subprocess.TimeoutExpired:
                self._readers.pop(how).close()
                raise
        raise damaged(sha)

    def tree(self, commit: str) -> dict:
        """{path: (mode, id)} of all files; {} for no commit."""
        if not commit:
            return {}
        try:
            rows = self.text("ls-tree", "-r", "-z", "--full-tree", commit).split("\0")
        except GitFailed:                       # ("not a tree object" is all it says)
            raise damaged(commit) from None
        out = {}
        for row in rows:
            if row:
                meta, _tab, path = row.partition("\t")
                mode, _type, sha = meta.split(" ")
                out[path] = (mode, sha)
        return out

    def commits(self, *what: str) -> list:
        """Commits, oldest first, but parents before their children. ``what``: revisions, and
        options of ``git log``."""
        out = []
        for row in self.text(
                "log", "-z", "--no-show-signature", "--stdin",
                "--format=" + "%x01".join(("%H", "%P", "%T", "%at", "%ct", "%an", "%B")),
                *(x for x in what if x[:1] == "-"),
                data="".join(f"{x}\n" for x in what if x[:1] != "-")).split("\0"):
            if row.strip():
                sha, parents, tree, written, committed, by, text = \
                    row.lstrip("\n").split("\x01", 6)
                version, bench = _VERSION.search(text), _BENCH.search(text)
                out.append(Commit(
                    sha, tuple(parents.split()), tree, float(committed), by,
                    bench[1] if bench else by, version[1] if version else None,
                    *gitbase.record_named(text, float(written), float(committed))))
        return _in_order(out)

    def changes(self, commits: Iterable) -> dict:
        """``{commit id: {path: (entry before, entry after)}}``, against the first parent."""
        out: dict = {}
        parts = iter(self.text(
            "diff-tree", "--stdin", "-r", "--root", "--raw", "--no-abbrev", "--no-renames", "-z",
            data="".join(" ".join((c.sha, *c.parents[:1])) + "\n" for c in commits)).split("\0"))
        now: dict = {}
        for part in parts:
            if part.startswith(":"):
                modes = part[1:].split(" ")
                now[next(parts)] = tuple(
                    None if mode == "000000" else (mode, sha)
                    for mode, sha in zip(modes[:2], modes[2:4], strict=True))
            elif part:
                now = out[part] = {}
        return out

    # -- writing --------------------------------------------------------------------------
    def store(self, contents: list) -> list:
        """Their ids. (Many go through files, with one process for all.)"""
        if len(contents) == 1:
            return [self.line("hash-object", "-w", "--stdin", data=contents[0])]
        if not contents:
            return []
        with tempfile.TemporaryDirectory(prefix="ferrodac-") as folder:
            names = [os.path.join(folder, str(i)) for i in range(len(contents))]
            for name, raw in zip(names, contents, strict=True):
                with open(name, "wb") as fh:
                    fh.write(raw)
            return self.text("hash-object", "-w", "--no-filters", "--stdin-paths",
                             data="".join(f"{n}\n" for n in names)).split()

    def write_tree(self, files: Files) -> str:
        """A tree of exactly these files."""
        with tempfile.TemporaryDirectory(prefix="ferrodac-") as folder:
            env = {"GIT_INDEX_FILE": os.path.join(folder, "index")}
            self.cmd("update-index", "-z", "--index-info", env=env, data="".join(
                f"{mode} {sha}\t{path}\0" for path, (mode, sha) in sorted(files.items())))
            return self.line("write-tree", env=env)

    def commit(self, tree: str, parents: Iterable, message: str, who: "tuple | None" = None,
               env: "dict | None" = None) -> str:
        """``who``: (name, email), else as git is set up; ``env`` can say the rest."""
        me = {"user.name": who[0], "user.email": who[1]} if who else {}
        return self.line("commit-tree", tree, *(x for p in parents for x in ("-p", p)),
                         "-F", "-", data=message, config=me, env=env)


def _in_order(commits: list) -> list:
    """Parents before children, and what happened side by side by its time. In git's own
    order it depends on which side one asks for first."""
    known = {c.sha: c for c in commits}
    waits = {c.sha: len(known.keys() & set(c.parents)) for c in commits}
    children: dict = {}
    for c in commits:
        for parent in set(c.parents):
            children.setdefault(parent, []).append(c)
    ready = [(c.at, c.sha) for c in commits if not waits[c.sha]]
    heapq.heapify(ready)
    out = []
    while ready:
        sha = heapq.heappop(ready)[1]
        out.append(known[sha])
        for c in children.get(sha, ()):
            waits[c.sha] -= 1
            if not waits[c.sha]:
                heapq.heappush(ready, (c.at, c.sha))
    return out


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def old(version: "str | None") -> bool:
    """Whether a ferroDAC from before 1.5 made a commit (or none at all). It merged by git's
    lines, and left out of a file what it did not know."""
    return version is None or numbers(version) < (1, 5)


class _Reader:
    """A ``git cat-file`` that stays: a question on its input, the answer on its output.

    A thread reads the answers. So one that never comes (an object that an incomplete clone
    has to fetch first, without a network) is noticed, which a pipe on Windows cannot do."""

    def __init__(self, cmd: list, env: dict):
        self.cmd = cmd
        self.p = start_hidden(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
        self.stdin: Any = self.p.stdin
        self.stdout: Any = self.p.stdout
        self.answers: queue.SimpleQueue = queue.SimpleQueue()
        self.thread = threading.Thread(target=self._read, name="git cat-file", daemon=True)
        self.thread.start()

    def _read(self) -> None:
        try:
            while head := self.stdout.readline():
                said = head.split()             # id, type, size; or id, "missing"
                if len(said) != 3 or not said[2].isdigit():
                    self.answers.put(None)
                elif self.cmd[-1] == "--batch":
                    raw = self.stdout.read(int(said[2]))
                    if not self.stdout.read(1):     # it died in the middle of it
                        break
                    self.answers.put(raw)
                else:
                    self.answers.put(int(said[2]))
        except (OSError, ValueError):           # the pipe was closed
            pass
        self.answers.put(EOFError)

    def ask(self, sha: str) -> Any:
        try:
            self.stdin.write(sha.encode("ascii") + b"\n")
            self.stdin.flush()
        except OSError:
            raise EOFError from None
        try:
            answer = self.answers.get(timeout=PATIENCE)
        except queue.Empty:
            raise subprocess.TimeoutExpired(self.cmd, PATIENCE) from None
        if answer is EOFError:
            raise EOFError
        if answer is None:
            raise damaged(sha)
        return answer

    def close(self) -> None:
        """It ends by itself when its input does; if not, it is ended with what it started."""
        with suppress(OSError):                 # (it is dead already)
            self.stdin.close()
        try:
            self.p.wait(1.0)
        except subprocess.TimeoutExpired:
            end(self.p)
        self.thread.join(5.0)
        if not self.thread.is_alive():          # (else it would wait for that thread)
            self.stdout.close()
