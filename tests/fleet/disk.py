"""The real ``RecordStore`` on a disk that behaves like the bad ones.

``Disk`` stands between the code and ``os`` for everything below one folder. It can

* cut the power before any step (a write, a flush, a rename, a deletion), and then leave
  there what was flushed, and of the rest anything;
* refuse a step, once or from then on, as a full disk does;
* refuse to replace a file that another program holds open, as Windows does;
* not tell "main" from "Main", as Windows does not.

Nothing in the code under test knows about it.
"""

from __future__ import annotations

import builtins
import errno
import itertools
import os

from ferrodac.core import recordstate as S

from .sim import PowerCut


class Disk:
    """``with Disk(root) as d:`` patches ``os`` and ``open``. ``steps`` is what was done;
    ``cut_at``: the power goes before that one (0 is the next), ``refuse_at``: a range of
    steps that fail; ``before_step`` is called before each.

    ``ordered``: as on Windows, where a folder cannot be flushed, but no later rename or
    deletion is there without the earlier ones, nor what a file holds that was flushed
    after them (NTFS has one log for all of it)."""

    def __init__(self, root, fold=False, ordered=os.name == "nt"):
        self.root, self.fold, self.ordered = os.path.abspath(root) + os.sep, fold, ordered
        self.steps, self.cut_at, self.refuse_at, self.off = [], None, range(0), False
        self.before_step = lambda: None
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
        path = os.path.normpath(path)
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
        if isinstance(path, (int, bytes)) or not os.path.abspath(path).startswith(self.root):
            return ""
        path = os.path.abspath(path)
        folder, name = os.path.split(path)
        if self.fold and os.path.isdir(folder):
            path = os.path.join(folder, next(
                (n for n in os.listdir(folder) if n.lower() == name.lower()), name))
        return path

    def _step(self, what, path):
        if self.off or self.cut_at is not None and self.cut_at <= 0:
            self.cut_at, self.off = None, True
            raise PowerCut                  # and again for whatever wants to tidy up
        if self.cut_at is not None:
            self.cut_at -= 1
        self.before_step()
        self.steps.append((what, os.path.relpath(path, self.root)))
        if len(self.steps) - 1 in self.refuse_at:
            raise OSError(errno.ENOSPC, "No space left on device", path)

    # -- the patched calls
    def _open(self, path, mode="r", *a, **k):
        p = self._ours(path)
        if p and any(c in mode for c in "wxa+"):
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
        for p in [p for p in self.pending if p[0] == path or self.ordered]:
            self.safe.update(p[1])
            self.pending.remove(p)
        if not os.path.isdir(path):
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
    def _left(self, done, torn):
        """``done``: for each rename and deletion that nobody has made sure of, whether it is
        on the disk; ``torn``: whether half of each file that was being written is."""
        after = dict(self.safe)
        for (_folder, change), there in zip(self.pending, done, strict=True):
            if there:
                after.update(change)
        for path in self.unsafe if torn else ():
            if os.path.exists(path):
                with self._real[builtins, "open"](path, "rb") as fh:
                    raw = fh.read()
                after[path] = raw[:len(raw) // 2]
        return {path: raw for path, raw in after.items() if raw is not None}

    def outcomes(self):
        """All that can be there when the PC starts again, {path: bytes} each."""
        n = len(self.pending)
        for done in ([[i < k for i in range(n)] for k in range(n + 1)] if self.ordered
                     else itertools.product((False, True), repeat=n)):
            for torn in (False, True) if self.unsafe else (False,):
                yield self._left(done, torn)

    def power_back(self, files):
        """The PC starts again and finds ``files``."""
        there = dict(self._files())
        for path in there.keys() | files.keys():
            if there.get(path) != files.get(path):
                self.put(path, files.get(path))
        self.off = False
        self.watch()

    def power_back_somehow(self, rng):
        k, n = rng.randrange(len(self.pending) + 1), len(self.pending)
        self.power_back(self._left([i < k if self.ordered else rng.random() < .5
                                    for i in range(n)], rng.random() < .5))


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
        self.disk.power_back_somehow(self.sim.rng)

    def put(self, changes):
        if self.before_put:
            fn, self.before_put = self.before_put, None
            fn()
        self.disk.held = {os.path.normpath(os.path.join(self.folder, rel))
                          for rel, until in self.held.items() if until > self.sim.now}
        try:
            got = super().put(changes)
        finally:
            self.disk.held = set()
        self.moved += len(got.moved)
        return got

    def backed_up(self) -> bool:
        return self.backup
