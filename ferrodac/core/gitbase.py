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

import functools
import re
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from . import recordmerge as R
from .sharedstate import classify, dump
from .sharedstate.text import loose, read

COLOURS = "source_colors.json"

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
    """The base: (the states on our line, those on theirs) that say the same there, oldest
    first. None: git's merge base is it, if there is one.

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
                    ends.append((-upto[i][j], *sorted((x[2], y[2])), i, j))
            else:
                upto[i + 1][j + 1] = max(upto[i][j + 1], upto[i + 1][j])
    if not ends:
        return None
    best = min(ends)[:3]                # of two equally long ones the older state: the other
    same = [(i, j) for *how, i, j in ends if tuple(how) == best]        # one was made after it
    if len(same) > 1:                   # in the same second: any, but the same on both benches
        same.sort(key=lambda at: min(repr(s.content) for s in (*a[at[0]][1], *b[at[1]][1])))
    i, j = same[0]
    return a[i][1], b[j][1]


def _said(line: list, key: Callable[[Any], Hashable]) -> list:
    """[[key, states, since when, has git's base]]: neighbours that say the same are one."""
    out: list = []
    for s in line:
        k = None if s.content is None else key(s.content)
        if out and out[-1][0] == k:
            out[-1][1].append(s)
            out[-1][3] |= s.has_base
        else:
            out.append([k, [s], s.at, s.has_base])
    return out


# --- the project's own files ---------------------------------------------------------------------

@dataclass(frozen=True)
class Said:
    """What a version of a file says, to compare it with others."""
    facts: Any                  # what a person has put into it
    items: dict                 # {path: the same of one item of a list}, a chart or a bookmark
    everything: Any             # with the open questions; of project.json also what no record has
    values: Any                 # and with what the app sets by itself


class Typed:
    """The base of a file that the library merges. ``raw``: the content of a state -> bytes."""

    def __init__(self, raw: Callable[[Any], "bytes | None"]):
        self.raw = raw
        self.said = functools.cache(self._said)     # (a state that both had is read once)

    def base(self, rel: str, lines: Lines, older: Any, ours: Any, theirs: Any) -> "bytes | None":
        """``older``: the file in git's merge base; ``ours``, ``theirs``: as it is now."""
        found = common(lines, lambda content: self.said(rel, content).facts)
        if found is None:
            was = self.raw(older)
        elif found[0][0].content is None:       # the last thing both had is: no such file
            was = None
        else:
            was = self._one_of(rel, Lines(*found, lines.limited))
        if was is None or ours is None or theirs is None:
            return was
        return self._item_by_item(rel, was, lines, older, ours, theirs)

    def _one_of(self, rel: str, lines: Lines) -> bytes:
        """Of versions of a file that say the same: the one for the base."""
        # Not all have the same open questions (a hub record has none of project.json). One
        # that both had with the same ones; if there is none, the base has none.
        same = common(lines, lambda c: self.said(rel, c).everything)
        raw = self._nearest(rel, Lines(*same, lines.limited) if same else lines)
        doc = read(raw)[0]
        if same or doc is None or "_conflicts" not in doc:
            return raw
        return dump(classify(rel), {k: v for k, v in doc.items() if k != "_conflicts"})

    def _nearest(self, rel: str, lines: Lines) -> bytes:
        """The one that both had with every value. What nobody is asked about (a colour, where a
        window stands) is no fact, but who has changed it since counts. Else, and among those,
        the longest: it is a folder's own, not what a record says of it."""
        ours, theirs = common(lines, lambda c: self.said(rel, c).values) \
            or (lines.ours, lines.theirs)
        return max((self.raw(s.content) or b"" for s in (*ours, *theirs)),
                   key=lambda raw: (len(raw), raw))

    def _item_by_item(self, rel: str, was: bytes, lines: Lines, older: Any, ours: Any,
                      theirs: Any) -> bytes:
        """The base ``was`` of a file, and in it the same question once more for each chart,
        detector, processor, bookmark and channel that the two sides differ in. A side can have
        had a chart that is still in the other one's last commit, and have deleted it since,
        with no state of the whole file that both went through."""
        now, other, base = (self.said(rel, c).items for c in (ours, theirs, was))
        doc = None
        for path in sorted(p for p in now.keys() | other.keys() if now.get(p) != other.get(p)):
            found = common(lines, lambda c, p=path: self.said(rel, c).items.get(p))
            content = found[0][0].content if found else older
            items = {} if content is None else self.said(rel, content).items
            if items.get(path) != base.get(path):
                doc = doc or read(was)[0] or {}
                raw = self._nearest(rel, Lines(*found, lines.limited)) if found else self.raw(older)
                R.put_item(doc, path, R.item(read(raw or b"")[0], path))
        return was if doc is None else dump(classify(rel), doc)

    def _said(self, rel: str, content: Any) -> Said:
        raw = self.raw(content)
        if raw is None:                         # no plain file: the same only if it is the same
            return Said(content, {}, content, content)
        facts, asked, values = R.facts(rel, raw), R.questions(rel, raw), hash(loose(read(raw)[0]))
        everything = hash((frozenset(facts.items()), frozenset(asked.items())))
        if rel == R.PROJECT:            # only what a record says of it, or a state from a record
            rec = R.record_of({rel: raw}, {}, 0)        # and one from a commit never are the same
            raw = R.documents(rec)[rel] if rec["id"] else raw
        if rel == COLOURS:                      # (nobody is asked about a colour, so none is a
            return Said(values, {}, values, values)     # fact. And yet they are all there is)
        return Said(hash(frozenset(R.facts(rel, raw).items())),
                    {path: hash(frozenset(said)) for path, said in R.items(rel, raw).items()},
                    everything, values)
