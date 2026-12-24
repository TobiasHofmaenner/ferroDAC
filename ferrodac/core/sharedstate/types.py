"""The types a schema is made of: how each part of a shared file merges.

A schema describes one JSON file from the top down, with these nodes:

    Value      one value, compared and taken as a whole: a title, a range, an object
               nobody edits in halves. Changed on both sides: a conflict.
    Set        a list whose order means nothing. The adds and removes of both sides
               are taken. Never a conflict.
    Record     an object with known keys, each with its own node. Keys the schema
               does not know (a later version's) are kept, each as one Value.
    Map        an object whose keys are data (channel -> name), all of one node.
    Keyed      a list of objects that carry an id (panels), all of one node.
    ByKind     the node depends on a key of the object (a panel's ``kind``).
    Silent     never asks: a rule picks the value, and ``why`` says why that loses
               nothing a person wants. What the app rewrites by itself is Silent: it
               also does not count as an edit when the other side deleted the item.

Two things can go missing, and they differ:

* a **field** of a Record. A side whose version did not know it yet (``since``), or
  that is a hub record and cannot carry it (``in_record=False``), has not said
  anything about it: the other side's value stays, else the base's. The same goes for
  a field today's writers always write, and for every key the schema does not know.
  Only an ``optional`` field (the writers leave it out when it is empty) is cleared
  by being left out.
* an **entry** of a Map or a Keyed list. Missing means deleted.

What only some files need is an option of the node, described there: ``Silent.goes_with``,
``Map.sticky``, ``Map.single``, ``Keyed.deletion_stands``, ``Keyed.empty_is_all``.

A whole schema, of a file with named instruments::

    INSTRUMENTS = Record({
        "version": Silent(highest, why="the format number: a newer writer raises it"),
        "instruments": Keyed("id", Record({
            "id": Value(),
            "label": Value("label"),
            "range": Value("range", since="1.5.1", optional=True),
            "tags": Set(optional=True),
        }), name=titled("Instrument", "label")),
    })

The keys of a Record are written in the order given here. ``REST`` as a key says where
the unknown ones go (sorted); without it they go last. So the schema, not a side's
habit, decides the order, and the same content always gives the same bytes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import KW_ONLY, dataclass, field
from functools import cached_property, lru_cache
from typing import Any

from .text import loose, same, strict


class _Missing:
    """What a side holds where it has no such key: neither ``None`` nor ``{}``."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()

#: as a key of a Record: the place of every key the schema does not know, and its node
REST = "*"


@dataclass(frozen=True, eq=False, kw_only=True)
class Node:
    """What every node can say about itself."""
    #: what a person calls it, in the conflict list ("" for a mere container)
    label: str = ""
    #: the version that wrote this field first ("": it was always there)
    since: str = ""
    #: the writers leave the field out when it is empty
    optional: bool = False
    #: a hub record carries this field
    in_record: bool = True
    #: where this text names an id that may get a new one: ``ids.ref(...)`` functions
    follow: tuple = ()


@dataclass(frozen=True, eq=False)
class Value(Node):
    """One value. ``order``: the keys of the objects inside it, at any depth, in the
    order the app writes them. ``follow`` is applied to every string in it, the keys
    of its objects included. ``default``: what a missing field means, and what the app
    writes there by itself sooner or later: not an edit, and no difference."""
    label: str = ""
    _: KW_ONLY
    order: tuple = ()
    default: Any = MISSING


@dataclass(frozen=True, eq=False)
class Silent(Node):
    """``rule(base, older, newer)`` gives the value; each of them may be MISSING, and
    the older side is the one whose newest change is older. ``why`` is required, as
    this is the only type that drops a change without a word.

    ``goes_with``: other fields of the same object this one only makes sense with (the
    position of a slider, counted in steps of its range). If only one side has what
    those fields end up as, its value is taken, whatever the rule says."""
    rule: Callable[[Any, Any, Any], Any]
    _: KW_ONLY
    why: str
    order: tuple = ()
    goes_with: tuple = ()


