"""``merge3``: one shared document, changed on two sides since a common base.

What it promises (tests/test_sharedstate_*.py hold it to each):

* The result depends only on the three documents and on ``sides``, never on which side
  is called ours. The first thing it does is to put the two in order of age, and from
  there on it only knows an ``older`` and a ``newer`` side.
* Whatever one side changed is in the result, or in a conflict mark (conflicts.py)
  beside what the other side made of it. The exceptions stand in the schema (Silent).
* It never raises on content. What does not fit the schema is one value.

The steps: the unchanged side's shortcut; new ids where both sides counted the same
(ids.py); what a side could not say is filled in from the base (``_filled``), so that
from then on missing means cleared or deleted; the walk down the schema (``_Merge``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property, lru_cache, partial
from heapq import merge as merge_sorted
from typing import Any, NamedTuple

from . import conflicts
from .conflicts import KEPT, Claim, Mark, Stand
from .ids import (
    Names,
    follow,
    follow_item,
    gone_items,
    kept_items,
    mentions,
    new_id,
    renamed,
    renames,
    renumbered,
    stands_on,
)
from .text import loose, read, same, strict
from .types import (
    BOTH,
    MISSING,
    WHOLE,
    Keyed,
    Map,
    Node,
    Record,
    Set,
    Silent,
    Value,
    edited,
    equal,
    fits,
    one_sided,
    orders,
    pick,
    rows,
    same_document,
    same_item,
)


@dataclass(frozen=True)
class Author:
    """Who changed the file, and when: ``at`` in seconds since 1970 (UTC), ``ref`` the
    commit id or the record's version, which decides between equal times."""
    at: "float | None" = None
    ref: str = ""
    by: str = ""
    bench: str = ""

    @cached_property
    def stamp(self) -> str:
        """``at`` as a mark has it: to the second, so that sorting the texts sorts the
        times; "" (older than any) for none."""
        try:
            t = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=int(self.at or 0))
        except (OverflowError, ValueError):
            return ""
        return t.strftime("%Y-%m-%dT%H:%M:%SZ") if self.at else ""

    def claim(self, value: Any) -> Claim:
        return Claim(value, self.stamp, self.ref, self.by, self.bench)


@dataclass(frozen=True)
class Change(Author):
    """One change of the file on a side: the file ``before`` and ``after`` it, None when
    there was none; as bytes, or as documents."""
    _: KW_ONLY
    before: "bytes | dict | None" = None
    after: "bytes | dict | None" = None

    @cached_property
    def docs(self) -> tuple:
        return tuple(_document(v) if isinstance(v, bytes) else v
                     for v in (self.before, self.after))


@lru_cache(maxsize=4)
def _document(raw: bytes) -> "dict | None":
    """One change's ``after`` is the next one's ``before``: read once, and the same object."""
    return read(raw)[0]


@dataclass(frozen=True)
class Side(Author):
    """What the caller knows about one side of a merge; ``at`` and the others of its
    newest change to the file (not of a merge that only brought both sides together).

    ``version``: the OLDEST version of ferroDAC that wrote the file there since the
    base, None when unknown (1.4.0 left no trace), which counts as old. ``record``: this
    side is a hub record, which carries only part of a file (``Node.in_record``), and
    the base is the record that was applied before it.

    ``changes``: what happened to the file on this side since the base, change by
    change, without the merges. It may be left out. But when several people changed the
    file on one side, this is the only way to tell who changed the field in question:
    without it a mark names the last of them, and the time of that change decides what is
    in force. And where ids are counted (ids.py) it tells which item is which, if one was
    changed before a merge gave it a new id, or its number was used again."""
    version: "str | None" = None
    _: KW_ONLY
    record: bool = False
    changes: "tuple[Change, ...]" = ()

    @property
    def rank(self) -> tuple:
        return (self.stamp, self.ref, self.by, self.bench, self.version or "", self.record)

    def knows(self, since: str) -> bool:
        """Whether every version that wrote this side had what came with ``since``."""
        return not since or (self.version is not None
                             and numbers(self.version) >= numbers(since))

    def author(self, *made: Callable[[Any, Any], bool]) -> Author:
        """Who made the newest change that ``made(before, after)`` recognises; of
        several such questions the first that finds any counts."""
        for ours in made if self.changes else ():
            found = [c for c in self.changes if ours(*c.docs)]
            if found:
                return max(found, key=lambda c: c.claim(None).rank)
        return self


@lru_cache(maxsize=64)
def numbers(version: str) -> tuple:
    """(1, 5, 0) of "v1.5.0-rc1"; () of a text without a number."""
    m = re.match(r"\D*(\d+(?:\.\d+)*)", version)
    return tuple(int(n) for n in m[1].split(".")) if m else ()


