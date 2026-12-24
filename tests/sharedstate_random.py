"""Random schemas, documents and edits for the tests of ``core/sharedstate``, and a
checker that knows nothing of the engine.

A schema is made twice from one plain description (``SPEC``): as the engine's nodes
(``build``), and as the description itself, which ``Checker`` walks with its own code.

    ("value", {options})   ("silent",)   ("set", {options})
    ("record", {key: spec}, {group name: keys}, {options})
    ("map", spec, {options})   ("keyed", spec, {options})
    ("kind", {kind: spec})

Every value an edit writes is a new token ("o17"), so "nothing is lost" can be asked of
the bytes alone.
"""

from __future__ import annotations

import copy
import json
import re

from ferrodac.core.sharedstate import CONFLICTS, Kind
from ferrodac.core.sharedstate.types import (
    ByKind,
    Keyed,
    Map,
    Record,
    Set,
    Silent,
    Value,
    highest,
    newer_wins,
)

GONE = object()
NAMES = ["alpha", "beta", "gamma", "delta", "eps", "zeta"]
IDS = ["k1", "k2", "k3", "ä/4", "k5", "k]6", "k7"]


# --- schemas ---------------------------------------------------------------------------

def random_spec(rng, depth=3, top=True):
    """A Record at the top; below it anything."""
    kinds = ["value"] * 4 + ["silent", "set"]
    if depth > 0:
        kinds += ["record", "map", "keyed", "kind"] * 2
    what = "record" if top else rng.choice(kinds)
    options = {}
    if rng.random() < 0.5:
        options["optional"] = True
    if rng.random() < 0.3:
        options["since"] = "1.4.3"
    if what in ("value", "set"):
        return (what, options)
    if what == "silent":
        return ("silent",)
    if what == "map":
        return ("map", random_spec(rng, depth - 1, False), {"ordered": rng.random() < .4,
                                                            **options})
    if what == "keyed":
        return ("keyed", _record(rng, depth - 1, options, "id"), options)
    if what == "kind":
        return ("kind", {k: _record(rng, depth - 1, options, "kind") for k in ("chart", "bars")},
                options)
    return _record(rng, depth, options)


def _record(rng, depth, options, fixed=""):
    fields = {fixed: ("value", {})} if fixed else {}
    for name in rng.sample(NAMES, rng.randint(1, 5)):
        fields[name] = random_spec(rng, depth - 1, False)
    values = [k for k, s in fields.items() if s[0] == "value" and k != fixed]
    groups = {"pair": tuple(values[:2])} if len(values) > 2 and rng.random() < .5 else {}
    return ("record", fields, groups, options)


def build(spec):
    """The engine's nodes for a description."""
    what = spec[0]
    if what == "value":
        return Value(**spec[1])
    if what == "silent":
        return Silent(newer_wins, why="test")
    if what == "set":
        return Set(**spec[1])
    if what == "map":
        return Map(build(spec[1]), **spec[2])
    if what == "keyed":
        return Keyed("id", build(spec[1]), **spec[2])
    if what == "kind":
        return ByKind("kind", {k: build(s) for k, s in spec[1].items()}, other=Value(),
                      **spec[2])
    return Record({k: build(s) for k, s in spec[1].items()}, together=spec[2], **spec[3])


def kind_of(spec):
    return Kind("typed", build(spec))


# --- documents -------------------------------------------------------------------------