@dataclass(frozen=True, eq=False)
class Set(Node):
    """A list whose order means nothing, written sorted. ``follow`` is applied to its
    members. As an entry of a Map a missing Set is an empty one."""
    label: str = ""


@dataclass(frozen=True, eq=False)
class Record(Node):
    """An object with known keys. ``together`` names keys that only make sense as one
    value, ``{"y range": ("y_min", "y_max")}``: they change, and conflict, as one."""
    fields: Mapping[str, Node]
    _: KW_ONLY
    together: Mapping[str, tuple] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, keys in self.together.items():
            if not all(isinstance(self.fields.get(k), Value) for k in keys):
                raise TypeError(f"together {name!r}: every key of it must be a Value")
        for name, keys in self.tied.items():
            if not all(k in self.fields and k not in self.tied for k in keys):
                raise TypeError(f"goes_with of {name!r}: not a field, or tied itself")

    @cached_property
    def defaults(self) -> dict:
        return {k: f.default for k, f in self.fields.items()
                if isinstance(f, Value) and f.default is not MISSING}

    @cached_property
    def tied(self) -> dict:
        return {k: f.goes_with for k, f in self.fields.items()
                if isinstance(f, Silent) and f.goes_with}

    def node_of(self, key: str) -> Node:
        return self.fields.get(key) or self.fields.get(REST) or WHOLE

    def arranged(self, value: dict) -> dict:
        """The object with its keys in the order they are written."""
        rank = {k: i for i, k in enumerate(self.fields)}
        rest = rank.get(REST, len(rank))
        return {k: value[k] for k in sorted(value, key=lambda k: (rank.get(k, rest), k))}


@dataclass(frozen=True, eq=False)
class Map(Node):
    """An object whose keys are data. Written sorted, unless its order is content
    (``ordered``: the routes of a layout, whose order is that of the curves); then it
    is merged like that of a Keyed list. ``follow`` is applied to its keys.

    ``single``, for a Map of Sets (source -> inputs): ``single(member)`` says that the
    member can stand in one entry only, as an input that takes one source. Which entry
    that is, is one value: two sides that connect different sources to it conflict,
    where taking both would only make the app drop one. An entry without members is
    then left out.

    ``sticky``: its writers also leave entries out that nobody deleted. An entry then
    only goes with the item its key names (``follow``).

    ``name(key, documents)`` is what a person calls an entry, or a ``single`` member:
    for a map whose keys are ids. ``documents`` are those of the merge that are there,
    the base first, to look up what else the file says about the key."""
    item: Node
    _: KW_ONLY
    ordered: bool = False
    single: "Callable[[str], bool] | None" = None
    sticky: bool = False
    name: "Callable[[str, tuple], str] | None" = None

    def __post_init__(self) -> None:
        if self.single and not isinstance(self.item, Set):
            raise TypeError("single: only for a Map of Sets")


@dataclass(frozen=True, eq=False)
class Keyed(Node):
    """A list of objects told apart by their ``key``. Its order merges too, and never
    conflicts: one side's new order is taken (both: the newer side's), and an added
    item follows the one it followed on its own side. ``name(item)`` is what a person
    calls an item (``titled``). ``ids`` says when an id added on both sides means two
    different items (ids.py); without it the same id is the same item.

    ``deletion_stands``: where one side deleted an item and the other edited it, the
    item is gone while the question is open, and the mark holds it. For items that do
    something by being there.

    ``empty_is_all``: an empty list means "all", not "none". So to empty it is a choice
    against every list, and two lists never merge to an empty one: both are a conflict
    about the list as a whole."""
    key: str
    item: Node
    _: KW_ONLY
    name: "Callable[[dict], str] | None" = None
    ids: Any = None
    deletion_stands: bool = False
    empty_is_all: bool = False


