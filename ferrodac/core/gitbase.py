"""which state of a file both benches have had
last, the base of its merge. Pure: no git, no disk.

A bench's folder goes through states: what it committed, and every hub record it took in.
The first commit that names a record (``ferroDAC-Record: N``) comes right after that record.
Two such lines, one per side, are laid side by side in order, and the end of the longest
common line is the base. The content decides, not the commit: what came by record is
committed on every bench by itself.

Two things are known to be common without any comparison. The newest record that both sides
name: nothing before it is looked at. And git's merge base: a common state counts only if
*both* sides have it at or after that commit (else it can be an older state that one side has
come back to). If there is none, the commit itself is the base. But if one side had git's
merge base already when it took that record in, the record is the newer of the two, and git's
merge base says nothing more.

A state's ``content`` is whatever the caller likes (an entry of a git tree, bytes); None: no
such file. What it says, ``key`` tells, and that is asked for ``MOST`` states at most.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

MOST = 60                       # different states of one file that are looked at, the newest
SLACK = 60.0                    # s a commit may look older than the record it names
_LINE = re.compile(r"ferroDAC-Record:[ \t]*(\d{1,9})(?:[ \t]+(exact))?(?:[ \t].*)?\Z")


def record_named(message: str, written: float = 0.0, committed: float = 0.0) -> tuple:
    """(N, whether it is exact) of ``ferroDAC-Record: N [exact]`` in the last paragraph of a
    commit's message. "exact": the tree says what record N says and nothing else.

    (None, False) for anything else: no such line, two that differ, zero, and a commit that
    somebody has made again (rebase, cherry-pick, amend keep the message and the date it was
    written): its tree is not the one the line was written for."""
    if abs(committed - written) > 1:
        return None, False
    last = message.replace("\r\n", "\n").rstrip().rpartition("\n\n")[2]
    found = {(int(m[1]), bool(m[2])) for line in last.split("\n") if (m := _LINE.match(line))}
    return found.pop() if len(found) == 1 and not any(n == 0 for n, _x in found) else (None, False)


@dataclass(frozen=True)
class Step:
    """One commit of a first-parent line: when, the record it names (None: none), and
    whether its tree says just what that record says."""
    at: float
    record: "int | None" = None
    exact: bool = False


def learnt(line: "list[Step]", made: "dict[int, float]") -> dict:
    """``{N: number of the step}`` of the records a bench never had, but a commit has: it says
    "exact". A bench that was away gets only the newest record, and this is where those in
    between are found. Not one that a hub restored from a backup has numbered anew: then a
    record with a smaller number, or that one, was made after the commit."""
    out: dict = {}
    for i, s in enumerate(line):
        if s.exact and s.record not in made and s.record not in out and not any(
                n < s.record and at > s.at + SLACK for n, at in made.items()):
            out[s.record] = i
    return out


@dataclass(frozen=True)
class State:
    content: Any
    at: float
    record: "int | None" = None     # the state is what that record says, not a commit
    has_base: bool = False          # git's merge base is in it


def states(steps: "list[Step]", contents: list, records: "dict[int, Any]",
           made: "dict[int, float]", taken: "int | None" = None) -> list:
    """What one folder went through, oldest first. ``contents[i]``: the file after
    ``steps[i]``. ``records``: what the known records say of it, ``made``: when each was
    published (a commit that is older has not taken it in: the numbers of a hub that was
    restored start again). Who has taken record 14 in has what was in 13, whether he ever
    saw that one or not. ``taken``: the first step that has git's merge base in it."""
    out: list = []
    top = 0
    for i, (step, content) in enumerate(zip(steps, contents, strict=True)):
        n, has = step.record or 0, taken is not None and i >= taken
        for m in sorted(records) if n > top else ():
            if top < m <= n and made.get(m, 0.0) <= step.at + SLACK:
                out.append(State(records[m], step.at, m, has and i > taken))
                top = m
        out.append(State(content, step.at, None, has))
    return out


OLDER = object()                # both sides left every common state behind before git's base


def common(ours: list, theirs: list, key: "Callable[[Any], Hashable]") -> Any:
    """The base, as (contents of our line, contents of theirs) that are equal there by
    ``key``, oldest first. None: the two have nothing in common. ``OLDER``: git's merge base
    is newer than all they have in common."""
    both = max({s.record or 0 for s in ours} & {s.record or 0 for s in theirs}, default=0)
    if both:                            # the newest record both have taken in: from there on
        ours, theirs = (line[next(i for i, s in enumerate(line) if s.record == both):]
                        for line in (ours, theirs))
    base = any(s.has_base for s in ours + theirs) \
        and not (both and (ours[0].has_base or theirs[0].has_base))
    # (none: two histories, or cut short)
    a, b = _short(ours, key), _short(theirs, key)
    upto = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]      # of a[:i] and b[:j]
    ends = []
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            if x[0] == y[0]:
                upto[i + 1][j + 1] = upto[i][j] + 1
                if not base or x[3] and y[3]:
                    ends.append((-upto[i][j], min(x[2], y[2]), i, j))
            else:
                upto[i + 1][j + 1] = max(upto[i][j + 1], upto[i + 1][j])
    if not ends:
        return OLDER if base else None
    # of two equally long ones the older state: the other was made after it
    _n, _at, i, j = min(ends)
    return a[i][1], b[j][1]


def _short(line: list, key) -> list:
    """[[key, contents, at, has git's base]]: equal neighbours are one state. Those that are
    the same thing are found without ``key``, which may have to read the file."""
    runs: list = []
    for s in line:
        if runs and runs[-1][-1].content == s.content:
            runs[-1].append(s)
        else:
            runs.append([s])
    out: list = []
    for run in runs[:1] + runs[1:][-MOST:]:
        s, has = run[0], any(x.has_base for x in run)
        k = None if s.content is None else key(s.content)
        if out and out[-1][0] == k:
            out[-1][1].append(s.content)
            out[-1][3] |= has
        else:
            out.append([k, [s.content], s.at, has])
    return out


def typed_base(rel: str, found: "tuple[list, list] | None", all_of: Callable,
               plain: Callable, size: Callable) -> Any:
    """Of the equal contents the one to merge with: one with the same open questions on both
    sides; if there is none, the longest without its questions (``plain``)."""
    if found is None or found[0][0] is None:
        return None
    mine, other = found
    said = {all_of(rel, c) for c in other}
    return next((c for c in reversed(mine) if all_of(rel, c) in said), None) \
        or plain(rel, max([*mine, *other], key=size))
