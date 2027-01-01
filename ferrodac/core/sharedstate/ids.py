"""Ids that every bench counts for itself, and what refers to them.

Up to 1.4.6 a new panel is called ``chart-3`` because it is the third on this bench.
Two benches that each add one both make a ``chart-3``, and a merge that goes by the id
alone would mix two charts into one. So a Keyed list whose ids are counted says so
(``ids=Counted(...)``), and ``renames`` looks at every id that both sides added:

* the same item (``_one``): it merges field by field;
* two items: both stay. The older side's keeps the id. The other gets a new one, made
  from its own content, so that every bench makes the same, and everything on its side
  that refers to it follows (``follow``: the nodes of the schema say where ids stand).

Whoever made that other one goes on calling it ``chart-3``, until the bench has the
merge. So the next merge first looks whether a side has an item of the base under a new
id, and calls it that everywhere (``renumbered``). Else what they did to their own chart
since would go to the one that has the id now.

An item is more than its entry in the list: the channels routed into a chart stand
elsewhere in the file. So where one side deleted an item and the other edited it or its
links, the item stays, and with it what the deleting side took away because it referred
to it (``kept_items``, ``mentions``): a chart that is kept keeps its curves.

The engine calls both once, before it merges, on the whole documents. Other files that
name such ids are followed in tree.py.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property, partial
from typing import Any

from . import conflicts
from .text import loose
from .types import (
    MISSING,
    ByKind,
    Keyed,
    Map,
    Node,
    Record,
    Set,
    edited,
    equal,
    essence,
    pick,
)

#: {space: {id: its new id}}
Names = Mapping[str, Mapping[str, str]]

_UNIQUE = re.compile(r".*u[0-9a-f]{10}", re.DOTALL)


def unique_id(prefix: str, seed: str) -> str:
    """An id no other bench makes by accident: ``chart-`` -> ``chart-u4be1c0d2f9``. For
    a new item the seed is random; a merge seeds it with the item's content. The tail
    is not a number, so the counters of the versions up to 1.4.6 step over it."""
    return f"{prefix}u{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:10]}"


def is_unique(item_id: str) -> bool:
    """Whether an id is of the form ``unique_id`` makes."""
    return _UNIQUE.fullmatch(item_id) is not None


@dataclass(frozen=True, eq=False)
class Counted:
    """For ``Keyed(ids=...)``: the ids of this list are counted per bench.

    ``space`` names them, for ``ref``. ``links(document)`` gives, per id, what is
    connected to that item (the channels routed into a panel): something new there is
    an edit of the item. Ids stand in them as they are in the document. ``kind`` and
    ``title`` read those two from an item; None when it has none, and two without a
    title are not alike for that. All three get content as found in a file, so they must
    cope with any.

    ``tells``: ``kind`` says which one an item is, not only what sort of thing: a trend
    cursor by its mass. Then a link to one that is new itself still tells two items
    apart: a chart of N2 is not one of CO2.

    ``on``: the ``(space, key)`` of the item this one cannot be without: a reading, and
    its camera view. Where the reading stays or is new, the view is not deleted unasked,
    and one that stays keeps all its readings."""
    space: str
    links: Callable[[dict], Mapping[str, Iterable[str]]] = lambda doc: {}
    kind: Callable[[dict], Any] = lambda item: item.get("kind")
    title: Callable[[dict], Any] = lambda item: item.get("title")
    tells: bool = False
    on: "tuple[str, str] | None" = None


def ref(space: str, *forms: str) -> Callable[[str, Names], str]:
    """For ``follow=(...)``: the text holds an id of ``space`` in one of these forms.
    ``{}`` is the id, a final ``*`` is anything: ``ref("panel", "{}", "{}#*")``. With
    no form the text is the id itself."""
    patterns = [re.compile(re.escape(f).replace(r"\{\}", "(.+?)").replace(r"\*", "(?:.*)"),
                           re.DOTALL) for f in forms or ("{}",)]

    def renamed(text: str, names: Names) -> str:
        known = names.get(space, {})
        for pattern in patterns if known else ():
            m = pattern.fullmatch(text)
            if m and m[1] in known:
                return text[:m.start(1)] + known[m[1]] + text[m.end(1):]
        return text
    return renamed


def counted_lists(node: Node) -> "list[tuple[tuple, Keyed]]":
    """Every list with counted ids, and the keys that lead to it."""
    return [(path, n) for path, n in _below(node) if isinstance(n, Keyed) and n.ids is not None]


def counted_ids(schema: Node, doc: dict) -> "list[tuple[str, str]]":
    """``(space, id)`` of every item in those lists of a document."""
    return [(node.ids.space, i) for path, node in counted_lists(schema)
            for i in _first_rows(node, _at(doc, path))]


def _below(node: Node, path: tuple = ()) -> Iterable[tuple[tuple, Node]]:
    if isinstance(node, Record):
        for key, child in node.fields.items():
            yield from _below(child, (*path, key))
    else:
        yield path, node


#: in place of an id that is not said, and around one in a link (no app writes it)
_NEW = "\0"
#: how much of a new id is not its head: u and 10 digits
_TAIL = 11
_MARKED = re.compile("\0([^ \0]*) ([^\0]*)\0")


def _head(item_id: str) -> str:
    return item_id.rstrip("0123456789")


class _Told:
    """The items of a document without the ids in ``unsaid`` ({space: ids}): what such an
    id stands for differs between two documents, or before and after a merge. So where an
    item refers to one, the item it refers to counts instead if that one ``tells``, and
    nothing else."""

    def __init__(self, schema: Node, doc: dict, unsaid: Mapping[str, Iterable[str]]):
        self.lists = {node.ids.space: (node, _first_rows(node, _at(doc, path)))
                      for path, node in counted_lists(schema)}
        self.unsaid = {space: dict.fromkeys(ids, _NEW) for space, ids in unsaid.items()}
        self.marked = follow(schema, doc, {
            space: {i: f"{_NEW}{space} {i}{_NEW}" for i in ids} for space, ids in unsaid.items()})

    @cached_property
    def links(self) -> dict:
        return {space: node.ids.links(self.marked) for space, (node, _) in self.lists.items()}

    def item(self, space: str, item_id: str) -> dict:
        node, items = self.lists[space]
        return follow(node.item, items[item_id], self.unsaid)

    def into(self, space: str, item_id: str) -> frozenset:
        """What is connected to an item."""
        links = self.links[space].get(f"{_NEW}{space} {item_id}{_NEW}", ())
        return frozenset(t for link in links if (t := self._told(link)) is not None)

    def _told(self, link: str) -> "str | None":
        parts = _MARKED.split(link)             # text, space, id, text, space, id, text ...
        for n in range(1, len(parts), 3):
            node, items = self.lists.get(parts[n], (None, {}))
            if node is None or not node.ids.tells or parts[n + 1] not in items:
                return None
            parts[n + 1] = loose(node.ids.kind(self.item(parts[n], parts[n + 1])))
        return "".join(parts)

    def content(self, space: str, item_id: str) -> "str | None":
        """All an item says but its id, as text; None where it is not there."""
        node, items = self.lists[space]
        if item_id not in items:
            return None
        said = essence(node.item, {k: v for k, v in self.item(space, item_id).items()
                                   if k != node.key})
        return loose([None if said is MISSING else said, sorted(self.into(space, item_id))])


def _new_id(item_id: str, content: str) -> str:
    """The id an item gets that has to give up its own."""
    return unique_id(_head(item_id), loose([item_id, content]))


def _alone(schema: Node, doc: Any) -> _Told:
    """A document with none of its ids said. So the content of an item, and the id made
    from it, come from this document alone, and a later merge finds them again."""
    return _Told(schema, doc, {node.ids.space: _first_rows(node, _at(doc, path))
                               for path, node in counted_lists(schema)})


def renames(schema: Node, docs: "tuple[dict, dict, dict]", marks: tuple,
            sides: tuple) -> "tuple[tuple[Names, Names, Names], set]":
    """The new ids of the items of the base, of the older side and of the newer side;
    ``docs`` and ``marks`` (conflicts.py) in this order. ``sides``: the two ``Side``
    (merge3.py). And the places of the items that both sides have and the base has not,
    though they are older than the base."""
    out = renumbered(schema, docs, sides)
    if any(out):
        docs = tuple(follow(schema, d, names) for d, names in zip(docs, out, strict=True))
    lists = [(path, node, *(_first_rows(node, _at(doc, path)) for doc in docs))
             for path, node in counted_lists(schema)]
    both = []
    for path, node, b, o, n in lists:
        ids = [i for i in o if i in n and i not in b]
        when = [_added(node, path, side) for side in sides] if ids else ()
        both += [(path, node, i, [w.get(i, []) for w in when]) for i in ids]
    older = set()
    for path, _, i, added in both:
        at = conflicts.place(path, i)
        asked = [_was_deleted(m, at) for m in marks[1:]]
        if all(says or _has_not_added(i, side, when, any(asked))
               for says, side, when in zip(asked, sides, added, strict=True)):
            older.add(at)
    twice = [(path, node, i, added) for path, node, i, added in both
             if not is_unique(i) and conflicts.place(path, i) not in older]
    if not twice:
        return out, older
    # An item may refer to others whose ids are in question as well (a box to the new
    # charts in it).
    told = [_Told(schema, doc, {node.ids.space: rows_[side].keys() - rows_[0].keys()
                                for _, node, *rows_ in lists})
            for side, doc in ((1, docs[1]), (2, docs[2]))]
    alone = [_alone(schema, doc) for doc in docs[1:]]
    for _, node, i, added in twice:
        space = node.ids.space
        (a, into_a), (b, into_b) = ((t.item(space, i), t.into(space, i)) for t in told)
        if _one(node, a, b, into_a, into_b):
            continue
        new = [_new_id(i, t.content(space, i) or "") for t in alone]
        # The one that was added first keeps the id. But a side may hold the outcome
        # of this very question already (a merge of a merge, a hub record of what git
        # brought before): then that one stands.
        first, second = (min(when, default=side.claim(None).rank)
                         for when, side in zip(added, sides, strict=True))
        last = 0 if first > second else 1
        there = [t.lists[space][1] for t in told]
        if new[1 - last] in there[last] and new[last] not in there[1 - last]:
            last = 1 - last
        out[1 + last].setdefault(space, {})[i] = new[last]
    return out, older


def _added(node: Keyed, path: tuple, side: Any) -> dict:
    """When a side added the items of a list, ``{id: [...]}`` as something to compare:
    each of its changes that brought the id. (Of two, it kept the first, if they were
    merged on that side.)"""
    out: dict = {}
    for c in side.changes:
        was, now = (_first_rows(node, _at(doc, path)).keys() for doc in c.docs)
        for i in now - was:
            out.setdefault(i, []).append(c.claim(None).rank)
    return out


def _was_deleted(marks: dict, place: str) -> bool:
    """Whether a side asks if the item is to stay, or has the answer that it does: it is older
    than the base then, even when that has none. A third side had deleted it."""
    return place in marks and any(
        c.value in (MISSING, conflicts.KEPT) for c in marks[place].claims.values())


def _has_not_added(item_id: str, side: Any, added: list, asked: bool) -> bool:
    """Whether a side has the item from before, though the base has none: its history says so;
    or, when the other side asks (``asked``), that it was written by versions which do not count
    (``unique_id``): its screen still had the item, and the answer that it stays is no longer in
    the file. (One with a new id was added under another.)"""
    return not added and not is_unique(item_id) and (
        bool(side.changes) or asked and side.knows(conflicts.SINCE))


def renumbered(schema: Node, docs: tuple, sides: tuple) -> "tuple[dict, dict, dict]":
    """The items of the base that a side does not have under their id any more, though
    there is one with it: somebody else had made one with the same number. The new id is
    for the base, and for the side that does not know it yet. ``docs`` as in ``renames``,
    but it does not matter here which side is the older one."""
    out: tuple[dict, dict, dict] = {}, {}, {}
    seen: dict[int, _Told] = {}

    def content(doc: Any, space: str, i: str) -> "str | None":
        if id(doc) not in seen:
            seen[id(doc)] = _alone(schema, doc)
        return seen[id(doc)].content(space, i)

    for path, node in counted_lists(schema):
        space = node.ids.space
        base = _first_rows(node, _at(docs[0], path)).keys()
        lines = [_Line(node, path, base, doc, side.changes, partial(content, space=space))
                 for doc, side in zip(docs[1:], sides, strict=True)]
        for i in base:
            if is_unique(i) or not any(line.may_have_lost(i) for line in lines):
                continue
            was = content(docs[0], space, i) or ""
            now = [line.id_of(i, was) for line in lines]
            new = next((n for n in now if n not in (None, i)), _new_id(i, was))
            for names, old in zip(out, (i, *now), strict=True):
                if now != [i, i] and old not in (None, new):
                    names.setdefault(space, {})[old] = new
    return out


class _Line:
    """What became of the items of one list on one side."""

    def __init__(self, node: Keyed, path: tuple, base: Any, doc: Any, changes: Iterable,
                 content: Callable):
        def ids(doc: Any) -> Any:
            return _first_rows(node, _at(doc, path)).keys()
        self.doc, self.content, self.ids = doc, content, ids(doc)
        self.changes = [(c.docs, ids(c.docs[0]), ids(c.docs[1])) for c in changes]
        self.brought = {i for _, was, now in self.changes for i in now - was}
        self.fresh = sorted(i for i in self.ids - base if is_unique(i))
        self.heads = {i[:-_TAIL] for i in self.fresh}

    def may_have_lost(self, item_id: str) -> bool:
        return _head(item_id) in self.heads or item_id in self.brought and item_id in self.ids

    def id_of(self, item_id: str, was: str) -> "str | None":
        """The id an item of the base has here (``was``: its content there); None where it
        was deleted, and the one that has its id is another."""
        # What it was like: as in the base, and as somebody left it who changed it before
        # it got its new id, which a merge made from what it was like then.
        steps = [(self.content(a, i=item_id), self.content(b, i=item_id))
                 for (a, b), *_ in self.changes]

        def since(contents: set) -> set:
            while more := {b for a, b in steps if a in contents and b} - contents:
                contents = contents | more
            return contents
        contents = since({was})
        ids = {_new_id(item_id, c) for c in contents}
        for i in self.fresh:
            if i in ids:
                return i
        if item_id not in self.ids:
            return item_id
        if self.content(self.doc, i=item_id) in contents:
            return item_id
        # It may have got the id from something older than the base, if two merges met.
        for i in self.fresh:
            if i not in self.brought and self.content(self.doc, i=i) in contents:
                return i
        # Deleted, and the one with its number is another? Unless that one has a new id.
        gone = (None in (b for a, b in steps if a in contents)
                or any(ids & (a - b) for _, a, b in self.changes))
        others = since({b for a, b in steps if a is None and b})
        return None if gone and others and not self.ids & {
            _new_id(item_id, c) for c in others} else item_id


def kept_items(schema: Node, base: dict, older: dict, newer: dict,
               asked: "tuple[set, set]") -> "tuple[dict, dict]":
    """What the older side, and what the newer side, deleted while the other changed
    it. As names, so that ``mentions`` finds what refers to these items. ``asked``: the
    places in the older and in the newer side with a question the base did not have;
    behind it is an edit that the item itself may not show."""
    out: tuple[dict, dict] = {}, {}
    lists = {node.ids.space: (path, node, *(_first_rows(node, _at(doc, path))
                                            for doc in (base, older, newer)))
             for path, node in counted_lists(schema)}
    for i, doc in ((0, newer), (1, older)):
        gone: dict[str, list] = {}              # on this side, and not on the other
        for space, (path, node, b, *sides) in lists.items():
            there = sides[1 - i]
            gone[space] = [k for k in b if k not in sides[i] and k in there]
            if not gone[space]:
                continue
            was, now = (node.ids.links(d) for d in (base, doc))
            inputs = _inputs(schema, asked[1 - i])
            out[i][space] = {
                k: k + _NEW for k in gone[space]
                if edited(node.item, b[k], there[k])
                or conflicts.place(path, k) in asked[1 - i]
                or any(mentions(sink, text, {space: {k: k + _NEW}}) for sink, text in inputs)
                or not frozenset(now.get(k, ())) <= frozenset(was.get(k, ()))}
        for space, (_, node, b, *sides) in lists.items():
            on, key = node.ids.on or ("", "")
            for k, item in sides[1 - i].items() if gone.get(on) else ():
                its = item.get(key)
                if its in gone[on] and (k not in b or k in out[i].get(space, ())
                                        or not equal(its, b[k].get(key))):
                    out[i][on][its] = its + _NEW
            out[i].setdefault(space, {}).update({
                k: k + _NEW for k, item in b.items() if k not in sides[i]
                and stands_on(node, item, out[i])})
    return out


def stands_on(node: Keyed, item: Any, kept: Names) -> bool:
    """Whether an item is on one that is kept, and so comes back with it."""
    space, key = node.ids.on if node.ids is not None and node.ids.on else ("", "")
    return bool(kept.get(space)) and isinstance(item, dict) and \
        isinstance(its := item.get(key), str) and its in kept[space]


def _inputs(schema: Node, asked: set) -> list:
    """The inputs that take one source and are among the ``asked`` places, each with the
    node that says which item it belongs to."""
    out = []
    for path, node in _below(schema):
        head = conflicts.place(path, "")[:-1] + "~>"
        if isinstance(node, Map) and node.single:
            out += [(node.item, conflicts.split(p)[-1][1][0]) for p in asked
                    if p.startswith(head) and p.endswith("]")]
    return out


def gone_items(schema: Node, base: dict, side: dict) -> Names:
    """What a side deleted, as names for ``mentions``."""
    out: dict = {}
    for path, node in counted_lists(schema):
        there = _first_rows(node, _at(side, path))
        out.setdefault(node.ids.space, {}).update(
            {i: i + _NEW for i in _first_rows(node, _at(base, path)) if i not in there})
    return out


def mentions(node: Node, text: Any, names: Names) -> bool:
    """Whether a text (a value, a member, a key: whatever ``node.follow`` is applied
    to) refers to one of the named items."""
    return isinstance(text, str) and renamed(node, text, names) != text


def _at(doc: Any, path: tuple) -> Any:
    for key in path:
        doc = doc.get(key) if isinstance(doc, dict) else None
    return doc


def _first_rows(node: Keyed, items: Any) -> dict:
    """{id: item}, the first of each id."""
    out: dict = {}
    for item in items if isinstance(items, list) else ():
        i = item.get(node.key) if isinstance(item, dict) else None
        if isinstance(i, str) and i:
            out.setdefault(i, item)
    return out


def _one(node: Keyed, a: dict, b: dict, into_a: frozenset, into_b: frozenset) -> bool:
    """Whether two items with the same id, added on two sides, are one and the same:
    equal, links included; or of one kind and either linked to something in common, or
    with the same title and at least one of them linked to nothing yet."""
    if into_a == into_b and not edited(node.item, a, b):
        return True
    if loose(node.ids.kind(a)) != loose(node.ids.kind(b)):
        return False
    return bool(into_a & into_b) or (
        (title := node.ids.title(a)) is not None and not (into_a and into_b)
        and loose(title) == loose(node.ids.title(b)))


def follow(node: Node, value: Any, names: Names) -> Any:
    """The value with every reference to a renamed id, and the ids themselves,
    renamed: a copy where something changes, the value itself where nothing does."""
    node = pick(node, value)
    if isinstance(node, Record):
        return _each(value, lambda k, v: (k, follow(node.node_of(k), v, names)))
    if isinstance(node, Map):
        return _each(value, lambda k, v: (renamed(node, k, names),
                                          follow(node.item, v, names)))
    if isinstance(node, Keyed):
        return [follow_item(node, item, names) for item in value]
    if isinstance(node, Set):
        return [renamed(node, v, names) if isinstance(v, str) else v for v in value]
    if isinstance(node, ByKind) or not node.follow:
        return value
    return _strings(value, lambda s: renamed(node, s, names))


def follow_item(node: Keyed, item: Any, names: Names) -> Any:
    """One item of a Keyed list, its own id included."""
    old = item.get(node.key) if isinstance(item, dict) else None
    new = new_id(node, old, names) if isinstance(old, str) else old
    item = follow(node.item, item, names)
    return item if new == old else {k: new if k == node.key else v
                                    for k, v in item.items()}


def new_id(node: Keyed, item_id: str, names: Names) -> str:
    """The id of an item of this list after the renames."""
    return item_id if node.ids is None else \
        names.get(node.ids.space, {}).get(item_id, item_id)


def renamed(node: Node, text: str, names: Names) -> str:
    """A text that may name an id, after every ``follow`` of its node."""
    for f in node.follow:
        text = f(text, names)
    return text


def _each(value: dict, change: Callable) -> dict:
    """``value`` with every (key, value) changed. A new key never replaces one that is
    there already: then the entry keeps its old key, rather than be lost."""
    out: dict = {}
    for k, v in value.items():
        new, v = change(k, v)
        out[new if new == k or (new not in value and new not in out) else k] = v
    return out


def _strings(value: Any, change: Callable[[str], str]) -> Any:
    """A copy of ``value`` with every string in it changed, object keys included.
    Without recursion, as this is what lies below the schema (text.py)."""
    if isinstance(value, str):
        return change(value)
    if not isinstance(value, (dict, list)):
        return value
    top: Any = type(value)()
    todo: list[Any] = [(value, top)]
    while todo:
        old, new = todo.pop()
        for k, v in (old.items() if isinstance(old, dict) else enumerate(old)):
            if isinstance(v, (dict, list)):
                copy: Any = type(v)()
                todo.append((v, copy))
                v = copy
            elif isinstance(v, str):
                v = change(v)
            if isinstance(new, list):
                new.append(v)
            elif isinstance(k, str):
                k2 = change(k)
                new[k2 if k2 not in old and k2 not in new else k] = v
    return top
