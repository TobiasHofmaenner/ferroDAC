"""Three versions of a text -> one, by lines, without git.

For the editor, which saves on the GUI thread and must not start a process, and for what
``git merge-file`` calls a conflict and two live documents make of each other.

    merge(base, ours, theirs)               None: both changed the same lines
    merge(..., favour_ours=True)            there ours stays
    merge(..., both="ours")                 where both only added lines at one place (the end
                                            of a log), all of them stay, ours first
                                            ("theirs": theirs first)
    typed_further(more, less, base)         ``less`` is ``more`` as it was a moment before

Lines end with ``\\n``: the caller takes ``\\r\\n`` out before.
"""

from __future__ import annotations

from collections import Counter
from difflib import SequenceMatcher

#: Lines. The time grows faster than the text: one of 10,000 takes 0.3 s at worst.
MOST = 20_000


#: Pairs of equal lines, one of each text, that ``differ`` compares: a tenth of a second at worst.
PAIRS = 100_000


def differ(a: list, b: list) -> SequenceMatcher:
    """What two lists of lines have in common. In a long text ``difflib`` takes lines that stand
    there very often for no landmark. In a table of a thousand rows with a few different values
    that is all of them, and one row that was changed looks like a new table. But without that
    rule 4,000 lines with every second one empty take a second. So it depends on the text."""
    often = Counter(b)
    pairs = sum(n * often[line] for line, n in Counter(a).items())
    return SequenceMatcher(None, a, b, autojunk=pairs > PAIRS)


def _changes(base: list, new: list) -> list:
    """[(from, to, lines)]: these lines stand where base[from:to] was."""
    lo, hi = 0, 0                       # nearly all of it is the same: quick to tell
    while lo < min(len(base), len(new)) and base[lo] == new[lo]:
        lo += 1
    while hi < min(len(base), len(new)) - lo and base[-1 - hi] == new[-1 - hi]:
        hi += 1
    a, b = base[lo:len(base) - hi], new[lo:len(new) - hi]
    return [(lo + i, lo + j, b[c:d])
            for op, i, j, c, d in differ(a, b).get_opcodes() if op != "equal"]


def merge(base: str, ours: str, theirs: str, favour_ours: bool = False,
          both: str = "") -> "str | None":
    """The merged text; None when both changed the same lines, or lines that touch."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    b, o, t = (x.split("\n") for x in (base, ours, theirs))    # (so a missing last line end
    if max(map(len, (b, o, t))) > MOST:                         # needs no rule of its own)
        return ours if favour_ours else None
    mine, other = _changes(b, o), _changes(b, t)
    out, at = [], 0
    while mine or other:
        lo = hi = min(c[0] for c in (*mine[:1], *other[:1]))
        here: tuple = ([], [])
        grown = True
        while grown:                    # everything that overlaps or touches is one change
            grown = False
            for rest, got in zip((mine, other), here, strict=True):
                if rest and rest[0][0] <= hi:
                    hi = max(hi, rest[0][1])
                    got.append(rest.pop(0))
                    grown = True
        o, t = (_with(b, lo, hi, changes) for changes in here)
        out += b[at:lo]
        at = hi
        if not here[1] or o == t or here[0] and favour_ours:
            out += o
        elif not here[0]:
            out += t
        elif both and lo == hi:         # nothing of the base is gone: two additions
            out += [*o, *t] if both == "ours" else [*t, *o]
        else:
            return None
    return "\n".join(out + b[at:])


def ended(text: str) -> str:
    """With an end to the last line. One without is still being typed, or its writer has not
    pressed Return, and to a merge it would be another line than the same one with an end."""
    return text + "\n" if text and text[-1] != "\n" else text


def _with(base: list, lo: int, hi: int, changes: list) -> list:
    """base[lo:hi] after these changes."""
    out = []
    for i, j, lines in changes:
        out += base[lo:i] + lines
        lo = j
    return out + base[lo:hi]


def typed_further(more: str, less: str, base: str) -> bool:
    """Whether ``less`` is ``more`` as it was a moment before. Two benches that have a live
    document open together both save it, and not in the same moment.

    Wherever ``less`` has changed the base, ``more`` has changed it as well and has all lines
    that ``less`` wrote there, in that order. One of them, the one that is being typed, may go
    on after its end; but not in the middle of a number, so of "5 V" and "15 V", and of
    "1e-1" and "1e-10", none is the other one typed further."""
    b, m, x = (t.splitlines() for t in (base, more, less))
    if max(map(len, (b, m, x))) > MOST:
        return False
    later, typing = [(i, j, lines, iter(lines)) for i, j, lines in _changes(b, m)], 1
    for i, j, lines in _changes(b, x):
        found = next(((new, rest) for p, q, new, rest in later if p <= i and j <= q), None)
        if found is None or (set(b[i:j]) - set(lines)).intersection(found[0]):
            return False                # not changed there, or what less took out is back
        for line in filter(str.strip, lines):
            for now in found[1]:
                if now == line:
                    break
                if typing and _goes_on(line, now):
                    typing = 0
                    break
            else:
                return False
    return True


def _goes_on(line: str, longer: str) -> bool:
    line = line.rstrip()
    return len(line) >= 3 and longer.startswith(line) and not (
        line[-1] in "0123456789.,+-" and longer[len(line):len(line) + 1] in tuple("0123456789.,eE"))
