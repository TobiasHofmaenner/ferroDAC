"""What spans several files of one tree: rules, and the ids of a layout in other files.

Some things only go wrong between files: two benches each add a campaign with the label
"Bake-out", in two files, and each file merges cleanly. A ``Rule`` finds such a clash,
and ``check`` writes it into the ``_conflicts`` of every file involved::

    {"field": "label", "label": "Campaign \\"Bake-out\\" > label",
     "rule": "campaign labels are unique", "in_force": "Bake-out",
     "files": ["campaigns/20261215-k3f9x2/campaign.json"]}

``files`` are the others involved. Nothing else in the files changes: a rule asks, it
does not repair.

The contract:

* ``check`` runs after every merge that changed a file one of the rules looks at, on the
  whole merged tree (all files the rules' patterns match, not only the changed ones).
* Its result depends only on those files, so every bench writes the same bytes.
* It brings the entries up to date: a clash that is over loses its entry, in all files.
  So such an entry closes by itself once somebody changed one of the values, and
  ``merge3`` only carries it along.
* A file that cannot be read takes part in no rule.

And a merge of a layout can give an item another id (ids.py). The name of a channel, its
colour and the channels of a procedure stand in other files, and say ``cv/det1`` for a
reading of that layout. ``follow_ids`` makes them follow, **before** they are merged:
else what Anna called her reading is the name of Bob's, and her procedure runs on his.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import conflicts, text
from .files import TYPED, Table, classify, dump, matches
from .ids import Names, counted_ids, counted_lists
from .merge3 import followed


@dataclass(frozen=True)
class Place:
    """A field of a file that takes part in a clash: ``field`` as in a mark
    (``"label"``), what a person calls it, and the value it holds."""
    relpath: str
    field: str
    label: str
    value: Any


@dataclass(frozen=True)
class Rule:
    """``clashes(docs)`` gets ``{relpath: document}`` of every file that matches
    ``files`` (sorted by path) and gives the groups of places that clash. It gets
    documents as found, so it must cope with any content."""
    name: str
    files: str
    clashes: Callable[[Mapping[str, dict]], Iterable[Iterable[Place]]]


def check(tree: Mapping[str, bytes], rules: Iterable[Rule],
          table: "Table | None" = None) -> dict:
    """``{relpath: new bytes}`` of the files whose entries change; {} when every rule
    holds and no file has an old entry."""
    docs = {p: doc for p in sorted(tree) if (doc := text.read(tree[p])[0]) is not None
            and classify(p, table).name == TYPED}
    due: dict[str, list] = {p: [] for p in docs}
    for rule in rules:
        for group in rule.clashes({p: d for p, d in docs.items() if matches(rule.files, p)}):
            group = list(group)
            for place in group:
                due[place.relpath].append({
                    "field": place.field, "label": place.label, "rule": rule.name,
                    "in_force": place.value,
                    "files": sorted({p.relpath for p in group} - {place.relpath})})
    out = {}
    for p, doc in docs.items():
        others = [e for e in conflicts.entries(doc) if not conflicts.is_rule(e)]
        new = others + sorted(due[p], key=text.strict)
        if text.same(new, conflicts.entries(doc)):
            continue
        doc = {k: v for k, v in doc.items() if k != conflicts.KEY}
        out[p] = dump(classify(p, table), {**doc, conflicts.KEY: new} if new else doc,
                      crlf=text.crlf(tree[p]))
    return out


def follow_ids(files: Mapping[str, bytes], renamed: Mapping[str, Names],
               table: "Table | None" = None) -> dict:
    """``{relpath: new bytes}`` of the files that name an item which has a new id.

    ``files`` is one of the three versions (the base, ours or theirs), with **all** its
    layouts, and ``renamed`` what ``FileMerge.renamed`` says about that version, per
    layout. An id that another layout has as well is left alone: the app takes it for
    whichever layout is open, so nothing says which of the two is meant."""
    ids: dict = {}                      # {space: {id: what it is called from now on}}
    docs = {}
    for p in sorted(files) if any(any(names.values()) for names in renamed.values()) else ():
        kind = classify(p, table)
        schema, doc = kind.schema, text.read(files[p])[0] if kind.name == TYPED else None
        if schema is None or doc is None:
            continue
        for space, i in counted_ids(schema, doc):
            new = renamed.get(p, {}).get(space, {}).get(i, i)
            ids.setdefault(space, {}).setdefault(i, set()).add(new)
        if not counted_lists(schema):
            docs[p] = kind, schema, doc
    names = {space: {i: min(new) for i, new in said.items() if len(new) == 1 and i not in new}
             for space, said in ids.items()}
    return {p: dump(kind, new, crlf=text.crlf(files[p]))
            for p, (kind, schema, doc) in docs.items()
            if not text.same(new := followed(schema, doc, names), doc)}
