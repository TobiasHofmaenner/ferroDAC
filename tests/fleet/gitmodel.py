"""Git, in memory: one branch on a server, a clone per bench, and two ways of merging.

``merge_146`` is what ``ProjectRepo.sync`` does up to 1.4.6: git's own text merge, and where
that fails our version is kept. ``merge_by_library`` is a **model** of core/gitmerge, with the
shipped rules (core/gitbase, core/recordmerge) on a history in memory. Numbers with it say
something about the rules, not about real git.
"""

from __future__ import annotations

import functools
import os
import subprocess
import tempfile

from ferrodac.core import gitbase
from ferrodac.core.gitmerge import merge_typed
from ferrodac.core.gitobjects import old
from ferrodac.core.sharedstate import Change, Side

ALL: list = []                          # every commit of the running world, oldest first


class Commit:
    """``mask``: itself and its ancestors as bits, which makes the questions below cheap.
    ``record``: the last record its folder had taken in; ``exact``: and nothing else."""

    def __init__(self, tree, parents, at, by, version, record=None, exact=False):
        self.tree, self.parents, self.at, self.by = tree, parents, at, by
        self.version, self.record, self.exact, self.n = version, record, exact, len(ALL)
        ALL.append(self)
        self.mask = 1 << self.n
        for p in parents:
            self.mask |= p.mask

    def has(self, other) -> bool:
        return bool(self.mask >> other.n & 1)


def _of(mask: int) -> list:
    return [c for c in ALL if mask >> c.n & 1]


def merge_base(a, b):
    """The newest common ancestor (a later commit is never an ancestor of an earlier)."""
    both = a.mask & b.mask
    return ALL[both.bit_length() - 1] if both else None


# --- as today --------------------------------------------------------------------------------

@functools.lru_cache(maxsize=20000)
def text_merge(base: bytes, ours: bytes, theirs: bytes) -> "bytes | None":
    """git merge-file: the merged text, None on a conflict."""
    with tempfile.TemporaryDirectory(prefix="gitmodel-") as d:
        paths = [os.path.join(d, n) for n in "obt"]
        for p, raw in zip(paths, (ours, base, theirs), strict=True):
            with open(p, "wb") as fh:
                fh.write(raw)
        r = subprocess.run(["git", "merge-file", "-p", "-q", *paths], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def merge_146(base: dict, ours: dict, theirs: dict) -> dict:
    out = {}
    for rel in sorted(base.keys() | ours.keys() | theirs.keys()):
        b, o, t = base.get(rel), ours.get(rel), theirs.get(rel)
        if o == t or t == b:
            got = o
        elif o == b:
            got = t
        else:
            got = text_merge(b or b"", o, t) if None not in (o, t) else None
            got = o if got is None else got     # checkout --ours, or git rm
        if got is not None:
            out[rel] = got
    return out


# --- by the library ----------------------------------------------------------------------------

_TYPED = gitbase.Typed(lambda raw: raw)


def merge_by_library(head, theirs, records, made: dict):
    """The files of ``theirs`` merged into those of ``head``, with the shipped rule for the
    base (core/gitbase). ``records``: [(version, documents)] that the bench knows. ``made``: when
    each one was published."""
    base = merge_base(head, theirs)
    btree = dict(base.tree if base is not None else {})
    lines = [_first_parents(c) for c in (head, theirs)]
    steps = [[gitbase.Step(c.at, c.record, c.exact, old(c.version)) for c in line]
             for line in lines]
    taken = [next((i for i, c in enumerate(line) if base and c.has(base)), None)
             for line in lines]
    records = dict(records)
    made = {n: made.get(n, 0.0) for n in records}
    for line, step in zip(lines, steps, strict=True):
        for n, at in gitbase.learnt(step, made).items():
            records.setdefault(n, line[at].tree)
    alone = (head.mask & ~theirs.mask, theirs.mask & ~head.mask)
    heard = None if base is None else gitbase.heard(*(
        [s for s, c in zip(step, line, strict=True) if mask >> c.n & 1]
        for step, line, mask in zip(steps, lines, alone, strict=True)))
    for rel in head.tree.keys() | theirs.tree.keys():
        o, t = head.tree.get(rel), theirs.tree.get(rel)
        if o != t:
            both = gitbase.side_by_side(*(gitbase.states(
                steps[i], [c.tree.get(rel) for c in lines[i]],
                {n: files.get(rel) for n, files in records.items()}, made, taken[i])
                for i in (0, 1)), heard)
            btree[rel] = _TYPED.base(rel, both, btree.get(rel))
    apart = [[c for c in _of(a.mask & ~b.mask) if len(c.parents) < 2]
             for a, b in ((head, theirs), (theirs, head))]
    return merge_typed({r: raw for r, raw in btree.items() if raw is not None}, head.tree,
                       theirs.tree, functools.cache(lambda i, rel: _side(apart[i], rel)))[0]


def _first_parents(c, most=400) -> list:
    line = []
    while c is not None and len(line) < most:
        line.append(c)
        c = c.parents[0] if c.parents else None
    return line[::-1]


def _side(commits, rel) -> Side:
    """Who changed one file: its newest change, and the oldest version that wrote it."""
    found = []
    for c in commits:
        before = c.parents[0].tree.get(rel) if c.parents else None
        if before != c.tree.get(rel):
            found.append((c, before, c.tree.get(rel)))
    if not found:
        return Side()
    last = found[-1][0]
    return Side(last.at, f"{last.n:08x}", last.by, last.by, min(
        (c.version for c, *_ in found), key=lambda v: tuple(map(int, v.split(".")))),
        changes=tuple(Change(c.at, f"{c.n:08x}", c.by, c.by, before=b, after=a)
                      for c, b, a in found))