@dataclass(frozen=True, eq=False)
class ByKind(Node):
    """``kinds[value[key]]`` is the node; ``other`` for a kind that is not listed. Two
    objects of different kinds are not merged field by field: each is one value.
    ``key`` may be several keys: then every combination is a kind of its own."""
    key: "str | tuple"
    kinds: Mapping[str, Node]
    other: Node


#: how anything a schema does not know is treated
WHOLE = Value()


def titled(word: str, key: str = "title", *, kind: str = "") -> Callable[[dict], str]:
    """A ``name`` for a Keyed list: ``Chart "Pressure"``. ``key`` holds the title,
    ``kind`` (when given) the word to use instead of ``word``."""
    def name(item: dict) -> str:
        what, title = item.get(kind) if kind else None, item.get(key)
        what = what[:1].upper() + what[1:] if isinstance(what, str) and what else word
        return f'{what} "{title}"' if isinstance(title, str) and title else ""
    return name


# --- what a value is under its node ---------------------------------------------------

_SHAPE = {Record: dict, Map: dict, Keyed: list, Set: list}


def fits(node: Node, value: Any) -> bool:
    """Whether a value has the JSON type its node needs."""
    if isinstance(node, Map) and node.single and isinstance(value, dict):
        return all(isinstance(v, list) for v in value.values())
    return isinstance(value, _SHAPE.get(type(node), object))


def pick(node: Node, *values: Any) -> Node:
    """The node for these values: a ByKind resolved, and WHOLE where the values do not
    fit the node (a hand edit, a foreign tool) or are of different kinds. So one odd
    item is one value that conflicts by itself, and never stops a merge."""
    if isinstance(node, (Value, Silent)):
        return node
    values = tuple([v for v in values if v is not MISSING])
    if isinstance(node, ByKind):
        if not all(isinstance(v, dict) for v in values):
            return WHOLE
        kinds = {loose(kind): kind for v in values for kind in (
            [v.get(k) for k in node.key] if isinstance(node.key, tuple)
            else v.get(node.key),)}
        if len(kinds) != 1:
            return WHOLE if kinds else node.other
        kind = next(iter(kinds.values()))
        node = node.kinds.get(kind, node.other) if isinstance(kind, str) else node.other
    return node if all([fits(node, v) for v in values]) else WHOLE


def rows(node: Keyed, items: list) -> dict:
    """``{(id, n): item}`` of a list, n counting the items that share an id (a damaged
    file). An item without a readable id stands for itself: ``("", its text)``."""
    out: dict = {}
    for item in items:
        rid = item.get(node.key) if isinstance(item, dict) else None
        n = 0
        while ((k := (rid, n) if isinstance(rid, str) and rid
                else ("", f"{loose(item)} {n}")) in out):
            n += 1
        out[k] = item
    return out


def essence(node: Node, value: Any) -> Any:
    """What a person put there: the value without anything Silent, defaults, empty
    containers, and the order of entries (which the app changes by itself). Two values
    with the same essence differ in churn only."""
    node = pick(node, value)
    if value is MISSING or isinstance(node, Silent):
        return MISSING
    if isinstance(node, Set):
        return sorted({loose(v) for v in value}) or MISSING
    if isinstance(node, Record):
        parts = {k: essence(node.node_of(k), v) for k, v in value.items()}
    elif isinstance(node, Map):
        parts = {k: essence(node.item, v) for k, v in value.items()}
    elif isinstance(node, Keyed):
        parts = {f"{n} {k}": essence(node.item, v) for (k, n), v in rows(node, value).items()}
    else:
        return MISSING if isinstance(node, Value) and equal(value, node.default) else value
    return {k: v for k, v in parts.items() if v is not MISSING} or MISSING


def edited(node: Node, a: Any, b: Any) -> bool:
    """Whether a person changed something between ``a`` and ``b``."""
    if equal(a, b, strict):             # the usual case, and much the fastest to tell
        return False
    a, b = essence(node, a), essence(node, b)
    if a is MISSING or b is MISSING:
        return a is not b
    return not same(a, b, loose)