@dataclass(frozen=True)
class Merged:
    """``value``: the merged document, its open conflicts under ``_conflicts``; None:
    the file is deleted. It may share parts with the documents merged: change neither.
    ``conflicts``: the same entries. ``renamed``: which items have another id in it than
    in the base, in ours and in theirs (ids.py), as ``{space: {id: new id}}`` for each of
    the three; for whoever knows of other files that name them (tree.py, ``follow_ids``)."""
    value: Any
    conflicts: list = field(default_factory=list)
    renamed: "tuple[Names, Names, Names]" = ({}, {}, {})


def merge3(schema: Node, base: "dict | None", ours: "dict | None",
           theirs: "dict | None", sides: "tuple[Side, Side]", *,
           title: str = "") -> Merged:
    """Merge ``ours`` and ``theirs``; ``sides`` in the same order. None is a file that
    is not there: a missing base means both sides added the file. ``title`` is what a
    person calls the file, for the conflict that one side deleted it."""
    for one, other in ((ours, theirs), (theirs, ours)):
        if same_document(schema, one, other) or same_document(schema, other, base):
            return Merged(one, open_conflicts(schema, one), renumbered(
                schema, tuple(d or {} for d in (base, ours, theirs)), sides))
    both = (sides[0], ours), (sides[1], theirs)
    first, last = sorted((0, 1), key=lambda i: (
        both[i][0].rank,
        "" if both[i][1] is None else strict([both[i][1], orders(schema, both[i][1])])))
    got = _Merge(schema, (both[first][0], both[last][0]), title).run(
        base, both[first][1], both[last][1])
    return got if first == 0 else replace(got, renamed=tuple(got.renamed[i] for i in (0, 2, 1)))


def open_conflicts(schema: Node, doc: Any) -> list:
    """The entries of a document's ``_conflicts`` that are still open: a version that
    knows no marks carries them along when it edits the field, which decides them."""
    if not conflicts.entries(doc):
        return []
    merge = _Merge(schema, (Side(), Side()), "")
    return merge.run(doc, doc, doc).conflicts


# --- before the walk -------------------------------------------------------------------

def _filled(node: Node, base: Any, value: Any, side: Side, kept: Names, gone: Names) -> Any:
    """``value`` with everything its side did not say as the base has it: what it could
    not know (types.py, "Two things can go missing"), and what it only took away
    because it referred to an item it deleted and that is ``kept`` (ids.py). ``gone``:
    all it deleted, for the entries of a ``sticky`` map."""
    node = pick(node, value)
    if base is MISSING or not fits(node, base) or _equal(value, base):
        return value
    if isinstance(node, Record):
        out = dict(value)
        for k, v in base.items():
            child = node.node_of(k)
            if k in value:
                out[k] = _filled(child, v, value[k], side, kept, gone)
            elif not (k in node.fields and (child.optional or isinstance(child, Silent))
                      and side.knows(child.since) and (child.in_record or not side.record)
                      ) or mentions(child, v, kept):
                if isinstance(child, Map) and child.sticky:
                    v = _filled(child, v, {}, side, kept, gone)
                    if not v:
                        continue
                out[k] = v
        return out
    if isinstance(node, Map):
        out = {k: _filled(node.item, base.get(k, MISSING), v, side, kept, gone)
               for k, v in value.items()}
        for k, v in base.items() if kept or node.sticky else ():
            if k not in value and node.sticky and not mentions(node, k, gone):
                out[k] = v
            elif k not in value:
                left = v if mentions(node, k, kept) else _mentioning(node.item, v, kept)
                out.update({k: left} if left else {})
        return {k: out[k] for k in _braid(base, base, value, out)}  # where they stood
    if isinstance(node, Keyed):
        old, now = rows(node, base), rows(node, value)
        out = {k: _filled(node.item, old.get(k, MISSING), v, side, kept, gone)
               for k, v in now.items()}
        back = {k: v for k, v in old.items() if k not in now and stands_on(node, v, kept)}
        return [{**out, **back}[k] for k in _braid(old, old, now, {**out, **back})] \
            if back else [*out.values()]
    if isinstance(node, Set) and kept:
        have = {loose(v) for v in value}
        return value + [v for v in _mentioning(node, base, kept) if loose(v) not in have]
    return value


