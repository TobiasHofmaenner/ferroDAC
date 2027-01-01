"""GitOpQueue — project git operations off the GUI thread, one at a time per
repository (DESIGN §8.2 history, §21.3 tasks).

A project commit is a chain of git subprocesses (init/config/add/status/commit);
committing a folder that holds a large export (a 74 MB CSV) took over a second, and
it ran on the GUI thread, freezing the window at every boundary commit. TaskRunner
exclusivity cannot serialize git on its own: it does not queue, and "supersede"
cannot stop a git subprocess that is already running, so two gits would race on
`.git/index.lock`. This queue keeps one FIFO per repository (keyed by its absolute
path): one op in flight, the rest waiting their turn. Different repositories run
concurrently.

* `commit()` requests merge while they wait: a commit request joins the LAST queued
  op when that is a commit not yet started. One `add -A` then records all their
  changes under `first (+N more: second; third)` (cut to MAX_MESSAGE characters), and
  each caller's `on_done(sha, err)` fires once with that commit's result.
* `run()` queues any other git op (push, pull, a dialog's checkpoint) as `fn(repo)`,
  in FIFO order with the commits. It is never merged, and a commit queued after it
  never merges into a commit queued before it.

Threading: call every method on the GUI thread. The work runs on the runner's worker
threads and touches only the repo it is given (the work never calls `ctx.check()`, so
a shutdown cancel still lets an in-flight op deliver its result); callbacks run on the
GUI thread. `shutdown()` drops the ops not yet started: the next commit's `add -A`
records whatever they would have.

A commit can change files of the project: it finishes a merge that was interrupted first.
`on_did(path, SyncResult)` hears of that, before the commit's own callbacks.
"""
from __future__ import annotations

import logging
import os
from collections import deque
from typing import Any

from qtpy.QtCore import QTimer

from ..core.projectgit import ProjectRepo

log = logging.getLogger("ferrodac.gitqueue")

RETRY_MS = 250          # the runner refused an op (the repo's lane still held): retry
MAX_MESSAGE = 200       # a merged commit message is cut to this many characters


def coalesce_messages(msgs: list) -> str:
    """One commit message for merged commit requests: the first message plus
    ` (+N more: …)` listing the others, cut to MAX_MESSAGE characters."""
    if len(msgs) == 1:
        return msgs[0]
    text = f"{msgs[0]} (+{len(msgs) - 1} more: {'; '.join(msgs[1:])})"
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE - 1] + "…"


class _Commit:
    """A queued commit; absorbs later commit requests until it starts."""

    def __init__(self, message, author, on_done):
        self.msgs = [message]
        self.author = author
        self.callbacks = [on_done] if on_done is not None else []


class _Run:
    """A queued `fn(repo)` git op."""

    def __init__(self, fn, title, why, on_done, on_error):
        self.fn = fn
        self.title = title
        self.why = why
        self.on_done = on_done
        self.on_error = on_error


def _call(cb, *args) -> None:
    try:
        cb(*args)
    except Exception:                            # noqa: BLE001 — never stall the queue
        log.exception("git op callback failed")


