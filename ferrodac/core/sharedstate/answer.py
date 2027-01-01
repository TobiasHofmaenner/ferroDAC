"""A person decides an open question of a file (conflicts.py).

    answer(schema, doc, entry, n, who)         the document with alternative ``n`` in force
    answer_again(schema, doc, entry, n, who)   another alternative, after an answer
    keep(schema, doc, entries, who)            what is in force stays, for several at once
    possible(schema, doc, entry)               which alternatives can be chosen at all

``entry`` is one of ``open_conflicts``, ``n`` counts its values from the oldest, and
``who`` is a ``Claim`` without a value: who decides, where and when. Pure, as the merge:
nothing given is changed.

**The trace.** An answered question stays in the file, with the chosen value alone. With
one value it asks nothing. It tells the benches that still have the question that a person
has decided, and when: so two people who choose differently at the same time are asked
about it, instead of one of the two answers getting lost. It is there for that moment
only. The next merge that works through the file drops it, and nothing may depend on it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

from . import conflicts
from .conflicts import KEPT, Claim, Mark
from .ids import Names, gone_items, mentions, stands_on
from .merge3 import (
    Author,
    _body,
    _child,
    _is_single,
    _name,
    _parts,
    _Place,
    _sorted_set,
    _with_defaults,
    open_conflicts,
)
from .text import loose
from .types import (
    MISSING,
    Keyed,
    Map,
    Node,
    Record,
    Set,
    Silent,
    Value,
    edited,
    equal,
    pick,
    rows,
)


class NotHere(LookupError):
    """The question is not open any more, or not like this; or this version does not know
    the place it is about. Nothing was decided."""


def place(schema: Node, doc: dict, path: str) -> _Place:
    """Where a path leads in a document; its ``values[0]`` is what is there. ``NotHere``
    for a place this schema does not know."""
    node, at = schema, _Place(values=(_body(doc),))
    for is_entry, key, nth in conflicts.split(path):
        value = at.values[0]
        node = pick(node, value)
        if isinstance(node, Record) and not is_entry:
            key = next((keys for keys in node.together.values() if _name(keys) == key), key)
            if "+" in key and key not in node.fields:
                raise NotHere(path)     # keys that belong together in a later version
        elif isinstance(node, Keyed) and is_entry and isinstance(key, str) \
                and not key.startswith("~="):       # (an item without an id)
            key = (key, nth)
        elif not (isinstance(node, Map) and is_entry and (isinstance(key, str) or node.single)):
            raise NotHere(path)
        at = _Place(at, node, key, (_parts(node, value).get(key, MISSING),))
        node = _child(node, key)
    return at


def answer(schema: Node, doc: dict, entry: dict, n: int, who: Claim) -> dict:
    return _decided(schema, doc, _open(schema, doc, [entry])[0],
                    _chosen(schema, doc, entry, n), who)


def keep(schema: Node, doc: dict, entries: Iterable[dict], who: Claim) -> dict:
    for mark in _open(schema, doc, entries):
        place(schema, doc, mark.path)
        doc = _decided(schema, doc, mark, in_use(mark), who)
    return doc


def answer_again(schema: Node, doc: dict, entry: dict, n: int, who: Claim,
                 was: "int | None" = None) -> dict:
    """Another choice, ``entry`` being the question as it was before the first. ``was``:
    what was chosen then. Only as long as the place still holds that (without ``was``: one
    of the other alternatives). An item that was deleted cannot be had back like this: what
    referred to it is gone as well."""
    mark, chosen = mark_of(entry), _chosen(schema, doc, entry, n)
    if mark.path in _marks(open_conflicts(schema, doc)):
        raise NotHere(mark.path)        # somebody has chosen something else, or edited it
    at, trace = place(schema, doc, mark.path), conflicts.read(doc).get(mark.path)
    now = at.values[0]

    def holds(said: Any) -> bool:
        if said is not KEPT:
            return equal(now, _with_defaults(at.node, at.key, said))
        return now is not MISSING and any(
            m.in_force is MISSING or not edited(node_at(at), m.in_force, now)
            for m in (mark, trace) if m)
    alternatives = [c for c, _ in possible(schema, doc, entry)]
    if not any(holds(c.value) for i, c in enumerate(alternatives) if i != n and was in (None, i)) \
            or now is MISSING and isinstance(at.node, Keyed) and not at.node.deletion_stands:
        raise NotHere(mark.path)
    return _decided(schema, doc, replace(mark, in_force=now, claims={
        **mark.claims, **(trace.claims if trace else {})}), chosen, who)


def possible(schema: Node, doc: dict, entry: dict) -> "list[tuple[Claim, bool]]":
    """The alternatives, the oldest first, and whether each can be chosen: not one that is
    the name of an item which is gone, and none in a place this version does not know."""
    mark = mark_of(entry)
    try:
        node = node_at(place(schema, doc, mark.path))
    except NotHere:
        node = None
    gone: Names = {space: _ButFor(ids) for space, ids in gone_items(schema, doc, {}).items()}
    return [(c, node is not None and not mentions(node, c.value, gone))
            for c in sorted(mark.claims.values(), key=lambda c: c.rank)]


def in_use(mark: Mark) -> Claim:
    """The alternative that is in force."""
    kept = Claim(KEPT).key
    found = mark.claims.get(kept if kept in mark.claims else Claim(mark.in_force).key)
    if found is None:
        raise NotHere("a damaged entry")
    return found


def mark_of(entry: dict) -> Mark:
    found = _marks([entry])
    if not found:
        raise NotHere("not a question")
    return next(iter(found.values()))


def token(mark: Mark) -> str:
    """The same text for the same question. Any change of it makes another one; but while
    it is asked whether an item stays, its parts may be decided."""
    return loose(conflicts.write(
        replace(mark, in_force=MISSING) if Claim(KEPT).key in mark.claims else mark))


# --- the steps -------------------------------------------------------------------------

class _ButFor(dict):
    """For ``mentions``, in place of the ids that are gone: every id but these."""

    def __bool__(self) -> bool:
        return True

    def __contains__(self, item_id: object) -> bool:
        return not super().__contains__(item_id)

    def __getitem__(self, item_id: str) -> str:
        return f"{item_id}\0"

    def get(self, item_id: Any, default: Any = None) -> Any:
        return self[item_id] if item_id in self else default


def _marks(entries: list) -> "dict[str, Mark]":
    """By place; what is a rule's (tree.py), or nothing this version can read, is not in it."""
    return conflicts.read({conflicts.KEY: entries})