def _unsaid(node: Node, base: Any, value: Any) -> Any:
    """``base`` with what a hub record cannot carry as ``value``, the side that is no
    record, has it. For the base is a record then as well, and that it lacks such a field
    does not make the field an edit: else every bookmark with one, when a colleague
    deletes it, would ask Keep or Delete."""
    node = pick(node, base, value)
    if isinstance(node, Record):
        out = {k: _unsaid(node.node_of(k), v, value[k]) if k in value else v
               for k, v in base.items()}
        return {**out, **{k: v for k, v in value.items()
                          if k not in base and not node.node_of(k).in_record}}
    if isinstance(node, Map):
        return {k: _unsaid(node.item, v, value[k]) if k in value else v
                for k, v in base.items()}
    if isinstance(node, Keyed):
        now = rows(node, value)
        return [_unsaid(node.item, v, now[k]) if k in now else v
                for k, v in rows(node, base).items()]
    return base


def _equal(a: Any, b: Any) -> bool:
    """Python's own ``==``: too lax to compare values, but quick to tell that ``a``
    leaves nothing out that ``b`` has."""
    try:
        return a == b
    except RecursionError:
        return False


def _mentioning(node: Node, members: Any, kept: Names) -> list:
    """The members of a Set that refer to a kept item."""
    return [v for v in members if mentions(node, v, kept)] \
        if isinstance(node, Set) and isinstance(members, list) else []


def _followed(schema: Node, doc: dict, marks: dict, names: Names) -> tuple:
    """A side's document and marks with its new ids."""
    if not names:
        return doc, marks
    moved = [_follow_mark(schema, doc, m, names) for m in marks.values()]
    return follow(schema, doc, names), {m.path: m for m in moved}


def followed(schema: Node, doc: dict, names: Names) -> dict:
    """A whole document with those ids, its ``_conflicts`` included."""
    out, found = follow(schema, _body(doc), names), []
    for e in conflicts.entries(doc):
        for mark in conflicts.read({conflicts.KEY: [e]}).values():
            new = _follow_mark(schema, doc, mark, names)
            if not same(conflicts.write(mark), conflicts.write(new)):
                e = conflicts.write(new)
        found.append(e)
    return {**out, conflicts.KEY: found} if found else out


def _followed_changes(schema: Node, side: Side, names: Names) -> Side:
    """The side with those ids in its changes as well, which say who did what."""
    return side if not names else replace(side, changes=tuple(
        _Followed(c.at, c.ref, c.by, c.bench, was=c, schema=schema, names=names)
        for c in side.changes))


@dataclass(frozen=True)
class _Followed(Change):
    """A change with new ids. Its documents are made when somebody asks for them."""
    _: KW_ONLY
    was: Change
    schema: Node
    names: Names

    @cached_property
    def docs(self) -> tuple:
        return tuple(follow(self.schema, doc, self.names) for doc in self.was.docs)


def _follow_mark(schema: Node, doc: Any, mark: Mark, names: Names) -> Mark:
    """The mark as it reads once its side has its new ids: they may stand in its path
    (``panels[chart-3]/title``) and in its values."""
    node, value, path = schema, doc, ""
    change: Callable = partial(follow, node, names=names)
    for is_entry, key, nth in conflicts.split(mark.path):
        node = pick(node, value)
        if isinstance(node, Record) and not is_entry:
            path += conflicts.field_step(key)
            node, value = node.node_of(key), _part(value, key)
            change = partial(follow, node, names=names)
        elif isinstance(node, Map) and is_entry and isinstance(key, tuple):
            path += conflicts.entry_step((renamed(node.item, key[0], names),))
            change = partial(follow, Value(follow=node.follow), names=names)
            node, value = WHOLE, MISSING
        elif isinstance(node, Map) and is_entry:
            path += conflicts.entry_step(renamed(node, key, names))
            node, value = node.item, _part(value, key)
            change = partial(follow, node, names=names)
        elif isinstance(node, Keyed) and is_entry:
            path += conflicts.entry_step(new_id(node, key, names), nth)
            change = partial(follow_item, node, names=names)
            node, value = node.item, _part({} if value is MISSING else rows(node, value),
                                           (key, nth))
        else:                           # below what this schema knows: left as it is
            path += conflicts.entry_step(key, nth) if is_entry else conflicts.field_step(key)
            node, value = WHOLE, MISSING
            change = _unchanged
    return conflicts.renamed_mark(mark, path.removeprefix("/"), change)


def _part(value: Any, key: Any) -> Any:
    return value.get(key, MISSING) if isinstance(value, dict) else MISSING


def _unchanged(value: Any) -> Any:
    return value


# --- the walk --------------------------------------------------------------------------

class _Cell(NamedTuple):
    """The same place in one of the three documents, that document's marks, and the
    document as its writer left it (nothing filled in)."""
    value: Any
    marks: dict
    doc: Any