def orders(node: Node, value: Any) -> list:
    """The key order of every Map whose order is content: the one thing in a document
    that comparing it with sorted keys does not see."""
    if not _has_order(node):
        return []
    node = pick(node, value)
    if isinstance(node, Record):
        return [found for k in sorted(value) if (found := orders(node.node_of(k), value[k]))]
    if isinstance(node, Map):
        below = [found for k in sorted(value) if (found := orders(node.item, value[k]))]
        return [list(value), below] if node.ordered else below
    if isinstance(node, Keyed):
        return [found for v in value if (found := orders(node.item, v))]
    return []


@lru_cache(maxsize=4096)
def _has_order(node: Node) -> bool:
    """Whether there is an ordered Map in this part of a schema at all."""
    if isinstance(node, Record):
        return any(map(_has_order, node.fields.values()))
    if isinstance(node, ByKind):
        return any(map(_has_order, (*node.kinds.values(), node.other)))
    return isinstance(node, Map) and node.ordered or \
        isinstance(node, (Map, Keyed)) and _has_order(node.item)


def same_document(schema: Node, a: Any, b: Any) -> bool:
    """Whether two documents (None: absent) say the same, however they are laid out."""
    return a is b if a is None or b is None else same_item(schema, a, b)


def same_item(node: Node, a: Any, b: Any) -> bool:
    """The same for a part of a document (MISSING: absent)."""
    return equal(a, b, strict) and (a is MISSING or orders(node, a) == orders(node, b))


# --- three-way, one value -------------------------------------------------------------

#: ``one_sided`` when both sides changed the value, and not to the same
BOTH: Any = object()


def one_sided(base: Any, older: Any, newer: Any) -> Any:
    """The value when at most one side changed it, or both to the same; else BOTH.
    First to the letter, then with 1 and 1.0 as equal: a number that was only
    rewritten never stands against an edit."""
    for how in (strict, loose):
        if equal(older, base, how):
            return newer
        if equal(newer, base, how):
            return older
        if equal(older, newer, how):
            return newer
    return BOTH


def equal(a: Any, b: Any, how: Callable[[Any], str] = loose) -> bool:
    """``text.same`` for values that may be MISSING."""
    return a is b if a is MISSING or b is MISSING else same(a, b, how)


# --- the rules a Silent can have ------------------------------------------------------

def newer_wins(base: Any, older: Any, newer: Any) -> Any:
    """One side's change is taken; of two, the newer side's."""
    got = one_sided(base, older, newer)
    return newer if got is BOTH else got


def not_empty(base: Any, older: Any, newer: Any) -> Any:
    """What is there counts more than nothing (an empty text or list, or no field), for
    what the app empties by itself. Between two that are there as ``newer_wins``."""
    there = [v for v in (older, newer) if v is not MISSING and v not in ("", [], None)]
    return there[0] if len(there) == 1 else newer_wins(base, older, newer)


def later(rank: Callable[[Any], Any]) -> Callable[[Any, Any, Any], Any]:
    """One side's change is taken; of two, the one that ranks higher (a stamp inside
    the value), and of equals the newer side's. ``rank`` must cope with any value."""
    def rule(base: Any, older: Any, newer: Any) -> Any:
        got = one_sided(base, older, newer)
        if got is not BOTH:
            return got
        if older is MISSING or newer is MISSING:
            return older if newer is MISSING else newer
        return older if rank(older) > rank(newer) else newer
    return rule


def highest(base: Any, older: Any, newer: Any) -> Any:
    """The higher of two numbers, or of two texts (time stamps of one format)."""
    return _outer(older, newer, max)


def lowest(base: Any, older: Any, newer: Any) -> Any:
    """The lower of two numbers, or of two texts."""
    return _outer(older, newer, min)


def _outer(older: Any, newer: Any, choose: Callable) -> Any:
    for kind in ((int, float), str):
        good = [v for v in (older, newer)
                if isinstance(v, kind) and not isinstance(v, bool) and v == v]
        if good:                        # an odd value never beats a readable one
            return choose(good)
    return older if newer is MISSING else newer