class Writer:
    """Makes documents and edits them. ``who`` starts every token it writes."""

    def __init__(self, rng, who):
        self.rng, self.who, self.n = rng, who, 0

    def token(self):
        self.n += 1
        return f"{self.who}{self.n}."

    def value(self, silent=False):
        t = ("~" if silent else "") + self.token()
        return self.rng.choice([t, t, t, [t, 1], {"x": t, "y": [None, True, 1.5]}])

    def make(self, spec, item_id=None, kind=None):
        rng, what = self.rng, spec[0]
        if what == "value":
            return self.value()
        if what == "silent":
            return self.value(silent=True)
        if what == "set":
            return sorted(self.token() for _ in range(rng.randint(0, 3)))
        if what == "map":
            return {k: self.make(spec[1]) for k in rng.sample(IDS, rng.randint(0, 4))}
        if what == "keyed":
            return [self.make(spec[1], item_id=i)
                    for i in rng.sample(IDS, rng.randint(0, 4))]
        if what == "kind":
            kind = rng.choice(sorted(spec[1]))
            return self.make(spec[1][kind], kind=kind)
        out = {k: self.make(s) for k, s in spec[1].items() if rng.random() < .8}
        out.update({"id": item_id} if item_id is not None else {})
        out.update({"kind": kind} if kind is not None else {})
        if rng.random() < .3:
            out["unknown " + rng.choice("ab")] = self.value()
        return out

    def edited(self, spec, value, p, item=False):
        """``value`` with some changes, each place changing with probability ``p``."""
        rng, what = self.rng, spec[0]
        if what in ("value", "silent"):
            return self.value(what == "silent") if rng.random() < p else value
        if what == "set":
            return sorted([v for v in value if rng.random() > p]
                          + ([self.token()] if rng.random() < p else []))
        if what == "kind":
            return self.edited(spec[1][value["kind"]], value, p, item)
        if what == "map":
            out = {k: self.edited(spec[1], v, p) for k, v in value.items()
                   if rng.random() > p}
            new = rng.choice(IDS)
            if rng.random() < p and new not in value:
                out[new] = self.make(spec[1])
            return self.shuffled(out, p)
        if what == "keyed":
            out = [self.edited(spec[1], v, p, True) for v in value if rng.random() > p]
            new = rng.choice(IDS)
            if rng.random() < p and new not in [v["id"] for v in value]:
                out.insert(rng.randint(0, len(out)), self.make(spec[1], item_id=new))
            return self.shuffled(out, p)
        out = {}
        for k, v in value.items():
            s = spec[1].get(k)
            if k in ("id", "kind"):
                out[k] = v
            elif rng.random() > p / 2:
                out[k] = self.edited(s or ("value",), v, p)
        for k, s in spec[1].items():
            if k not in value and k not in ("id", "kind") and rng.random() < p:
                out[k] = self.make(s)
        return out

    def shuffled(self, out, p):
        if self.rng.random() > p / 2:
            return out
        items = list(out.items() if isinstance(out, dict) else out)
        self.rng.shuffle(items)
        return dict(items) if isinstance(out, dict) else items


def without_order(value, rng):
    """The same document with the keys of its plain objects in another order. (Not of a
    map whose order is content: the caller passes only specs without one.)"""
    if isinstance(value, dict):
        items = [(k, without_order(v, rng)) for k, v in value.items()]
        rng.shuffle(items)
        return dict(items)
    return [without_order(v, rng) for v in value] if isinstance(value, list) else value


def odd(value, rng, p=0.04):
    """``value`` with some parts replaced by something no schema expects."""
    if rng.random() < p:
        return copy.deepcopy(rng.choice([
            None, True, 0, -0.0, 1e999, float("nan"), "", "x", [], {}, [None], [[]], {"": {}},
            {"id": 3}, [{"id": None}], [{"id": "k1"}, {"id": "k1"}], 10 ** 30, "\ud800",
            {"kind": ["chart"]}, ["b", "a", "a"], [{"id": "k1", "x": 1}, "k1", 5, None]]))
    if isinstance(value, dict):
        return {k: odd(v, rng, p) for k, v in value.items()}
    return [odd(v, rng, p) for v in value] if isinstance(value, list) else value


# --- the checker -----------------------------------------------------------------------