class _Place:
    """A place in the document: a step below the place ``up``. ``node`` is the node of
    the container it is in, ``values`` what the three documents have here. From it a
    mark gets its path and its label, which are made only when one is needed."""
    __slots__ = ("_parts_in", "_path", "key", "node", "up", "values")

    def __init__(self, up: "_Place | None" = None, node: Any = None, key: Any = "",
                 values: tuple = ()):
        self.up, self.node, self.key, self.values = up, node, key, values
        self._path: str | None = "" if up is None else None
        self._parts_in: dict[int, dict] = {}

    def find(self, doc: Any) -> Any:
        """What another version of the document has here."""
        if self.up is None:
            return MISSING if doc is None else doc
        parts = self.up._parts_in.get(id(doc))
        if parts is None:
            within = self.up.find(doc)
            parts = _parts(self.node, within) if fits(self.node, within) else {}
            self.up._parts_in[id(doc)] = parts
        return parts.get(self.key, MISSING)

    def gone_with(self, before: Any, after: Any) -> bool:
        """Whether that change took away something this place was a part of: an item, the
        file, or an object that goes as a whole."""
        above = self.up
        while above is not None:
            if above.find(after) is MISSING and (
                    not isinstance(above.node, Record)
                    or _goes_whole(_child(above.node, above.key), above.find(before))):
                return True
            above = above.up
        return False

    @property
    def path(self) -> str:
        if self._path is None:
            up, node, key = self.up.path if self.up else "", self.node, self.key
            if isinstance(node, Record):
                self._path = (up + conflicts.field_step(_name(key))).removeprefix("/")
            elif isinstance(node, Map):
                self._path = up + conflicts.entry_step(key)
            elif key[0]:
                self._path = up + conflicts.entry_step(*key)
            else:                       # an item without an id
                self._path = up + f"[~={hashlib.sha256(key[1].encode()).hexdigest()[:10]}]"
        return self._path

    def words(self, inner: bool = False) -> list:
        """What a person calls it, step by step. A container that something ``inner`` is
        named in goes without: ``Chart "Pressure" > title``, not ``panels > ...``."""
        if self.up is None:
            return []
        node, key, above = self.node, self.key, self.up.words(inner=True)
        if isinstance(node, Record):
            child = _child(node, key)
            return above if inner and not isinstance(child, Value) else \
                [*above, child.label or _name(key)]
        item = next((v for v in self.values if isinstance(v, dict)), None)
        name = ""
        if isinstance(node, Map) and node.name:
            root = self
            while root.up is not None:
                root = root.up
            name = node.name(_name(key), tuple(v for v in root.values if isinstance(v, dict)))
        elif isinstance(node, Keyed) and node.name and item:
            name = node.name(item)
        word = node.item.label if _is_single(node, key) else node.label
        return [*above, name or f'{word or "entry"} "{_name(key)}"']


