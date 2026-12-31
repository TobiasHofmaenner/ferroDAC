"""three versions of a text -> one, by
lines. Pure Python: for the editor's save on the GUI thread, which must not start git, and for
what git's own merge calls a conflict.

    merge(base, ours, theirs)               None: both changed the same lines
    merge(…, favour_ours=True)              there ours counts (the editor)
    merge(…, both="ours")                   lines that both ADDED at one place: both stay,
                                            ours first
    typed_further(more, less, base)         one is the other, a moment later
"""
from __future__ import annotations

from difflib import SequenceMatcher

MOST = 20_000                   # lines; a longer text is not looked at in Python


def _hunks(base: list, new: list) -> list:
    """[(from, to, lines)]: what replaces base[from:to]."""
    lo = 0                              # (nearly all of it is the same: not worth comparing)
    while lo < min(len(base), len(new)) and base[lo] == new[lo]:
        lo += 1
    hi = 0
    while hi < min(len(base), len(new)) - lo and base[-1 - hi] == new[-1 - hi]:
        hi += 1
    a, b = base[lo:len(base) - hi], new[lo:len(new) - hi]
    return [(lo + i, lo + j, b[c:d]) for op, i, j, c, d in
            SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op != "equal"]


def merge(base: str, ours: str, theirs: str, favour_ours: bool = False,
          both: str = "") -> "str | None":
    """The merged text; None when both changed the same lines or lines that touch."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    b = base.split("\n")              # (so an end without a line end needs no rule)
    sides = [x.split("\n") for x in (ours, theirs)]
    if max(len(b), *map(len, sides)) > MOST:
        return ours if favour_ours else None
    a, c = (_hunks(b, x) for x in sides)
    out, at = [], 0
    while a or c:
        lo = min(h[0] for h in (*a[:1], *c[:1]))
        hi, mine, other = lo, [], []
        while True:                     # everything that overlaps or touches is one change
            for rest, got in ((a, mine), (c, other)):
                if rest and rest[0][0] <= hi and (rest[0][0] < hi or not (mine or other)
                                                  or rest[0][0] == hi):
                    hi = max(hi, rest[0][1])
                    got.append(rest.pop(0))
                    break
            else:
                break
        out += b[at:lo]
        o, t = (_apply(b, lo, hi, h) for h in (mine, other))
        if not other or o == t:
            out += o
        elif not mine:
            out += t
        elif favour_ours:
            out += o
        elif both and lo == hi:         # nothing of the base is gone: two additions
            out += [*o, *t] if both == "ours" else [*t, *o]
        else:
            return None
        at = hi
    return "\n".join(out + b[at:])


def _apply(b, lo, hi, hunks) -> list:
    out, at = [], lo
    for x, y, lines in hunks:
        out += b[at:x] + lines
        at = y
    return out + b[at:hi]


def typed_further(more: str, less: str, base: str) -> bool:
    """Whether ``less`` is ``more`` as it was a moment before: a document that two benches
    have open together is saved by both, and not in the same moment. All that ``less`` took
    out is out in ``more``, all lines it added are there in the same order, and only one of
    them, the one that is being typed, may go on after its end. Not within a number, so of
    "5 V" and "15 V", and of "1e-1" and "1e-10", none is the other typed further."""
    b, m, x = base.splitlines(), more.splitlines(), less.splitlines()
    if max(map(len, (b, m, x))) > MOST:
        return False
    known, there = set(b), set(x)
    if any(line not in there and line in m for line in b):
        return False
    rest, grown = iter(m), 0
    for line in x:
        if line in known or not line.strip():
            continue
        for o in rest:
            if o == line:
                break
            if not grown and _goes_on(line, o):
                grown = 1
                break
        else:
            return False
    return True


def _goes_on(line: str, longer: str) -> bool:
    s = line.rstrip()
    return len(s) >= 3 and longer.startswith(s) and not (
        s[-1] in "0123456789.,+-" and longer[len(s):len(s) + 1] in tuple("0123456789.,eE"))
