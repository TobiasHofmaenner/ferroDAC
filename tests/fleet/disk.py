"""The real ``RecordStore`` on a disk that behaves like the bad ones.

``Disk`` stands between the code and ``os`` for everything below one folder. It can

* cut the power before any step (a write, a flush, a rename, a deletion), and then leave on
  the disk only what must be there: what was flushed, of the rest nothing, everything, or
  any part of it;
* refuse to replace a file that another program holds open, as Windows does;
* be full;
* not tell "main" from "Main", as Windows does not.

Nothing in the code under test knows about it.
"""

from __future__ import annotations

import builtins
import errno
import os

from ferrodac.core import recordstate as S

from .sim import PowerCut


class Disk:
    """``with Disk(root) as d:`` patches ``os`` and ``open``. Counts the steps in ``steps``;
    ``cut_at``: the power goes before that one (0 is the next)."""

    def __init__(self, root, fold=False):
        self.root, self.fold = os.path.realpath(root) + os.sep, fold
        self.steps, self.cut_at, self.full = [], None, False
        self.held: set = set()              # these cannot be replaced or deleted
        self._real = {(m, n): getattr(m, n) for m, n in (
            (builtins, "open"), (os, "open"), (os, "fsync"), (os, "replace"), (os, "remove"),
            (os, "stat"), (os, "lstat"))}
        self._opened: dict = {}             # fd -> path, of what is opened for writing
        self.watch()

    def __enter__(self):
        for name in ("open", "fsync", "replace", "remove", "stat", "lstat"):
            setattr(os, name, getattr(self, "_os_" + name))
        builtins.open = self._open
        return self

    def __exit__(self, *_exc):
        for (module, name), real in self._real.items():
            setattr(module, name, real)

    # -- what is on the disk for sure
    def watch(self):
        """Everything that is there now is safe; from here on it counts."""
        self.safe = dict(self._files())     # path -> bytes, after a power cut now
        self.pending: list = []             # (folder, changes {path: bytes or None}): renames
        #                                     and deletions that no fsync has covered yet
        self.unsafe: dict = {}              # path -> written, and not flushed

    def put(self, path, data):
        """Somebody else writes a file, or deletes it (None), and has made sure of it."""
        if data is None:
            self._real[os, "remove"](path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with self._real[builtins, "open"](path, "wb") as fh:
                fh.write(data)
        self.safe[path] = data
        for _folder, change in self.pending:
            change.pop(path, None)

    def _files(self):
        for d, _dirs, names in os.walk(self.root):
            for n in names:
                path = os.path.join(d, n)
                if not os.path.islink(path):
                    with self._real[builtins, "open"](path, "rb") as fh:
                        yield path, fh.read()

    def _ours(self, path):
        """The path as a file system without upper and lower case finds it; "" for one that
        is none of our business."""
        if isinstance(path, int) or not os.path.abspath(path).startswith(self.root):
            return ""
        path = os.path.abspath(path)
        folder, name = os.path.split(path)
        if self.fold and os.path.isdir(folder):
            path = os.path.join(folder, next(
                (n for n in os.listdir(folder) if n.lower() == name.lower()), name))
        return path

    def _step(self, what, path):
        if self.cut_at is not None and self.cut_at <= 0:
            self.cut_at = None
            raise PowerCut
        self.steps.append((what, os.path.relpath(path, self.root)))
        if self.cut_at is not None:
            self.cut_at -= 1

    # -- the patched calls
    def _open(self, path, mode="r", *a, **k):
        p = self._ours(path)
        if p and any(c in mode for c in "wxa+"):
            if self.full:
                raise OSError(errno.ENOSPC, "No space left on device", p)
            self._step("write", p)
            if "+" not in mode:             # what is in it is safe only after a flush
                self.unsafe[p] = True
        fh = self._real[builtins, "open"](p or path, mode, *a, **k)
        self._opened[fh.fileno()] = p       # (numbers are used again)
        return fh

    def _os_open(self, path, *a, **k):
        fd = self._real[os, "open"](path, *a, **k)
        self._opened[fd] = self._ours(path)
        return fd

    def _os_fsync(self, fd):
        path = self._opened.get(fd, "")
        if not path:
            return self._real[os, "fsync"](fd)
        self._step("flush", path)
        if os.path.isdir(path):
            for p in [p for p in self.pending if p[0] == path]:
                self.safe.update(p[1])
                self.pending.remove(p)
        else:
            self.unsafe.pop(path, None)
            with self._real[builtins, "open"](path, "rb") as fh:
                self.safe[path] = fh.read()

    def _os_replace(self, src, dst):
        a, b = self._ours(src), self._ours(dst)
        if not b:
            return self._real[os, "replace"](src, dst)
        if b in self.held:
            raise PermissionError(errno.EACCES, "open in another program", b)
        self._step("rename", b)
        self._real[os, "replace"](a or src, b)
        if a in self.unsafe:                # renamed before it was flushed: the classic way
            now = b""                       # to find an empty file after a power cut
        else:
            with self._real[builtins, "open"](b, "rb") as fh:
                now = fh.read()
        self.pending.append((os.path.dirname(b), {b: now, a: None}))

    def _os_remove(self, path, **k):
        p = self._ours(path)
        if not p:
            return self._real[os, "remove"](path, **k)
        if p in self.held:
            raise PermissionError(errno.EACCES, "open in another program", p)
        if os.path.lexists(p):
            self._step("delete", p)
        self._real[os, "remove"](p, **k)
        self.pending.append((os.path.dirname(p), {p: None}))

    def _os_stat(self, path, **k):
        return self._real[os, "stat"](self.fold and self._ours(path) or path, **k)

    def _os_lstat(self, path, **k):
        return self._real[os, "lstat"](self.fold and self._ours(path) or path, **k)

    # -- after a power cut
    def power_back(self, kept="nothing", rng=None):
        """What is there when the PC starts again. ``kept``: what became of the steps that
        nobody had made sure of: "nothing", "everything", or "some", any of them (``rng``).
        Files that were being written are cut off."""
        after = dict(self.safe)
        for _folder, change in self.pending:
            if kept == "everything" or kept == "some" and rng.random() < .5:
                after.update(change)
        for path in self.unsafe:
            if kept != "nothing" and os.path.exists(path):
                with self._real[builtins, "open"](path, "rb") as fh:
                    raw = fh.read()
                after[path] = raw[:len(raw) // 2]
        there = dict(self._files())
        for path in there.keys() | after.keys():
            if there.get(path) != after.get(path):
                self.put(path, after.get(path))
        self.watch()


# --- the store of a simulated bench ------------------------------------------------------------

class DiskStore(S.RecordStore):
    """The real store with what ``MemStore`` offers the simulation: the files as somebody
    beside this module sees and changes them, files that are held open, power cuts."""

    def __init__(self, sim, disk, folder, files, notes):
        os.makedirs(os.path.join(folder, ".git"), exist_ok=True)
        super().__init__(folder)
        self.sim, self.disk, self.backup = sim, disk, False
        self.held, self.before_put, self.moved = {}, None, 0
        self.files = files
        for kind, data in notes.items():
            self.write(kind, data)

    @property
    def files(self) -> dict:
        there = ((rel, self._content(rel)) for rel in self._names())
        return {rel: raw for rel, raw in there if raw is not None}

    @files.setter
    def files(self, files: dict) -> None:
        have = self.files
        for rel in have.keys() | files.keys():
            if have.get(rel) != files.get(rel):
                self.disk.put(os.path.join(self.folder, rel), files.get(rel))

    @property
    def fuse(self):
        return self.disk.cut_at

    @fuse.setter
    def fuse(self, n) -> None:
        self.disk.cut_at = n

    def power_back(self) -> None:
        self.disk.power_back("some", self.sim.rng)

    def put(self, changes):
        if self.before_put:
            fn, self.before_put = self.before_put, None
            fn()
        self.disk.held = {os.path.join(self.folder, rel) for rel, until in self.held.items()
                          if until > self.sim.now}
        try:
            got = super().put(changes)
        finally:
            self.disk.held = set()
        self.moved += len(got.moved)
        return got

    def backed_up(self) -> bool:
        return self.backup