class _Merge:
    """One merge: the walk down the schema, and the marks it leaves."""

    def __init__(self, schema: Node, sides: "tuple[Side, Side]", title: str):
        self.schema, self.sides = schema, sides
        self.title = title or schema.label or "This file"
        self.kept: tuple[Names, Names] = ({}, {})
        self.gone: list[Names] = [{}, {}]       # all that a side deleted
        self.asks: tuple[set, set] = (set(), set())     # where a side has new questions
        self.older: set[str] = set()    # items older than a base that lacks them (ids.py)
        self.marks: dict[str, Mark] = {}
        # About the marks the documents brought along, and only then:
        self.near: set[str] = set()     # the places they are on or below
        self.asked: dict[str, set] = {}     # the parts they are on or in, by container
        self.leaves: set[str] = set()       # the places near them: single values ...
        self.places: set[str] = set()       # ... and containers

    def run(self, base: Any, older: Any, newer: Any) -> Merged:
        docs, marks = [base, older, newer], [conflicts.read(d) for d in (base, older, newer)]
        names: tuple[Names, Names, Names] = ({}, {}, {})
        if older is not None and newer is not None:
            names, self.older = renames(
                self.schema, (base or {}, older, newer), tuple(marks), self.sides)
            for i, new in enumerate(names):
                docs[i], marks[i] = _followed(self.schema, docs[i], marks[i], new)
            self.sides = tuple(_followed_changes(self.schema, side, new)
                               for side, new in zip(self.sides, names[1:], strict=True))
        docs = [_body(d) for d in docs]
        written = tuple(docs)
        for i in (0, 1):
            if self.sides[i].record and MISSING not in docs:
                docs[0] = _unsaid(self.schema, docs[0], docs[2 - i])
        for i in (0, 1):
            for path, mark in marks[i + 1].items():
                if path not in marks[0] or mark.claims.keys() - marks[0][path].claims.keys():
                    self.asks[i].update(conflicts.above(path))
        if MISSING not in docs[1:]:
            self.kept = kept_items(self.schema, {} if docs[0] is MISSING else docs[0],
                                   docs[1], docs[2], self.asks)
        for path in {p for side in marks for p in side}:
            self.near.update(conflicts.above(path))
            for container, name in conflicts.fields(path):
                self.asked.setdefault(container, set()).add(name)
            container, row = conflicts.last_entry(path)
            self.asked.setdefault(container, set()).add(row)
        for i in (0, 1):
            if docs[i + 1] is not MISSING:
                self.gone[i] = gone_items(self.schema, docs[0], docs[i + 1])
                docs[i + 1] = _filled(self.schema, docs[0], docs[i + 1], self.sides[i],
                                      self.kept[i], self.gone[i])
        b, o, n = map(_Cell, docs, marks, written)
        value = self.merge(self.schema, b, o, n, _Place(values=tuple(docs)), entry=True)
        if value is MISSING:
            return Merged(None, renamed=names)
        self.carry_unknown(*marks)
        found = [conflicts.write(m) for _, m in sorted(self.marks.items())]
        found += conflicts.carried_rules(base, older, newer)
        if found and isinstance(value, dict):
            value = {**value, conflicts.KEY: found}
            value = self.schema.arranged(value) if isinstance(self.schema, Record) else value
        return Merged(value, found, names)

    def merge(self, declared: Node, b: _Cell, o: _Cell, n: _Cell, at: _Place,
              entry: bool = False) -> Any:
        """The merged value of one place, MISSING for none. ``entry``: it is an item of
        a map or a list (or the file), so missing means deleted."""
        node = pick(declared, o.value, n.value)
        if node is not WHOLE and pick(declared, b.value) is not node:
            b = b._replace(value=MISSING)       # an odd base, or one of another kind
        if isinstance(node, Silent):
            if entry and MISSING in (o.value, n.value):
                return MISSING if b.value is not MISSING else \
                    n.value if o.value is MISSING else o.value
            return node.rule(b.value, *self.by_age(o.value, n.value, at))
        if isinstance(node, Value):
            return self.leaf(b, o, n, at, entry)
        if isinstance(node, Set):
            return _merged_set(b.value, o.value, n.value)
        if self.near and at.path in self.near:
            marks = self.marks_on(at, b, o, n)
        elif same_item(node, o.value, n.value):
            return n.value              # not needed, but most of a file is like that
        else:
            marks = []
        if any(m.whole for m in marks):     # while two whole values of it stand against
            return self.leaf(b, o, n, at, entry)            # each other, it is one value
        if entry and at.up is not None and isinstance(at.node, Keyed) and \
                at.node.deletion_stands and MISSING in (o.value, n.value):
            left = n if o.value is MISSING else o
            return self.leaf(b, o, n, at, entry) if edited(node, b.value, left.value) else MISSING
        if entry or marks or MISSING in (o.value, n.value) and _goes_whole(node, b.value):
            return self.entry(node, b, o, n, at)
        value = self.container(node, b, o, n, at)
        if isinstance(node, Keyed) and node.empty_is_all and b.value and not (
                o.value and n.value and value) and edited(node, b.value, o.value) \
                and edited(node, b.value, n.value) and (o.value or n.value):
            return self.leaf(b, o, n, at, entry)
        return value

    def marks_on(self, at: _Place, *cells: _Cell) -> "list[Mark]":
        """The marks the three documents have on this very place."""
        return [m for c in cells if (m := c.marks.get(at.path))] if self.near else []

    def by_age(self, o: Any, n: Any, at: _Place) -> tuple:
        """The two sides' values, the one that was put there first in front."""
        if any(s.changes for s in self.sides) and not equal(o, n) and \
                self.claim(0, o, at).rank > self.claim(1, n, at).rank:
            return n, o
        return o, n

    def leaf(self, b: _Cell, o: _Cell, n: _Cell, at: _Place, entry: bool) -> Any:
        """One value."""
        got = one_sided(b.value, o.value, n.value)
        if self.near and at.path in self.near:
            self.leaves.add(at.path)
        if got is not BOTH and not self.marks_on(at, b, o, n):
            return got

        def mark_of(c: _Cell) -> "Mark | None":
            m = c.marks.get(at.path)
            m = m and conflicts.with_values(m, partial(_with_defaults, at.node, at.key))
            if m is None or not (equal(m.in_force, c.value) or equal(m.in_force, at.find(c.doc))):
                return None             # decided: the field was edited since
            needs = str if _is_single(at.node, at.key) else \
                dict if isinstance(at.node, Record) and isinstance(at.key, tuple) else object
            return m if all(v.value is MISSING or isinstance(v.value, needs)
                            for v in m.claims.values()) else None       # damaged
        base = None if b.value is MISSING else Claim(b.value)
        base_mark = conflicts.asks(mark_of(b))
        stands = [Stand(self.claim(i, c.value, at), not equal(c.value, b.value), mark_of(c),
                        self.sides[i].knows(conflicts.SINCE)) for i, c in enumerate((o, n))]
        claims = conflicts.weigh(base, base_mark, *stands)
        if len(claims) < 2:
            return got
        if got is BOTH or any(s.changed or base_mark and not s.mark for s in stands):
            got = conflicts.in_force(claims, entry, isinstance(at.node, Keyed)
                                     and at.node.deletion_stands).value
        self.conflict(at, claims, got, b.value, stands)
        return got

    def entry(self, node: Node, b: _Cell, o: _Cell, n: _Cell, at: _Place) -> Any:
        """An item with parts of its own: first whether it stays, then its parts."""
        there = o.value is not MISSING and n.value is not MISSING
        if there and not self.marks_on(at, b, o, n):
            return self.container(node, b, o, n, at)

        def changed(i: int, c: _Cell) -> bool:
            return c.value is not b.value and (
                MISSING in (b.value, c.value) or edited(node, b.value, c.value)
                or at.path in self.asks[i] or self.is_kept(at))

        def mark_of(c: _Cell) -> "Mark | None":
            m = c.marks.get(at.path)
            if m is None or c.value is MISSING:
                return None
            if m.in_force is MISSING:           # the file itself, see ``conflict``
                return None if at.path in b.marks and edited(node, b.value, c.value) else m
            return m if any(not edited(node, m.in_force, v) for v in (c.value, at.find(c.doc))) \
                else None

        def claim(i: int, c: _Cell) -> Claim:
            if c.value is MISSING:
                return self.claim(i, MISSING, at)
            return self.sides[i].author(lambda before, after: at.find(after) is not MISSING
                                        and edited(node, at.find(before), at.find(after))
                                        ).claim(KEPT)
        stands = [Stand(claim(i, c), changed(i, c), mark_of(c),
                        self.sides[i].knows(conflicts.SINCE)) for i, c in enumerate((o, n))]
        base = None if b.value is MISSING else Claim(KEPT)
        claims = conflicts.weigh(base, mark_of(b), *stands)
        if not there and not any(c.value is KEPT for c in claims.values()):
            return MISSING
        # a side without the item says nothing about its parts: there it is as the base
        value = self.container(node, b, b if o.value is MISSING else o,
                               b if n.value is MISSING else n, at)
        if not there:
            value = self.apart(node, value, 0 if o.value is MISSING else 1, at)
        if len(claims) > 1:
            self.conflict(at, claims, value if at.up else MISSING, MISSING, stands)
        return value

    def apart(self, node: Node, value: Any, i: int, at: _Place) -> Any:
        """An item that side ``i`` deleted and that stays, without the fields that say it
        belongs to one that goes (the box a chart was in). The app would drop them, too,
        and report a damaged layout."""
        gone = {space: {k: v for k, v in ids.items() if k not in self.kept[i].get(space, {})}
                for space, ids in self.gone[i].items()}
        return {k: v for k, v in value.items() if not (
            isinstance(f := node.node_of(k), Value) and f.optional and mentions(f, v, gone)
            and at.path + conflicts.field_step(k) not in self.marks)} \
            if isinstance(node, Record) and value is not MISSING else value

    def is_kept(self, at: _Place) -> bool:
        """Whether one side deleted this item and the other edited its links."""
        return isinstance(at.node, Keyed) and at.node.ids is not None and any(
            at.key[0] in names.get(at.node.ids.space, {}) for names in self.kept)

    def container(self, node: Node, b: _Cell, o: _Cell, n: _Cell, at: _Place) -> Any:
        """The parts of an object or a list. A missing container is an empty one."""
        pb, po, pn = (_parts(node, c.value) for c in (b, o, n))
        if b.value is MISSING and self.older.intersection(conflicts.above(at.path)):
            pb = {}                     # what it was like is not known: not "the defaults"
        out = {}
        for key in {**po, **pn, **self.asked_in(node, at)}:
            vb, vo, vn = (p.get(key, MISSING) for p in (pb, po, pn))
            v = self.merge(_child(node, key), b._replace(value=vb), o._replace(value=vo),
                           n._replace(value=vn), _Place(at, node, key, (vb, vo, vn)),
                           entry=not isinstance(node, Record))
            if v is not MISSING:
                out[key] = v
        value = _whole(node, out, pb, po, pn)
        if isinstance(node, Record):
            for k, beside in node.tied.items():
                sides = [c.value for c in (o, n) if isinstance(c.value, dict) and k in c.value
                         and all(equal(_field(node, c.value, f), _field(node, value, f))
                                 for f in beside)]
                if k in value and len(sides) == 1:
                    value[k] = sides[0][k]
            # a default that no side wrote is not written
            for k, default in node.defaults.items():
                if k in value and equal(value[k], default) and not any(
                        equal(_part(c.value, k), default) for c in (o, n)):
                    del value[k]
        was, in_o, in_n = (c.value is not MISSING for c in (b, o, n))
        if not value and not (in_n if in_o == was else in_o):
            return MISSING
        if self.near:
            self.places.add(at.path)
        return value

    def asked_in(self, node: Node, at: _Place) -> dict:
        """The parts of this object or list that carry a mark: one may be cleared, or
        deleted, on both sides, and still be asked about."""
        if not self.near or not (isinstance(node, Record)
                                 or isinstance(node, Keyed) and node.deletion_stands):
            return {}
        asked = self.asked.get(at.path, ())
        if isinstance(node, Keyed):
            return {row: None for row in sorted(a for a in asked if isinstance(a, tuple))}
        groups = {_name(keys): keys for keys in node.together.values()}
        return {groups.get(name, name): None for name in asked if isinstance(name, str)}

    def claim(self, i: int, value: Any, at: _Place) -> Claim:
        """A side's value, and who put it there. That is not always whoever changed this
        place last: who deletes a panel takes its routes along, and does not clear its
        fields. Only a value nobody wrote like this (parts of it were filled in) is of
        whoever was there last."""
        def changed(before: Any, after: Any) -> bool:
            return not equal(at.find(before), at.find(after)) \
                and not at.gone_with(before, after)
        return self.sides[i].author(
            lambda before, after: equal(at.find(after), value) and changed(before, after),
            changed).claim(value)

    def conflict(self, at: _Place, claims: dict, in_force: Any, base: Any,
                 stands: list) -> None:
        """Mark a place. A mark that was there keeps its label and its base, so benches
        that merge the same edits in another order write the same. (The mark on a file
        as a whole has no ``in_force``: that would be a copy of the file in the file.)"""
        old = next((s.mark for s in stands if s.mark is not None), None)
        label = old.label if old else " > ".join(at.words()) or self.title
        self.marks[at.path] = Mark(at.path, label, old.base if old else base, in_force,
                                   claims)

    def carry_unknown(self, base: dict, older: dict, newer: dict) -> None:
        """The marks on places this schema does not know: a later version's, below what
        is one value here. They stay, unless a side dropped them. (A mark on an item
        that is gone is gone with it.)"""
        for path, mark in {**newer, **older}.items():
            if path in self.leaves or path in self.places:
                continue                # looked at: marked again, or decided
            if path in base and not (path in older and path in newer):
                continue
            if any(p in self.leaves for p in conflicts.above(path)):
                claims = dict(mark.claims)
                for claim in newer[path].claims.values() if path in newer else ():
                    conflicts.add(claims, claim)
                self.marks[path] = replace(mark, claims=claims)


