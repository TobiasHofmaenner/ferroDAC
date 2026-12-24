"""``procedures/instances.json``: the procedures a project has, as 1.2.0 and later write
it (``ui/procedures_host.py``).

A procedure is a script. An entry says which one, with which numbers, and which channels
it gets. A bench where the entry is switched on arms it as soon as the file changes, and
nobody is asked. Whether a script may run at all is decided elsewhere, per bench and by
its content (``procedures/contract.py``), and a merge cannot change that. But it could
start one that is trusted, in a way nobody asked for. So here, against what holds for
other files:

* the merge takes a script and its settings from one side: which file it is, and the
  numbers it gets, are never put together from two;
* an entry somebody deleted is not in the list while it is asked about. It may be
  switched on still, on every bench where it was;
* ``to_switch_off`` tells what an entry can do that it could not do before.
"""

from __future__ import annotations

import json
from typing import Any

from .files import TYPED, Kind
from .schema_layout import source
from .text import loose
from .types import REST, ByKind, Keyed, Map, Record, Silent, Value, highest, titled


def _input(name: str, docs: tuple) -> str:
    return f'channel for input "{name}"'


ENTRY = Record({
    "id": Value(),
    "name": Value("name"),
    "template": Value("procedure", default=""),
    "file": Value("procedure file", default=""),
    # A run takes them all at once, and a run may move an instrument: two settings that
    # were each changed for themselves can be wrong together.
    "params": Value("settings", default={}),
    "watch": Value("watch window", default="campaign", order=("t0", "t1")),
    "heading": Value("report heading", default=""),
    "doc": Value("report document", default=""),
    "bindings": Map(Value(follow=(source,)), name=_input),
    REST: Value(),
})

#: What makes two entries the same procedure. With another file, the settings and the
#: channels are those of another script: then the entry is one value.
_SCRIPT = ("file", "template")

PROCEDURES = Record({
    "version": Silent(highest, why="the format number: a newer writer raises it"),
    "instances": Keyed("id", ByKind(_SCRIPT, {}, other=ENTRY), label="Procedures",
                       name=titled("Procedure", "name"), deletion_stands=True),
    REST: Value(),
})

KIND = Kind(TYPED, PROCEDURES, "Procedures", indent=1, sort_keys=True, final_newline=True,
            empty={"version": 1, "instances": []})


def to_switch_off(before: "bytes | None", after: "bytes | None") -> list:
    """The ids of the entries that must not stay switched on, on a bench whose file
    changes from ``before`` to ``after`` in a sync: those that were not there, and those
    that name another script now. A switch is kept per id and per bench, also after an
    entry is deleted. So without this an entry that comes back runs again at once, and
    one whose file is changed to a script that is trusted for another purpose runs that
    one. (The versions up to 1.4.6 do both.) None: no file."""
    was, now = (_scripts(data) for data in (before, after))
    return sorted(i for i, scripts in now.items() if scripts != was.get(i))


def _scripts(data: "bytes | None") -> dict:
    """{id: which script}, as the app reads the file: it takes a bare list as well, an
    id may be a number, and of two entries with one id either may run."""
    try:
        doc: Any = json.loads((data or b"null").decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return {}                       # and the app then has no procedures
    items = doc.get("instances") if isinstance(doc, dict) else doc
    out: dict = {}
    for e in items if isinstance(items, list) else ():
        if isinstance(e, dict) and isinstance(e.get("id"), (str, int)) and e["id"]:
            out.setdefault(str(e["id"]), set()).add(loose([e.get(k) or "" for k in _SCRIPT]))
    return out
