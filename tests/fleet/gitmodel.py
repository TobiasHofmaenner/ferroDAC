"""Git, in memory: one branch on a server, a clone per bench, and two ways of merging.

``merge_146`` is what ``ProjectRepo.sync`` does up to now: git's own text merge, and where
that fails our version is kept. ``merge_by_library`` is a **model** of what is planned: the
merge library on every file both sides changed. Numbers with it say something about the idea,
not about real git.
"""

from __future__ import annotations

import functools
import os
import subprocess
import tempfile

from ferrodac.core import recordmerge as R
from ferrodac.core.sharedstate import Change, Side, classify, dump
from ferrodac.core.sharedstate.text import read

ALL: list = []                          # every commit of the running world, oldest first


class Commit:
    """``mask``: itself and its ancestors as bits, which makes the questions below cheap.
    ``record``: the version of the last record its folder had taken in, if the commit says
    so (it does not today: the option ``trailer`` of the simulation tries it)."""

    def __init__(self, tree, parents, at, by, version, record=None):
        self.tree, self.parents, self.at, self.by = tree, parents, at, by
        self.version, self.record, self.n = version, record, len(ALL)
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

def merge_by_library(base, head, theirs, records: dict):
    """The base is looked up per file (``_common``): what came by record is committed on
    every bench by itself, so git's own merge base is often much older than what both sides
    have seen. ``records``: {version: documents} that the bench still knows."""
    btree = dict(base.tree if base is not None else {})
    mine, other = (_states(c, records) for c in (head, theirs))
    both = {r for *_s, r in mine if r is not None} & {r for *_s, r in other if r is not None}
    if both:                            # the last record both have taken in: from there on
        mine, other = (line[next(i for i, x in enumerate(line) if x[2] == max(both)):]
                       for line in (mine, other))
    for rel in head.tree.keys() | theirs.tree.keys():
        if head.tree.get(rel) != theirs.tree.get(rel):
            was = _common(rel, *([(files.get(rel), at) for files, at, _r in line]
                                 for line in (mine, other)))
            btree.pop(rel, None)
            if was is not None:
                btree[rel] = was
    lines = [[c for c in _of(c0.mask & ~base.mask) if len(c.parents) < 2]
             if base is not None else [] for c0 in (head, theirs)]
    return R.merge_trees(btree, head.tree, theirs.tree,
                         lambda rel: tuple(_side(line, rel) for line in lines))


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


def _states(head, records, most=60) -> list:
    """[(files, time, record)]: what one folder went through, oldest first (git log
    --first-parent). What two benches did side by side is no history of either, so not all
    commits since the merge base in the order of time."""
    line = []
    while head is not None and len(line) < most:
        line.append(head)
        head = head.parents[0] if head.parents else None
    out, last = [], None
    for c in reversed(line):
        if c.record is not None and c.record != last and c.record in records:
            out.append((records[c.record], c.at, c.record))
        last = c.record
        out.append((c.tree, c.at, None))
    return out


def _common(rel, ours, theirs):
    """The last state of one file that both folders have gone through, by its content.

    The two histories are laid side by side in order (the longest common line). "The newest
    of ours that they have, too" is wrong when somebody took his own addition back, because
    the file then says again what it said before. Of two equally long ones the last state
    that is the older one: the other was made after it. A file that is not there is a state.

    Compared without the questions, because a record does not carry those of project.json. If
    both have been through a state with the same questions, that one; else the base has none."""
    def line(versions):
        out = []
        for v, at in versions:
            key = None if v is None else _facts(rel, v)
            if out and out[-1][0] == key:
                out[-1][1].append(v)
            else:
                out.append((key, [v], at))
        return out
    a, b = line(ours), line(theirs)
    upto = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]      # of a[:i] and b[:j]
    ends = []
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            if x[0] == y[0]:
                upto[i + 1][j + 1] = upto[i][j] + 1
                ends.append((-upto[i][j], min(x[2], y[2]), i, j))
            else:
                upto[i + 1][j + 1] = max(upto[i][j + 1], upto[i + 1][j])
    if not ends:
        return None
    _n, _at, i, j = min(ends)
    if a[i][0] is None:
        return None
    mine, other = a[i][1], b[j][1]
    said = {_all(rel, v) for v in other}
    # (the longest: a folder's own file rather than what a record says of it)
    return next((v for v in reversed(mine) if _all(rel, v) in said), None) \
        or _without_questions(rel, max(mine + other, key=len))


@functools.lru_cache(maxsize=20000)
def _all(rel, raw):
    return tuple(sorted(R.facts(rel, raw).items())), tuple(sorted(R.questions(rel, raw).items()))


@functools.lru_cache(maxsize=20000)
def _facts(rel, raw):
    if rel == R.PROJECT:                # only what a record carries: the state of a record
        rec = R.record_of({rel: raw}, {}, 0)        # is compared with that of a folder
        raw = R.documents(rec)[rel] if rec["id"] else raw
    return tuple(sorted(R.facts(rel, raw).items()))


@functools.lru_cache(maxsize=20000)
def _without_questions(rel, raw):
    doc = read(raw)[0]
    if doc is None or "_conflicts" not in doc:
        return raw
    return dump(classify(rel), {k: v for k, v in doc.items() if k != "_conflicts"})