# --- parts and wholes ------------------------------------------------------------------
# A container as {key: part}: the fields of a Record (keys that belong together as one
# part, under the tuple of their names), the entries of a Map, the rows of a Keyed list.

def _goes_whole(node: Node, value: Any) -> bool:
    """Whether an object in a field can only go away as a whole. One that is left out
    when all its fields are cleared (a panel's state) is only empty then: its fields
    merge one by one. But nobody clears a field that is always written, so without it
    that object is gone, and that stands against an edit as with an entry."""
    node = pick(node, value)
    return isinstance(node, Record) and value is not MISSING and any(
        k not in node.fields or not (node.fields[k].optional
                                     or isinstance(node.fields[k], Silent)) for k in value)


def _body(doc: Any) -> Any:
    if doc is None:
        return MISSING
    return {k: v for k, v in doc.items() if k != conflicts.KEY} if isinstance(doc, dict) \
        else doc


def _parts(node: Node, value: Any) -> dict:
    if isinstance(node, Record) and node.defaults:
        value = {**node.defaults, **({} if value is MISSING else value)}
    if value is MISSING:
        return {}
    if isinstance(node, Keyed):
        return rows(node, value)
    if isinstance(node, Map) and node.single:
        out: dict = {}
        for k, members in value.items():
            alone = [m for m in members if isinstance(m, str) and node.single(m)]
            out[k] = [m for m in members if not (isinstance(m, str) and node.single(m))]
            out.update({(m,): k for m in alone})        # in two entries: the later counts
        return out
    if isinstance(node, Record) and node.together:
        value = dict(value)
        for keys in node.together.values():
            group = {k: value.pop(k) for k in keys if k in value}
            if group:
                value[keys] = group
    return value