class GitOpQueue:
    """Per-repository FIFO of git ops run on a TaskRunner. GUI thread only."""

    def __init__(self, runner, repo_factory=ProjectRepo):
        self._runner = runner
        self._repo_factory = repo_factory        # path -> repo (called on the worker)
        self._queues: dict[str, deque] = {}      # repo path -> ops not yet started
        self._busy: set[str] = set()             # repo paths with an op in flight
        self._timers: set[str] = set()           # repo paths with a drain scheduled
        self._closed = False
        self.on_did: Any = None                  # (repo path, SyncResult), see the module

    @staticmethod
    def _key(path: str) -> str:
        return os.path.abspath(path)

    def commit(self, path: str, message: str, *, author=None, on_done=None) -> None:
        """Commit everything in the repo at `path` (stage all, commit if anything
        changed). `on_done(sha, err)` runs on the GUI thread: `sha` is the new commit
        or None (nothing to commit, refused or failed); `err` says why it failed or
        was refused, else None. A request merged into a waiting commit shares its
        result; the latest request's `author` is used."""
        if self._closed:
            return
        key = self._key(path)
        q = self._queues.setdefault(key, deque())
        if q and isinstance(q[-1], _Commit):
            op = q[-1]
            op.msgs.append(message)
            op.author = author
            if on_done is not None:
                op.callbacks.append(on_done)
        else:
            q.append(_Commit(message, author, on_done))
        self._drain(key)

    def run(self, path: str, fn, *, title: str, why: str = "", on_done=None,
            on_error=None) -> None:
        """Queue `fn(repo)` for the repo at `path`; it runs on a worker thread once
        every op queued before it has finished. `on_done(result)` / `on_error(msg)`
        run on the GUI thread (a failure without `on_error` is logged)."""
        if self._closed:
            return
        key = self._key(path)
        self._queues.setdefault(key, deque()).append(
            _Run(fn, title, why, on_done, on_error))
        self._drain(key)

    def busy(self, path: str | None = None) -> bool:
        """True while a git op for `path`'s repo is running or waiting (for any
        repo when `path` is None)."""
        if path is None:
            return bool(self._busy) or any(self._queues.values())
        key = self._key(path)
        return key in self._busy or bool(self._queues.get(key))

    def shutdown(self) -> None:
        """Window closing: drop every op not yet started (their callbacks never
        fire) and ignore later requests. An op in flight still finishes and
        reports; if it waits for a server, main() ends that wait a few seconds later
        (core/proc.stop_children_in)."""
        self._closed = True
        self._queues.clear()

    # -- internals (GUI thread) ----------------------------------------------
    def _work(self, key: str, op):
        """(work fn, title, why) for the runner. The work never calls ctx.check()."""
        factory = self._repo_factory
        if isinstance(op, _Commit):
            message, author = coalesce_messages(op.msgs), op.author

            def commit_work(_ctx):
                repo = factory(key)
                sha = repo.commit(message, author=author)
                return sha, repo.last_error, repo.did
            return (commit_work, "Saving project history",
                    "Committing the project's files to its history")
        fn = op.fn
        return (lambda _ctx: fn(factory(key))), op.title, op.why

    def _drain(self, key: str) -> None:
        """Start the next op for `key` unless one is already in flight."""
        if self._closed or key in self._busy:
            return
        q = self._queues.get(key)
        if not q:
            self._queues.pop(key, None)
            return
        op = q.popleft()
        work, title, why = self._work(key, op)
        self._busy.add(key)
        try:
            task = self._runner.run(
                work, title=title, why=why, exclusive=f"git:{key}", on_busy="reject",
                on_done=lambda res: self._finish(key, op, res, None),
                on_error=lambda msg: self._finish(key, op, None, msg))
        except RuntimeError:                     # the runner is shut down
            log.debug("git op dropped (task runner shut down): %s", key)
            self._busy.discard(key)
            self._queues.pop(key, None)
            return
        if task is None:                         # the runner still holds the lane
            self._busy.discard(key)
            q.appendleft(op)                     # keep its place: first in line
            self._drain_later(key, RETRY_MS)

    def _finish(self, key: str, op, result, error) -> None:
        """The runner delivered `op`'s result (or failure): fire its callbacks, free
        the repo and start the next op."""
        try:
            if isinstance(op, _Commit):
                sha, err, did = result if error is None else (None, error, None)
                if did is not None and self.on_did is not None and (did.pulled or did.behind):
                    _call(self.on_did, key, did)
                for cb in op.callbacks:
                    _call(cb, sha, err)
            elif error is None:
                if op.on_done is not None:
                    _call(op.on_done, result)
            elif op.on_error is not None:
                _call(op.on_error, error)
            else:
                log.warning("git op %r failed in %s: %s", op.title, key, error)
        finally:
            self._busy.discard(key)
            if self._queues.get(key):
                # next event-loop turn: the runner retires this op's task (freeing
                # its `git:` lane) after this callback returns
                self._drain_later(key, 0)
            else:
                self._queues.pop(key, None)

    def _drain_later(self, key: str, ms: int) -> None:
        if key in self._timers:
            return
        self._timers.add(key)

        def fire():
            self._timers.discard(key)
            self._drain(key)
        QTimer.singleShot(ms, fire)
