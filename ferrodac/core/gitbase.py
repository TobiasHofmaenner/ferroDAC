"""The state of a file that two benches have both had last: the base of its merge. Pure: no
git, no disk.

Git's own answer, the newest commit that is in both histories, is often too old. What a hub
record brings, every bench writes into its own folder and commits for itself, so two benches
can have the same file for days and no common commit. Merged from git's base, each of them
seems to have made the same changes, or to have taken back what the other one did.

So a commit says which record the folder had taken in (``ferroDAC-Record: N`` at the end of
its message). With that, a folder's history is a line of states: its commits, and before the
first one that names N, the record N. The two lines are laid side by side, and where they
have been the same for the last time, by their content, is the base (``common``).

Two things are known without comparing anything:

* The newest record that both sides name, both have had. Nothing before it is looked at.
* Git's merge base is in both. A common state counts only if both sides have it at or after
  that commit; else it can be an older one that one side has come back to on purpose. If no
  state counts, git's merge base is the base. But a record from the first point can be newer
  than that commit (one side had the commit already when it took the record in), and then
  the commit says nothing more.

A state's ``content`` is whatever the caller likes, None for no such file. What it says,
``key`` tells, which may have to read the file, and it is asked only where it matters.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

#: Whether a commit that holds what record N says and nothing else says that, too:
#: ``ferroDAC-Record: N exact``. A bench that was away gets only the newest record; from such
#: commits it learns the ones in between. The word is in the history for good, so the project's
#: owner decides, and until then it is off. It is read either way.
SAY_EXACT = False

MOST = 60                       # different states of a file that are compared, the newest
SLACK = 60.0                    # s that a commit may look older than the record it names
_LINE = re.compile(r"ferroDAC-Record:[ \t]*(\d{1,9})(?:[ \t]+(exact))?(?:[ \t].*)?\Z")


def record_line(n: int, exact: bool = False) -> str:
    """The line for the end of a commit's message."""
    return f"ferroDAC-Record: {n}" + (" exact" if exact and SAY_EXACT else "")


def record_named(message: str, written: float = 0.0, committed: float = 0.0) -> tuple:
    """(N, whether it says exact) from the last paragraph of a commit's message.

    (None, False) where it says nothing one can rely on: no such line, two different ones, or
    a commit that somebody has made again. Rebase, cherry-pick and amend keep the message and
    the date it was ``written``, but not the files the line was about."""
    if abs(committed - written) > 1:
        return None, False
    last = message.replace("\r\n", "\n").rstrip().rpartition("\n\n")[2]
    found = {(int(m[1]), bool(m[2])) for line in last.split("\n") if (m := _LINE.match(line))}
    n, exact = found.pop() if len(found) == 1 else (0, False)
    return (n, exact) if n else (None, False)


@dataclass(frozen=True)
class Step:
    """One commit of a folder's line: when, and the record it names."""
    at: float
    record: "int | None" = None
    exact: bool = False


@dataclass(frozen=True)
class State:
    content: Any
    at: float
    record: "int | None" = None     # this is what that record says; None: what a commit says
    has_base: bool = False          # git's merge base is in it


def learnt(line: Sequence[Step], made: Mapping[int, float]) -> dict:
    """``{N: number of the step}`` of the records that this bench does not know (``made``: when
    each one it knows was published) and that a commit shows, because it is exact.

    Not where a hub that was restored from a backup has given the number again: then there is
    a record with a smaller one that is newer than the commit."""
    out: dict = {}
    for i, s in enumerate(line):
        if s.exact and s.record not in made and s.record not in out and not any(
                n < (s.record or 0) and at > s.at + SLACK for n, at in made.items()):
            out[s.record] = i
    return out


def states(steps: Sequence[Step], contents: Sequence, records: Mapping[int, Any],
           made: Mapping[int, float], taken: "int | None" = None) -> list:
    """What a file went through in one folder, oldest first.

    ``contents[i]``: the file after ``steps[i]``. ``records``: what each known record says of
    it. Who has taken record 14 in has also what was in 13, whether he ever saw that one or
    not; so all up to N come before the first commit that names N. One that was published
    after the commit is not in it (a restored hub counts from a smaller number again).
    ``taken``: the first step that has git's merge base in it."""
    out: list = []
    top, had = 0, False
    for i, (step, content) in enumerate(zip(steps, contents, strict=True)):
        n = step.record or 0
        for m in sorted(records) if n > top else ():
            if top < m <= n and made.get(m, 0.0) <= step.at + SLACK:
                out.append(State(records[m], step.at, m, had))
                top = m
        had = had or i == taken
        out.append(State(content, step.at, None, had))
    return out


@dataclass(frozen=True)
class Lines:
    """Two folders' states of a file, from the newest record on that both have taken in.
    ``limited``: only what both have at or after git's merge base counts."""
    ours: list
    theirs: list
    limited: bool


def side_by_side(ours: Sequence[State], theirs: Sequence[State]) -> Lines:
    both = max({s.record or 0 for s in ours} & {s.record or 0 for s in theirs}, default=0)
    if both:
        ours, theirs = (line[next(i for i, s in enumerate(line) if s.record == both):]
                        for line in (ours, theirs))
    # (nobody has git's merge base: there is none, or the lines were cut short)
    limited = any(s.has_base for line in (ours, theirs) for s in line) \
        and not (both and (ours[0].has_base or theirs[0].has_base))
    return Lines(_runs(ours), _runs(theirs), limited)


def _runs(line: Sequence[State]) -> list:
    """Neighbours with the same content are one state."""
    out: list = []
    for s in line:
        if not out or out[-1].content != s.content:
            out.append(s)
        elif s.has_base and not out[-1].has_base:
            out[-1] = replace(out[-1], has_base=True)
    return out[:1] + out[1:][-MOST:]


def common(lines: Lines, key: Callable[[Any], Hashable]) -> "tuple[list, list] | None":
    """The base: (the contents on our line, the contents on theirs) that say the same there,
    oldest first. None: git's merge base is it, if there is one.

    It is the end of the longest line of states that both have gone through in the same order.
    Not simply the newest state that is on both: if somebody has taken his own change back, his
    file says again what it said before, and the change of the other side came in between."""
    a, b = (_said(line, key) for line in (lines.ours, lines.theirs))
    upto = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]      # how long, in a[:i] and b[:j]
    ends = []
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            if x[0] == y[0]:
                upto[i + 1][j + 1] = upto[i][j] + 1
                if not lines.limited or x[3] and y[3]:
                    ends.append((-upto[i][j], min(x[2], y[2]), i, j))
            else:
                upto[i + 1][j + 1] = max(upto[i][j + 1], upto[i + 1][j])
    if not ends:
        return None
    _length, _at, i, j = min(ends)      # of two equally long ones the older state: the other
    return a[i][1], b[j][1]             # one was made after it


def _said(line: list, key: Callable[[Any], Hashable]) -> list:
    """[[key, contents, since when, has git's base]]: neighbours that say the same are one."""
    out: list = []
    for s in line:
        k = None if s.content is None else key(s.content)
        if out and out[-1][0] == k:
            out[-1][1].append(s.content)
            out[-1][3] |= s.has_base
        else:
            out.append([k, [s.content], s.at, s.has_base])
    return out