def _field(node: Record, value: dict, key: str) -> Any:
    """A field of an object, its default where it is not there."""
    return value.get(key, node.defaults.get(key, MISSING))


def _is_single(node: Any, key: Any) -> bool:
    """Whether the part is the question in which entry of a Map a member stands."""
    return isinstance(node, Map) and isinstance(key, tuple)


def _with_defaults(node: Any, key: Any, value: Any) -> Any:
    """A part as ``_parts`` gives it, of a value that may go without its defaults."""
    if not isinstance(node, Record) or not node.defaults:
        return value
    if not isinstance(key, tuple):
        return node.defaults.get(key, MISSING) if value is MISSING else value
    if value is not MISSING and not isinstance(value, dict):
        return value
    return {**{k: v for k, v in node.defaults.items() if k in key},
            **({} if value is MISSING else value)} or MISSING


def _child(node: Any, key: Any) -> Node:
    if not isinstance(node, Record):
        return WHOLE if _is_single(node, key) else node.item
    if isinstance(key, tuple):
        return Value(next(name for name, keys in node.together.items() if keys == key))
    return node.node_of(key)


def _name(key: Any) -> str:
    """The text of a key: of a group ``y_min+y_max``, of a row its id."""
    if isinstance(key, tuple):
        return key[0] if isinstance(key[-1], int) else "+".join(key)
    return key


