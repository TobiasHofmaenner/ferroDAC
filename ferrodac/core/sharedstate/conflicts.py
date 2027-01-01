"""Conflict marks: what a file says about a field two people changed differently.

A marked file carries, under the reserved key ``_conflicts``, one entry per field::

    {"field": "layout/panels[chart-3]/title",
     "label": "Chart \\"Pressure\\" > title",
     "base": "Pressure",
     "in_force": "P main",
     "values": [
       {"value": "Chamber pressure", "by": "Tobias", "bench": "Durga",
        "at": "2026-12-15T10:12:03Z", "commit": "ab12cd34"},
       {"value": "P main", "by": "Anna", "bench": "Apparatnix",
        "at": "2026-12-15T10:14:40Z", "commit": "9f8e7d65"}]}

``in_force`` is what the file itself holds while the question is open: the newest of
the values. A field nobody has (cleared, or not there in the base) has no ``value`` /
``base`` / ``in_force`` key; its alternative says ``"deleted": true``. For an item one
side deleted and the other edited, the other alternative says ``"kept": true``: the
item is in the file, and in ``in_force``. (Not in a list with ``deletion_stands``,
types.py: there the item is out of the file, and the alternative holds it as its
``value``.) The entry says nothing about the bench that merged, so every bench writes
the same one.

A mark is **open** as long as the field still holds ``in_force``. Whoever edits the
field has decided, also with a version that knows nothing of marks and carries the
entry along, or drops it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .text import loose, strict
from .types import MISSING

KEY = "_conflicts"
#: the order of the keys in an entry
ORDER = ("field", "label", "rule", "base", "in_force", "files", "values", "value",
         "deleted", "kept", "by", "bench", "at", "commit")
#: the version that wrote the first marks: an older one that drops them decided nothing
SINCE = "1.5.0"


class _Kept:
    def __repr__(self) -> str:
        return "KEPT"


#: the alternative to a deletion: the item as it stands in the file
KEPT: Any = _Kept()


@dataclass(frozen=True)
class Claim:
    """One alternative: a value, and who put it there."""
    value: Any
    at: str = ""
    commit: str = ""
    by: str = ""
    bench: str = ""

    @property
    def key(self) -> str:
        """Equal for equal values (no JSON text starts with a letter ``D`` or ``K``)."""
        return ("Deleted" if self.value is MISSING else "Kept" if self.value is KEPT
                else loose(self.value))

    @property
    def rank(self) -> tuple:
        """The newest is in force; the rest only makes the order total."""
        return self.at, self.commit, self.by, self.bench, self.key


@dataclass(frozen=True)
class Mark:
    """An entry, read. ``claims`` by ``Claim.key``."""
    path: str
    label: str
    base: Any
    in_force: Any
    claims: Mapping[str, Claim]

    @property
    def whole(self) -> bool:
        """Whether whole values stand against each other here (not: keep or delete)."""
        return any(c.value is not MISSING and c.value is not KEPT
                   for c in self.claims.values())


# --- the values that stand against each other ------------------------------------------

@dataclass(frozen=True)
class Stand:
    """What one side says about a field: its value, whether it differs from the base's,
    the mark it carries there (None: none, or not open any more), and whether the
    version that wrote it knows marks."""
    claim: Claim
    changed: bool
    mark: "Mark | None"
    knows_marks: bool


def add(claims: dict, claim: Claim) -> None:
    """One claim per value; who said it last counts."""
    have = claims.get(claim.key)
    if have is None or have.rank < claim.rank:
        claims[claim.key] = claim


def asks(mark: "Mark | None") -> "Mark | None":
    """The mark, if it is a question: one value is left of it when somebody has answered it
    (answer.py)."""
    return mark if mark is not None and len(mark.claims) > 1 else None


def weigh(base: "Claim | None", base_mark: "Mark | None", older: Stand,
          newer: Stand) -> dict:
    """The claims on a field after a merge; two or more are a conflict. ``base``: the
    base's value, None when a claim equal to it says nothing.

    A mark merges like a set of claims: what a side added is added, and what a side
    decided is decided for the claims it had before it. (Not for the same value, claimed
    again since: that is somebody's answer.) A side that decided, by an edit or by
    dropping the mark, claims its value against whatever is new. (Not when the question of
    the base was answered already, see ``asks``: who dropped that has decided nothing.)"""
    base_mark = asks(base_mark)
    claims: dict[str, Claim] = {}
    settled = base_mark.claims if base_mark is not None else {}
    both_open = bool(older.mark and newer.mark)
    fresh = {}
    for side, other in ((older, newer), (newer, older)):
        for key, claim in (side.mark.claims.items() if side.mark else ()):
            again = key in settled and settled[key].rank != claim.rank
            if key in settled and not again:
                if both_open and other.mark and key in other.mark.claims:
                    add(claims, claim)
            elif base is not None and key == base.key and other.changed and not again \
                    and not (claim.value is KEPT and side.changed) \
                    and not (other.mark and key in other.mark.claims):
                pass                    # the other side has moved on from this one
            else:
                add(claims, claim)
                fresh[id(side)] = True
    for side, other in ((older, newer), (newer, older)):
        closed = base_mark is not None and side.mark is None
        if side.changed or closed and (side.knows_marks or id(other) in fresh):
            own = side.claim
            add(claims, side.mark.claims.get(own.key, own) if side.mark else own)
    return claims


def in_force(claims: Mapping[str, Claim], entry: bool, deletion_stands: bool = False) -> Claim:
    """The newest claim. For an ``entry`` (an item of a list or map) a deletion never
    is: what somebody edited stays until it is decided. With ``deletion_stands``
    (types.py) it always is."""
    gone = [c for c in claims.values() if c.value is MISSING]
    if gone and deletion_stands:
        return gone[0]
    alive = [c for c in claims.values() if c.value is not MISSING] if entry else []
    return max(alive or claims.values(), key=lambda c: c.rank)


# --- in the file -----------------------------------------------------------------------

def write(mark: Mark) -> dict:
    """The entry of a mark."""
    out: dict = {"field": mark.path, "label": mark.label}
    if mark.base is not MISSING:
        out["base"] = mark.base
    if mark.in_force is not MISSING:
        out["in_force"] = mark.in_force
    out["values"] = []
    for c in sorted(mark.claims.values(), key=lambda c: c.rank):
        value = {"deleted": True} if c.value is MISSING else \
            {"kept": True} if c.value is KEPT else {"value": c.value}
        out["values"].append({**value, "by": c.by, "bench": c.bench, "at": c.at,
                              "commit": c.commit})
    return out


def read(doc: Any) -> "dict[str, Mark]":
    """The marks a document carries, by field; what is not a mark is passed over."""
    out: dict[str, Mark] = {}
    for e in entries(doc):
        where, values = (e.get("field"), e.get("values")) if isinstance(e, dict) \
            else (None, None)
        if not isinstance(where, str) or not isinstance(values, list):
            continue
        claims = dict(out[where].claims) if where in out else {}
        for v in values:
            if isinstance(v, dict) and v.keys() & {"value", "deleted", "kept"}:
                said = v["value"] if "value" in v else MISSING if "deleted" in v else KEPT
                add(claims, Claim(said, *(_text(v.get(k))
                                          for k in ("at", "commit", "by", "bench"))))
        if claims:
            out[where] = Mark(where, _text(e.get("label")), e.get("base", MISSING),
                              e.get("in_force", MISSING), claims)
    return out


def carried_rules(base: Any, older: Any, newer: Any) -> list:
    """The entries of rules that span several files (tree.py) after a merge of one:
    those both sides have or one added. ``tree.check`` then brings them up to date."""
    was, o, n = ({strict(e): e for e in entries(d) if is_rule(e)}
                 for d in (base, older, newer))
    return [e for k, e in sorted({**o, **n}.items()) if (k in o and k in n) or k not in was]


def entries(doc: Any) -> list:
    """The list under ``_conflicts``, whatever is in it; [] for none."""
    found = doc.get(KEY) if isinstance(doc, dict) else None
    return found if isinstance(found, list) else []


def is_rule(entry: Any) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("rule"), str)


def _text(v: Any) -> str:
    return v if isinstance(v, str) else ""


# --- where a mark points ---------------------------------------------------------------
# "layout/panels[chart-3]/title": a field of an object is /name, an entry of a map or of
# a keyed list is [key]. "~" escapes: "~0" is "~" itself; see _ESCAPES.

_ESCAPES = (("~", "~0"), ("/", "~1"), ("[", "~2"), ("]", "~3"))
_STEP = re.compile(r"/?([^/\[\]]+)|\[([^\]]*)\]")


def field_step(name: str) -> str:
    for ch, esc in _ESCAPES:
        name = name.replace(ch, esc)
    return "/" + (name or "~e")


def entry_step(key: "str | tuple", nth: int = 0) -> str:
    """``nth``: this many entries before it have the same id (a damaged file). A key
    ``(member,)`` is the question in which entry of a Map a ``single`` member stands:
    ``layout/routes[~>gauge-2]``."""
    if isinstance(key, tuple):
        return "[~>" + entry_step(key[0])[1:]
    key = key.replace("~", "~0").replace("]", "~3")
    return f"[{key}~+{nth}]" if nth else f"[{key}]"


def place(keys: Iterable[str], item: str) -> str:
    """The path of an item of the list these ``keys`` lead to."""
    return "".join(map(field_step, keys)).removeprefix("/") + entry_step(item)


def split(path: str) -> list:
    """The steps of a path: ``(is an entry, name or key, nth)``."""
    out = []
    for name, key in _STEP.findall(path):
        text, _, nth = (name or key).partition("~+")
        plain = _plain(text.removeprefix("~>"))
        out.append((not name, (plain,) if text.startswith("~>") else plain,
                    int(nth) if nth.isdecimal() else 0))
    return out


def fields(path: str) -> list:
    """Every field a path goes through: ``(the path of the object it is in, name)``."""
    return [(path[:m.start()], _plain(m[1])) for m in _STEP.finditer(path) if m[1]]


def last_entry(path: str) -> tuple:
    """``(the path of the list it is in, (id, nth))`` of the path of an item. The path
    of a field gives an id nobody has."""
    found = list(_STEP.finditer(path))
    if found and not found[-1][1]:
        _, key, nth = split(found[-1][0])[0]
        if isinstance(key, str):
            return path[:found[-1].start()], (key, nth)
    return "", ("", 0)


def above(path: str) -> list:
    """The path itself and those of all the places it is in, the document (``""``)
    included."""
    return ["", *(path[:i] for i, ch in enumerate(path) if ch in "/["), path]


def _plain(text: str) -> str:
    if text == "~e":
        return ""
    for ch, esc in reversed(_ESCAPES):
        text = text.replace(esc, ch)
    return text


def renamed_mark(mark: Mark, path: str, change: Any) -> Mark:
    """The mark at its new ``path``, ``change`` applied to every value in it."""
    def new(v: Any) -> Any:
        return v if v is MISSING or v is KEPT else change(v)
    return replace(mark, path=path, base=new(mark.base), in_force=new(mark.in_force),
                   claims=_claims(replace(c, value=new(c.value))
                                  for c in mark.claims.values()))


def with_values(mark: Mark, change: Any) -> Mark:
    """The mark with the item itself in place of "kept", and ``change`` applied to every
    value in it."""
    return replace(mark, in_force=change(mark.in_force), claims=_claims(
        replace(c, value=change(mark.in_force if c.value is KEPT else c.value))
        for c in mark.claims.values()))


def _claims(claims: Iterable[Claim]) -> dict:
    out: dict[str, Claim] = {}
    for c in claims:
        add(out, c)
    return out