def _open(schema: Node, doc: dict, entries: Iterable[dict]) -> "list[Mark]":
    """The questions, if exactly these are open. Any other state of one (a value more,
    another one in force) is not what the person has seen."""
    there = {token(m): m for m in _marks(open_conflicts(schema, doc)).values()}
    found = [there.get(token(mark_of(e))) for e in entries]
    if None in found:
        raise NotHere("not open any more")
    return [m for m in found if m is not None]


def _chosen(schema: Node, doc: dict, entry: dict, n: int) -> Claim:
    alternatives = possible(schema, doc, entry)
    if not (0 <= n < len(alternatives) and alternatives[n][1]):
        raise NotHere("not to be chosen")
    return alternatives[n][0]


def _decided(schema: Node, doc: dict, mark: Mark, chosen: Claim, who: Claim) -> dict:
    """The document with what was ``chosen`` in this place, and the question answered."""
    at, body, said = place(schema, doc, mark.path), _body(doc), chosen.value
    stays = chosen.key == in_use(mark).key
    if at.up is None and not stays:
        raise NotHere("a file is not deleted from the inside")
    new, gone = body if stays else _put(at, said), {}
    if said is MISSING and not stays and isinstance(at.node, Keyed):
        new, gone = _without_all(schema, body, new)
    marks, others = {}, []
    for entry in conflicts.entries(doc):
        other = next(iter(_marks([entry]).values()), None)
        if other is None:
            others.append(entry)        # a rule's, or nothing this version can read
        elif other.path != mark.path and (stays or mark.path not in conflicts.above(other.path)):
            new, left = _still(schema, body, new, other, gone)
            if left is not None:
                marks[left.path] = entry if left is other else conflicts.write(left)
    at = place(schema, new, mark.path)
    now = at.values[0]
    if now is not MISSING or isinstance(at.node, Record) \
            or isinstance(at.node, Keyed) and at.node.deletion_stands:
        late = max([who.at, *(_after(c.at) for c in mark.claims.values())])
        # (not for the file as a whole: that would be a copy of the file in the file)
        marks[mark.path] = conflicts.write(replace(
            mark, in_force=now if at.up else MISSING,
            claims={"": replace(who, value=said, at=late)}))
    found = [marks[path] for path in sorted(marks)] + others
    new = {**new, conflicts.KEY: found} if found else new
    return schema.arranged(new) if isinstance(schema, Record) else new