def canon(v):
    """Text of a value; own code on purpose (the engine has its own)."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, (int, float)):
        return repr(float(v))
    if isinstance(v, dict):
        return "{" + ",".join(json.dumps(k) + canon(v[k]) for k in sorted(v)) + "}"
    return "[" + ",".join(map(canon, v)) + "]"


def _esc(key):
    return key.replace("~", "~0").replace("]", "~3")


def facts(spec, value, path=""):
    """Everything a document says, as {(path, what): text}: a value at a path, a member
    of a set, an entry that is there; and, only for what counts as a conflict, that a
    container is there and the order of its entries. Nothing about what is Silent
    (of a Silent entry only that it is there, and only outside other entries)."""
    what = spec[0]
    if what == "silent":
        return {}
    if what == "kind":
        return facts(spec[1][value["kind"]], value, path)
    if what == "value":
        return {(path, "value"): canon(value)}
    if what == "set":
        return {(path, "member " + canon(v)): "" for v in value}
    out = {(path, "here"): ""}
    if what in ("map", "keyed"):
        for k, v in (value.items() if what == "map" else [(v["id"], v) for v in value]):
            here = f"{path}[{_esc(k)}]"
            if spec[1][0] != "set" and not (spec[1][0] == "silent" and "[" in path):
                out[here, "there"] = ""
            out.update(facts(spec[1], v, here))
        if what == "keyed" or spec[2]["ordered"]:
            out[path, "order"] = "|".join(p for p, w in out if w == "there")
        return out
    value = dict(value)
    for keys in spec[2].values():
        group = {k: value.pop(k) for k in keys if k in value}
        if group:
            out[f"{path}/{'+'.join(keys)}".removeprefix("/"), "value"] = canon(group)
    for k, v in value.items():
        out.update(facts(spec[1].get(k, ("value",)), v, f"{path}/{k}".removeprefix("/")))
    return out


def said(spec, base, side):
    """``side`` with what it left out without saying so as the base has it: a field its
    writer always writes, and one it does not know. (Versions are not looked at: the
    sides of these tests know every field.)"""
    what = spec[0]
    if what == "kind" and base["kind"] == side["kind"]:
        return said(spec[1][side["kind"]], base, side)
    if what == "record":
        kept = {k: v for k, v in base.items() if k not in side
                and not (k in spec[1] and spec[1][k][-1] != "silent"
                         and spec[1][k][-1].get("optional"))}
        return {**{k: said(spec[1].get(k, ("value",)), base[k], v) if k in base else v
                   for k, v in side.items()}, **kept}
    if what == "map":
        return {k: said(spec[1], base[k], v) if k in base else v for k, v in side.items()}
    if what == "keyed":
        was = {v["id"]: v for v in base}
        return [said(spec[1], was[v["id"]], v) if v["id"] in was else v for v in side]
    return side


class Checker:
    """Asserts that a merge of plain documents (no marks yet, same versions) kept every
    change of both sides, invented nothing, and asked only where it had to."""

    def __init__(self, spec, base, sides, result):
        self.spec, self.sides = spec, sides
        self.b, self.r = facts(spec, base), facts(spec, _body(result))
        self.f = [facts(spec, said(spec, base, s)) for s in sides]
        self.marks = {m["field"]: m for m in result.get(CONFLICTS, [])}

    def check(self):
        for mine, other in (self.f, self.f[::-1]):
            for key in {**self.b, **mine}:
                if self.b.get(key) != mine.get(key) and key[1] not in ("order", "here"):
                    self.change(key, mine, other)
        for key, text in self.r.items():
            assert key[1] in ("order", "here") or text in {f.get(key) for f in (self.b, *self.f)}, \
                f"invented: {key}"
        for path in self.marks:
            self.needed(path)

    def change(self, key, mine, other):
        path, what = key
        if key in mine:                                 # added or changed
            text = what.removeprefix("member ") if what != "value" else mine[key]
            assert self.r.get(key) == mine[key] or self.claimed(path, text), \
                f"lost: {key} {mine[key]}"
            return
        gone = [p for p in _entries_above(path) if (p, "there") not in mine]
        if gone and (path, what) != (gone[0], "there"):
            return                                      # said by the entry that is gone
        assert key not in self.r or self.claimed(path, None), f"undone: {key} removed"

    def claimed(self, path, text):
        """Whether a mark on this place, or on one it is in, holds this alternative
        (None: a deletion)."""
        for above in _above(path):
            for v in self.marks.get(above, {"values": []})["values"]:
                if text is None and "deleted" in v:
                    return True
                if text and "value" in v and (
                        text == "there" or tokens(text) <= tokens(canon(v["value"]))):
                    return True
        return False

    def needed(self, path):
        """Both sides changed what is marked, and not to the same."""
        def view(f):
            return {k: t for k, t in f.items()
                    if k[0] == path or k[0].startswith((path + "/", path + "["))}
        b, o, n = view(self.b), *map(view, self.f)
        assert o != b and n != b and o != n, f"no conflict at {path}"


def _body(doc):
    return {k: v for k, v in doc.items() if k != CONFLICTS}


def _above(path):
    """The path and those of the places it is in."""
    return [path] + [path[:i] for i, ch in enumerate(path) if ch in "/["]


def _entries_above(path):
    """The paths of the entries a place is in, the outermost first, itself included."""
    return [path[:m.end()] for m in re.finditer(r"\[[^\]]*\]", path)]


def tokens(text):
    """The tokens in a JSON text, without those of Silent places."""
    return set(re.findall(r'"([a-z]+\d+\.)"', text))
