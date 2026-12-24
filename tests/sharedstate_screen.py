"""A small made-up file type for the tests of ``core/sharedstate``: a screen with panels
and the channels routed into them. It uses every node type and every option once."""

from __future__ import annotations

import json

from ferrodac.core.sharedstate import Kind, Side, dump, merge3
from ferrodac.core.sharedstate.ids import Counted, ref
from ferrodac.core.sharedstate.types import (
    BOTH,
    MISSING,
    REST,
    ByKind,
    Keyed,
    Map,
    Record,
    Set,
    Silent,
    Value,
    highest,
    newer_wins,
    one_sided,
    titled,
)


def _links(doc):
    """{panel id: the channels routed into it, and the panels that are in it (a box)}"""
    out = {}
    routes, panels = doc.get("routes"), doc.get("panels")
    for source, sinks in routes.items() if isinstance(routes, dict) else ():
        for sink in sinks if isinstance(sinks, list) else ():
            if isinstance(sink, str):
                out.setdefault(sink, set()).add(source)
    for p in panels if isinstance(panels, list) else ():
        if isinstance(p, dict) and isinstance(p.get("group"), str):
            out.setdefault(p["group"], set()).add(f"holds {p.get('id')}")
    return out


def _shared_at(tree):
    at = tree.get("shared_at") if isinstance(tree, dict) else None
    return at if isinstance(at, str) else ""


def _later_share(base, older, newer):
    """A rule that looks into the value: of two changes, the one with the later stamp."""
    got = one_sided(base, older, newer)
    if got is not BOTH:
        return got
    if older is MISSING or newer is MISSING:
        return older if newer is MISSING else newer
    return older if _shared_at(older) > _shared_at(newer) else newer


_PANEL = ref("panel")
_SLIDER = ref("panel", "ui/{}")


def _panel(state):
    return Record({
        "id": Value(),
        "kind": Value(),
        "title": Value("title"),
        "group": Value("group", optional=True, follow=(_PANEL,)),
        "state": state,
    })


SCREEN = Record({
    "format": Silent(highest, why="the format number: a newer writer raises it"),
    "panels": Keyed("id", ByKind("kind", {
        "chart": _panel(Record({
            "log": Value("log axis", default=False),
            "band": Value(default=False),
            "band_width": Value(),
            "y_min": Value(optional=True),
            "y_max": Value(optional=True),
            "traces": Map(Value("name of trace"), optional=True),
        }, together={"y range": ("y_min", "y_max"), "error band": ("band", "band_width")},
            optional=True)),
        "gauge": _panel(Record({"zones": Value("zones")}, optional=True)),
        "box": _panel(Record({"dock": Silent(newer_wins, why="what the window looked like")},
                             optional=True)),
    }, other=_panel(Value("settings", optional=True))),
        name=titled("Panel", kind="kind"), ids=Counted("panel", _links)),
    "routes": Map(Set("Input of", follow=(_PANEL,)), ordered=True,
                  single=lambda sink: sink.startswith("gauge-"), follow=(_SLIDER,)),
    "names": Map(Value("Name of")),
    "notes": Value("notes", optional=True, in_record=False),
    "unit": Value("unit", since="1.5.1", optional=True),
    REST: Value(),
    "tree": Silent(_later_share, why="DESIGN 8.5: the later Share wins",
                   follow=(_PANEL,)),
    "modified": Silent(newer_wins, why="the time of the last save on that bench"),
})
KIND = Kind("typed", SCREEN, 'Screen "{}"')

ANNA = Side(1_765_792_323, "ab12", "Anna", "Durga", "1.5.0")
BOB = Side(1_765_792_480, "9f8e", "Bob", "Apparatnix", "1.5.0")
CAROL = Side(1_765_800_000, "c3c3", "Carol", "Lab", "1.5.0")


def screen(*panels, routes=None, **more):
    return {"format": 1, "panels": list(panels), "routes": routes or {}, "names": {}, **more}


def chart(n, title, **more):
    return {"id": f"chart-{n}", "kind": "chart", "title": title, **more}


def gauge(n, title, **more):
    return {"id": f"gauge-{n}", "kind": "gauge", "title": title, **more}


def merged(base, ours, theirs, sides=(ANNA, BOB)):
    """The merged document; every merge of the tests is done both ways round."""
    got = merge3(SCREEN, base, ours, theirs, sides, title='Screen "main"')
    swapped = merge3(SCREEN, base, theirs, ours, sides[::-1], title='Screen "main"')
    assert as_bytes(got.value) == as_bytes(swapped.value), "depends on which side is ours"
    assert (got.value or {}).get("_conflicts", []) == got.conflicts
    return got.value


def as_bytes(doc):
    return None if doc is None else dump(KIND, doc)


def panel(doc, panel_id):
    return next(p for p in doc["panels"] if p["id"] == panel_id)


def titles(doc):
    return [p["title"] for p in doc["panels"]]


def asked(doc):
    """The open conflicts, short: {label: the alternatives}."""
    return {c["label"]: [v["value"] if "value" in v else "deleted" if "deleted" in v
                         else "kept" for v in c["values"]]
            for c in (doc or {}).get("_conflicts", [])}


def copy_of(doc):
    return json.loads(json.dumps(doc))
