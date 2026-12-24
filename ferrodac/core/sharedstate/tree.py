"""Rules that span several files of one merged tree.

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
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import conflicts, text
from .files import TYPED, Table, classify, dump, matches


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
