"""What the file of the open layout holds and the screen does not show: the sign "Changed since
you opened it" in the status bar (DESIGN 8.5.4). No Qt.

The screen does not follow the file while somebody works on it. So it can be weeks older than
what the others see, and nobody would know. It is compared with what it held when it last met
the file (``layoutsave.Seen``): what was typed here and is not saved yet is no news.

Not every difference is one. A sign that somebody can do nothing about, or that he lit himself,
is soon not looked at any more. So these are left out:
  * what nobody is asked about either (``Silent``): a dock, a slider, the order of the curves
  * what was different already when the layout was opened: the app does not show all that can
    stand in a file, and opening it again would change nothing
  * a value that somebody at this PC is asked about: the chip "to decide" stands beside the
    sign, and both would speak of the same title. A question between others has no chip here,
    so that the screen shows another value than everybody else's is news
  * what was decided on this PC and comes onto the screen by itself (``ui/deciding.py``)
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from . import recordmerge as R
from .decisions import _asked_above, _placed
from .decisionwords import Words
from .layoutsave import SCHEMA, Seen
from .sharedstate import answer, conflicts
from .sharedstate.types import MISSING, Keyed, equal

REL = "layouts/open.json"                   # (any name: only its kind counts)
#: what an item is called when it is counted, by its kind; the other panels are "panel"
_NOUNS = {"chart": "chart", "gauge": "gauge", "waterfall": "waterfall", "slider": "slider",
          "button": "button", "toggle": "toggle", "cursor": "trend cursor"}
_OTHERS = {"panels": "panel", "detectors": "text detection", "processors": "processor"}


def differences(screen: "str | None", filed: "str | None") -> dict:
    """{path: (on the screen, in the file)} of two canonical layouts (``canonical_layout``), as
    ``recordmerge.changes`` has it."""
    if screen is None or filed is None or screen == filed:
        return {}
    return {path: pair for (_rel, path), pair in R.changes(*(
        {REL: b'{"version":1,"layout":' + text.encode() + b"}"}
        for text in (screen, filed))).items()}


def news(seen: Seen, filed: "str | None", opened: "tuple | None" = None,
         apart: Iterable[str] = ()) -> str:
    """"2 values and 1 new chart by colleagues"; "" when the screen shows all there is.
    ``filed``: the layout in the file, canonical. ``opened``: the same and the ``Seen`` of the
    moment when the layout was opened. ``apart``: the places of questions that the other chip
    counts, or that were just decided here."""
    found = differences(seen.key, filed)
    if found and opened is not None:
        as_ever = differences(opened[1].key, opened[0])
        found = {path: pair for path, pair in found.items() if as_ever.get(path) != pair}
    return _counted(found, seen.layout, json.loads(filed or "{}"),
                    {("", a) for a in apart if a})


def _counted(found: dict, screen: dict, filed: dict, apart: set) -> str:
    came, went = _items(found, filed, 0), _items(found, screen, 1)
    moved = {path[-1].partition(" ")[2] for path in (*came, *went)}
    words = [Words(REL, {"layout": layout}) for layout in (filed, screen)]
    values = set()
    for path, pair in found.items():
        if R.is_item(path) or path[:2] == ("layout", "routes") and _same_without(pair, moved):
            continue                            # (the connections of a new chart are part of it)
        placed = _placed(words[0], path) or _placed(words[1], path)
        where = placed[0] if placed else str(path)
        if not _asked_above("", where, apart):
            values.add(where)
    counted = [(len(values), "{} value{}")] if values else []
    for items, word in ((came, "new"), (went, "deleted")):
        names = Counter(noun for path, noun in items.items()
                        if not _asked_above("", _place_of(path), apart))
        counted += [(n, f"{{}} {word} {noun}{{}}") for noun, n in sorted(names.items())]
    said = [text.format(n, "" if n == 1 else "s") for n, text in counted]
    return (", ".join(said[:-1]) + " and " + said[-1] if said[1:] else said[0]) \
        + " by colleagues" if said else ""


def _items(found: Mapping, layout: dict, missing: int) -> dict:
    """{path: what it is called} of the items that one side does not have: 0 the screen,
    1 the file. ``layout``: the other's."""
    out = {}
    for path, pair in found.items():
        if R.is_item(path) and pair[missing] is None:
            part, key = path[-2], path[-1].partition(" ")[2]
            item = next((i for i in layout.get(part) or ()
                         if isinstance(i, dict) and i.get("id") == key), {})
            out[path] = _NOUNS.get(str(item.get("kind")), _OTHERS.get(part, "entry"))
    return out


def _place_of(path: tuple) -> str:
    """An item's path as that of a question."""
    nth, _, key = path[-1].partition(" ")
    return "".join(conflicts.field_step(p) for p in path[:-1])[1:] \
        + conflicts.entry_step(key, int(nth))


def _same_without(pair: tuple, items: set) -> bool:
    """Whether a channel goes into the same things as before, apart from these items."""
    try:                                        # (each entry of the list is a JSON text)
        a, b = ({s for s in map(str, map(json.loads, json.loads(text or "[]")))
                 if not items & {s, s.removeprefix("procin/"), s.partition("/")[0]}}
                for text in pair)
    except (ValueError, TypeError):             # no list of names: then it is a value
        return False
    return a == b


def shows(seen: Seen, doc: dict, places: Iterable[str]) -> bool:
    """Whether the screen holds what the file ``doc`` has in these places of questions: then
    nothing has to be built anew for a choice."""
    screen = {k: v for k, v in doc.items() if k != "layout"}
    screen["layout"] = seen.layout
    return all(_same_at(path, screen, doc) for path in places if path)


def _same_at(path: str, screen: dict, doc: dict) -> bool:
    try:
        at = [answer.place(SCHEMA, d, path) for d in (screen, doc)]
    except answer.NotHere:
        return False
    a, b = (p.values[0] for p in at)
    if a is MISSING or b is MISSING or not isinstance(at[1].node, Keyed):
        return equal(a, b)
    return True                                 # (an item: whether it is there was the question)
