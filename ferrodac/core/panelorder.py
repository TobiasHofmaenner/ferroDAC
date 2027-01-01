"""The order of the channels inside a panel: bars, 7-seg readouts, chart curves and
their legend (DESIGN §8.5.2, §8.5.9; PR 15, Q-A8).

A Bars panel draws its bars, a 7-seg display stacks its readouts and a chart adds
its curves and legend lines in the order their channels were routed to it. Up to
1.4.2 that order was not saved: a layout keeps its routes as ``{source: [sinks]}``,
and an import replays them source by source, so a panel came back in the order its
channels first appeared anywhere in the layout.

Since 1.4.3 a layout file carries the order as a top-level key beside ``layout``::

    "panel_order": {"bars-11": ["ui/slider-13", "ui/slider-12"], ...}

Outside ``layout``, so no content comparison on any version sees it
(``canonical_layout``, ``reopen_choice``, the record's keep rules): it is written with
every content write and compared by nothing. A 1.4.2 bench drops it at its next
write; a 1.4.3 bench that knew the order then puts it back with its own next
content write. An entry only ever holds an order somebody made: one read from a
file, one this bench remembered for that panel, or one made by routing channels
on this bench. A panel whose order this bench never knew (it came up in the
import's routing order) gets no entry, so the next content write does not spread
an accident as if it were somebody's choice.

Qt-free; the dashboard keeps the order of each panel (``ui/workspace.py``) and the
app writes it (``ui/app.py``).
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

#: the top-level key of a layout file (and of working.json) that holds the orders
KEY = "panel_order"
#: the panel kinds whose channels have an order a user sees
ORDERED_KINDS = frozenset({"chart", "bars", "numeric"})
#: an entry with more keys than this is not read (a hand edit, a foreign tool)
MAX_KEYS = 4096
#: a source key longer than this is not read
MAX_KEY_LEN = 512


def entry(value: Any) -> "list[str] | None":
    """The order an entry of ``panel_order`` gives: its source keys in order, each
    once; None when it is not a list of non-empty strings (a later version's form,
    a hand edit): such an entry is kept as it is and never applied."""
    if not isinstance(value, list) or len(value) > MAX_KEYS:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for k in value:
        if not isinstance(k, str) or not k or len(k) > MAX_KEY_LEN:
            return None
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def entries_of(data: Any) -> dict:
    """The ``panel_order`` object of a layout or session file (``{}`` when it has
    none, or one that is not an object). Values are as found."""
    raw = data.get(KEY) if isinstance(data, dict) else None
    return dict(raw) if isinstance(raw, dict) else {}


def fit(order: Iterable[str], routed: Iterable[str]) -> list[str]:
    """``order`` fitted to the channels routed into a panel now: the routed ones it
    names, in its order, then the routed ones it does not name, in ``routed``'s
    order (they were routed since)."""
    routed = list(routed)
    have = set(routed)
    out = [k for k in dict.fromkeys(order) if k in have]
    named = set(out)
    return out + [k for k in dict.fromkeys(routed) if k not in named]


def insert_at(present: list, key: str, order: list) -> int:
    """Where a channel ``key`` that is just being shown goes among the channels a
    panel shows already (``present``, in display order), so they follow ``order``:
    before the first shown channel that ``order`` puts after it; at the end when
    ``order`` does not name it (a channel routed since: routing order)."""
    rank = {k: i for i, k in enumerate(order)}
    mine = rank.get(key)
    if mine is None:
        return len(present)
    for i, k in enumerate(present):
        r = rank.get(k)
        if r is not None and r > mine:
            return i
    return len(present)


def arranged(present: Iterable[str], order: list) -> list:
    """``present`` (a panel's channels in display order) in ``order``: the channels it
    names in its order, then the others as they were."""
    present = list(present)
    have = set(present)
    named = [k for k in dict.fromkeys(order) if k in have]
    rest = [k for k in present if k not in set(named)]
    return named + rest


def kinds_of_layout(layout: Any) -> dict:
    """{panel id: kind} of a layout dict (entries of the wrong type left out)."""
    panels = layout.get("panels") if isinstance(layout, dict) else None
    return {p["id"]: str(p.get("kind") or "") for p in
            (panels if isinstance(panels, list) else ())
            if isinstance(p, dict) and isinstance(p.get("id"), str)}


def memory_of(data: Any) -> dict:
    """``{panel id: (kind, order)}`` of a session file (this bench's working.json):
    each readable ``panel_order`` entry with its panel's kind in that session's
    layout (an entry whose panel the session does not hold is left out)."""
    kinds = kinds_of_layout(data.get("layout") if isinstance(data, dict) else None)
    out = {}
    for pid, raw in entries_of(data).items():
        keys = entry(raw)
        if keys is not None and pid in kinds:
            out[pid] = (kinds[pid], keys)
    return out


def merged(data: Any, layout: Any, entries: dict, owned: Iterable[str]) -> "dict | None":
    """The ``panel_order`` a write of ``layout`` puts in the file ``data``: this
    bench's ``entries``, plus every entry of the file whose order this bench does not
    decide (``owned``: the panels it has an order for, or whose entry it kept as
    found). So a write never drops an order a colleague put in the file since this
    bench opened the layout, nor a key it cannot place (a later version's, a hand
    edit): only the entry of a panel the file's layout held and ``layout`` no longer
    does goes, with the panel.

    None (the file's key is left as it is) when the file has a ``panel_order`` that
    is not an object: a later version's form, which this build neither reads nor
    writes its own entries over (DESIGN §8.5.9, point 6)."""
    if isinstance(data, dict) and KEY in data and not isinstance(data[KEY], dict):
        return None
    pids = set(kinds_of_layout(layout))
    filed = kinds_of_layout(data.get("layout") if isinstance(data, dict) else None)
    gone = set(filed) - pids
    owned = set(owned)
    out = {pid: copy.deepcopy(v) for pid, v in entries_of(data).items()
           if pid not in owned and pid not in gone}
    out.update(copy.deepcopy(entries))
    return {pid: out[pid] for pid in sorted(out)}


def changed_elsewhere(data: Any, entries: dict, seen: dict) -> set:
    """The panels whose entry in the file ``data`` somebody else has changed, and this bench
    has not: its own (``entries``) is as it was when it last read or wrote the file (``seen``,
    in the form of ``memory_of``). A write leaves those to the file."""
    filed = entries_of(data)
    return {pid for pid, (_kind, keys) in seen.items()
            if pid in filed and filed[pid] != keys and entries.get(pid) == keys}


def put(out: dict, order: "dict | None") -> dict:
    """``out`` (a layout file being written) with ``order`` as its ``panel_order``
    (an empty one: the key is left out; None: the key stays as ``out`` has it),
    placed before ``arrangement``, which stays the file's last key (a Share and a
    content edit fall in separate git hunks)."""
    if order:
        out[KEY] = order
    elif order is not None:
        out.pop(KEY, None)
    if "arrangement" in out:
        out["arrangement"] = out.pop("arrangement")
    return out