def _still(schema: Node, before: dict, now: dict, mark: Mark, gone: Names) -> tuple:
    """Another question of the document, once an answer has made ``now`` of ``before``:
    ``(the document, the question)``, None for one that has gone with an item.

    An alternative that names such an item goes with it. If it was in force, the newest of
    the others takes its place; if only one is left, there is nothing to ask. And a
    question whether an item stays is not decided by an answer about a part of it."""
    try:
        was, at = (place(schema, doc, mark.path) for doc in (before, now))
    except NotHere:
        return now, mark
    up: "_Place | None" = was
    while up is not None and up.up is not None:
        if isinstance(up.node, Keyed) and up.node.ids is not None \
                and up.key[0] in gone.get(up.node.ids.space, {}) \
                or _is_single(up.node, up.key) and mentions(up.node.item, up.key[0], gone) \
                or isinstance(up.node, Map) and mentions(up.node, up.key, gone):
            return now, None
        up = up.up
    leaf, value = node_at(was), at.values[0]
    left = {k: c for k, c in mark.claims.items() if not mentions(leaf, c.value, gone)}
    if len(left) < len(mark.claims):
        if not left:
            return now, None
        best = conflicts.in_force(left, entry=False)
        return _put(at, best.value), replace(mark, claims=left, in_force=best.value) \
            if len(left) > 1 else None
    if KEPT in [c.value for c in left.values()] and mark.in_force is not MISSING \
            and not equal(was.values[0], value) and value is not MISSING \
            and not edited(leaf, mark.in_force, was.values[0]):
        return now, replace(mark, in_force=value)
    return now, mark


def _after(at: str) -> str:
    """One second later: what is decided counts as later than all it was decided on, also
    where a clock is wrong."""
    try:
        return Author(datetime.fromisoformat(at).timestamp() + 1).stamp
    except (ValueError, OverflowError, OSError):
        return ""


def node_at(at: _Place) -> Node:
    """The node of what stands in a ``place``; of a ``single`` member it is a key of the map."""
    if at.up is None:
        return Value()
    return Value(follow=at.node.follow) if _is_single(at.node, at.key) \
        else _child(at.node, at.key)


def _put(at: _Place, new: Any) -> Any:
    """The document with ``new`` in this place, MISSING for nothing."""
    while at.up is not None:
        new = _with(at.node, at.up.values[0], at.key, new)
        at = at.up
    return new


def _with(node: Node, whole: Any, key: Any, part: Any) -> Any:
    """An object or a list with another part; the rest stays as it stands."""
    if isinstance(node, Keyed):
        items = rows(node, [] if whole is MISSING else whole)
        items.pop(key, None) if part is MISSING else items.update({key: part})
        return [*items.values()]
    whole = {} if whole is MISSING else whole
    if _is_single(node, key):
        out = {k: [m for m in v if m != key[0]] for k, v in whole.items()}
        if part is not MISSING:
            out[part] = _sorted_set([*out.get(part, ()), key[0]])
        return {k: v for k, v in out.items() if v}
    keys = key if isinstance(key, tuple) else (key,)
    new = {} if part is MISSING else part if isinstance(key, tuple) else {key: part}
    out = {k: v for k, v in {**whole, **new}.items() if k in new or k not in keys}
    if not isinstance(node, Record):
        return out
    for k, beside in node.tied.items():
        moved = getattr(node.fields[k], "moved", None)
        if moved is not None and k in out and set(beside) & set(keys):
            out[k] = moved(whole, out)
    return node.arranged(out)


def _without_all(schema: Node, before: dict, now: dict) -> "tuple[dict, Names]":
    """``now`` without what refers to the items it has lost since ``before``, as the app
    does it when a person deletes one. What goes along may have been referred to itself."""
    gone: Names = {}
    while (names := gone_items(schema, before, now)) != gone:
        gone, now = names, _without(schema, now, names)
    return now, gone


def _without(node: Node, value: Any, gone: Names) -> Any:
    node = pick(node, value)
    if isinstance(node, Record):
        out = {}
        for k, v in value.items():
            child = node.node_of(k)
            if not mentions(child, v, gone):
                out[k] = _without(child, v, gone)
            elif isinstance(child, Silent):
                out[k] = None           # (the input of a processor, the default chart)
            elif not child.optional:
                out[k] = v
        return out
    if isinstance(node, Map):
        out = {k: _without(node.item, v, gone) for k, v in value.items()
               if not mentions(node, k, gone)}
        return {k: v for k, v in out.items() if v or not value[k]}
    if isinstance(node, Set):
        return [m for m in value if not mentions(node, m, gone)]
    if isinstance(node, Keyed):
        return [_without(node.item, i, gone) for i in value if not stands_on(node, i, gone)]
    return value