def _whole(node: Any, parts: dict, base: dict, older: dict, newer: dict) -> Any:
    """The container of the merged parts."""
    if isinstance(node, Record):
        out = {}
        for k, v in parts.items():
            out.update(v if isinstance(k, tuple) else {k: v})
        return node.arranged(out)
    if isinstance(node, Map) and node.single:
        parts, alone = ({k: v for k, v in parts.items() if _is_single(node, k) is single}
                        for single in (False, True))
        for (member,), k in alone.items():
            parts[k] = [*parts.get(k, ()), member]
        parts = {k: _sorted_set(v) for k, v in parts.items() if v}
    if isinstance(node, Map) and not node.ordered:
        return {k: parts[k] for k in sorted(parts)}
    order = _braid(base, older, newer, parts)
    order += sorted(parts.keys() - set(order), key=str)
    return {k: parts[k] for k in order} if isinstance(node, Map) else \
        [parts[k] for k in order]


def _merged_set(base: Any, older: Any, newer: Any) -> Any:
    """Every member both sides have, or one of them added."""
    was, o, n = ({loose(v): v for v in side} if side is not MISSING else {}
                 for side in (base, older, newer))
    out = [v for k, v in {**o, **n}.items() if (k in o and k in n) or k not in was]
    if not out and not (newer is not MISSING if (older is MISSING) == (base is MISSING)
                        else older is not MISSING):
        return MISSING
    return _sorted_set(out)


def _sorted_set(members: Iterable) -> list:
    return sorted(members, key=lambda v: (0, v) if isinstance(v, str) else (1, loose(v)))


def _braid(base: Iterable, older: Iterable, newer: Iterable, alive: Iterable) -> list:
    """The order of the ``alive`` keys. Those both sides have come in the order of the
    side that changed it (both did, or neither: the newer side's). One that only one
    side has comes after the one it followed there. Where both added something in the
    same place, the additions are woven together by key: so it does not matter which
    bench's were merged first."""
    alive = dict.fromkeys(alive)
    b, o, n = (dict.fromkeys(k for k in side if k in alive) for side in (base, older, newer))
    moved_o, moved_n = ([k for k in side if k in b] != [k for k in b if k in side]
                        for side in (o, n))
    lead = o if moved_o and not moved_n else n
    added: dict = {}                    # {the key before, None at the start: two runs}
    for i, (side, other) in enumerate(((o, n), (n, o))):
        before = None
        for k in side:
            if k in other:
                before = k
            else:
                added.setdefault(before, ([], []))[i].append(k)
    out = list(merge_sorted(*added.get(None, ())))
    for k in lead:
        if k in o and k in n:
            out += [k, *merge_sorted(*added.get(k, ()))]
    return out
