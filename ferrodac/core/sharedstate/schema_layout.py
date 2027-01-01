"""``layouts/<name>.json``: the dashboard of a layout, as 1.4.0 to 1.4.6 write it.

The writers are ``ui/workspace.py`` (``export_layout``: panels, readers, processors,
routes), ``core/arrangement.py`` and ``core/panelorder.py`` (what stands beside them).
What each release drops, fills in and rewrites by itself was measured with the released
versions (DESIGN §8.6). Two things decide most of what is below:

* 1.4.0 to 1.4.2 build the whole file from their screen, some when a layout is only
  opened. What they do not know is then missing, and nobody deleted it: ``since``.
* 1.4.3 and later touch a shared file only for an edit. But that edit takes along what
  the app filled in since: ``default``, the order of the panels, a control's position.

A key the panels of a kind get in a later version belongs in ``PANELS`` below, with
``since``. (Older versions drop a new key of a panel's entry, and keep one in ``state``.)
"""

from __future__ import annotations

import base64
import binascii
import re
import struct
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from .files import TYPED, Kind
from .ids import Counted, Names, ref
from .text import loose, strict
from .types import (
    MISSING,
    REST,
    ByKind,
    Keyed,
    Map,
    Node,
    Record,
    Set,
    Silent,
    Value,
    essence,
    highest,
    newer_wins,
    not_empty,
)

# --- the ids in a layout, and where they stand -----------------------------------------
# A source key says in its first word what it comes from: ui/slider-5, cv/det1,
# cur/cur1, gas/gas1/H2, model/gas1; and <the instrument's uuid>/ch1 of an instrument.

_INSTRUMENT = re.compile(r"[0-9a-fA-F-]{32,36}")
_ORIGINS = {"ui": "panel", "cv": "reader"}


def _made_by(source: str) -> "tuple[str, str] | None":
    """The ``(space, id)`` of the item of this layout a source comes from, None for a
    channel of an instrument. Whatever is neither a control nor a camera reading is of a
    processor: a plugin's have words of their own."""
    word, slash, rest = source.partition("/")
    if not slash or _INSTRUMENT.fullmatch(word):
        return None
    return _ORIGINS.get(word, "processor"), rest.partition("/")[0]


def source(text: str, names: Names) -> str:
    """``follow`` for a source key. Other files name sources, too."""
    made = _made_by(text)
    new = names.get(made[0], {}).get(made[1]) if made else None
    if made is None or new is None:
        return text
    word, _, rest = text.partition("/")
    return f"{word}/{new}{rest[len(made[1]):]}"


_PANEL = ref("panel")
_PROCESSOR_INPUT = ref("processor", "procin/{}")


def _dock_names(text: str, names: Names) -> str:
    """``follow`` for a window state of Qt: in it each dock is called ``panel::<id>``,
    as a length and UTF-16. Only 1.4.0 to 1.4.2 read it where there is an arrangement."""
    if not names.get("panel"):
        return text
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return text
    was = raw
    for old, new in names["panel"].items():
        a, b = (f"panel::{i}".encode("utf-16-be", "surrogatepass") for i in (old, new))
        raw = raw.replace(struct.pack(">I", len(a)) + a, struct.pack(">I", len(b)) + b)
    return text if raw == was else base64.b64encode(raw).decode("ascii")


#: a sink with room for one source: the app keeps the last of two and says nothing
_ONE_SOURCE = re.compile(r"(gauge|waterfall|specwf|composition|image)-.*|procin/.*|.*#.*",
                         re.DOTALL)


def _takes_one(sink: str) -> bool:
    return _ONE_SOURCE.fullmatch(sink) is not None


# --- what is connected to an item ------------------------------------------------------

def _list(doc: Any, key: str) -> Iterator[dict]:
    """The items of ``layout/<key>`` that are objects with an id."""
    layout = doc.get("layout") if isinstance(doc, dict) else None
    items = layout.get(key) if isinstance(layout, dict) else None
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            yield item


def _routes(doc: Any) -> Iterator[tuple[str, str]]:
    layout = doc.get("layout") if isinstance(doc, dict) else None
    routes = layout.get("routes") if isinstance(layout, dict) else None
    for source, sinks in routes.items() if isinstance(routes, dict) else ():
        for sink in sinks if isinstance(sinks, list) else ():
            if isinstance(sink, str):
                yield source, sink


def _panel_links(doc: Any) -> dict:
    """What is routed into a panel or, for a control, what it drives; the panels in a
    group box; the document a panel shows, and the settings of the gas analysis behind a
    composition: whoever changed one of these was working with that panel, so a deletion
    must not take it away unasked."""
    out: dict[str, set] = {}

    def add(panel: Any, what: str) -> None:
        if isinstance(panel, str):
            out.setdefault(panel, set()).add(what)
    analyses: dict[str, list] = {}
    for p in _list(doc, "processors"):
        if p.get("kind") == "gas" and loose(p.get("state")) != loose(_NEW_GAS_ANALYSIS):
            analyses.setdefault(loose(p.get("input")), []).append(loose(p.get("state")))
    for source, sink in _routes(doc):
        add(sink, source)
        made = _made_by(source)
        if made and made[0] == "panel":
            add(made[1], f"> {sink}")
        if sink.startswith("composition-"):
            for settings in analyses.get(loose(source), ()):
                add(sink, f"analysed with {settings}")
    for p in _list(doc, "panels"):
        add(p.get("group"), f"holds {p['id']}")
        state = p.get("state")
        if p.get("kind") == "doc" and isinstance(state, dict):
            add(p["id"], f"shows {loose(state.get('path'))}")
    return out


def _which_reader(r: dict) -> list:
    """A reading is told by the place it reads. On a camera view that is new itself
    (ids.py passes such an id with a NUL in it) that says too little: the two views may
    be two. Then it has to be the same reading in everything."""
    sink = r.get("sink")
    if not (isinstance(sink, str) and "\0" in sink):
        return [sink, r.get("roi")]
    said = essence(READER, {k: v for k, v in r.items() if k not in ("id", "sink")})
    return [sink, r.get("roi"), None if said is MISSING else said]


def _reader_links(doc: Any) -> dict:
    out = {r["id"]: {f"at {loose(r.get('roi'))}"} for r in _list(doc, "detectors")}
    for source, sink in _routes(doc):
        made = _made_by(source)
        if made and made[0] == "reader":
            out.setdefault(made[1], set()).add(f"> {sink}")
    return out


def _processor_links(doc: Any) -> dict:
    out: dict[str, set] = {}
    for source, sink in _routes(doc):
        if sink.startswith("procin/"):
            out.setdefault(sink.removeprefix("procin/"), set()).add(source)
        made = _made_by(source)
        if made and made[0] == "processor":
            out.setdefault(made[1], set()).add(f"> {sink}")
    return out


def _state_of(item: dict, key: str) -> Any:
    state = item.get("state")
    return state.get(key) if isinstance(state, dict) else None


def _which_processor(p: dict) -> list:
    """What makes two processors with one id the same one. Not that they are fed by the
    same spectrum or shown in the same chart: every trend cursor of a bench is. Two are
    the same if they look at the same mass. A spectrum has one gas analysis, which the
    app itself makes on every bench. A plugin's are the same only when they are equal."""
    kind = p.get("kind")
    what = _state_of(p, "mz") if kind == "cursor" else None if kind == "gas" else p.get("state")
    return [kind, p.get("input"), what]


# --- words for a person ----------------------------------------------------------------

#: the names of the panel kinds in the app's menus (ui/panels.py WIDGET_TYPES)
WORDS = {
    "chart": "Chart", "numeric": "7-seg display", "spectrum": "Spectrum",
    "waterfall": "Waterfall", "specwf": "Spectrum + waterfall", "bars": "Bars",
    "gauge": "Gauge", "composition": "Gas composition", "image": "Camera view",
    "slider": "Slider", "button": "Button", "toggle": "Toggle", "doc": "Document",
    "imagetile": "Photo tile", "group": "Group box"}


def _word(kind: Any, words: dict, other: str) -> str:
    return words.get(kind, other) if isinstance(kind, str) else other


def _called(word: str, *names: Any) -> str:
    return f'{word} "{next((n for n in names if isinstance(n, str) and n), "?")}"'


def panel_name(panel: dict) -> str:
    return _called(_word(panel.get("kind"), WORDS, "Panel"), panel.get("title"), panel.get("id"))


def _reader_name(reader: dict) -> str:
    return _called("Text detection", reader.get("name"), reader.get("id"))


def _processor_name(p: dict) -> str:
    if p.get("kind") == "gas":
        return _called("Gas analysis", p.get("id"))
    return _called(_word(p.get("kind"), {"cursor": "Trend cursor"}, "Processor"),
                   _state_of(p, "name"), p.get("id"))


def _sink_name(sink: str, docs: tuple) -> str:
    """What a route goes into, for the question which channel it shows."""
    def find(key: str, item_id: str) -> "dict | None":
        return next((i for doc in docs for i in _list(doc, key) if i["id"] == item_id), None)
    if sink.startswith("procin/"):
        p = find("processors", sink.removeprefix("procin/"))
        return f"{_processor_name(p) if p else _called('Processor', sink[7:])} > input"
    if "#" in sink:
        uuid, _, output = sink.partition("#")
        device = next((d.get("friendly") for doc in docs for d in _devices(doc)
                       if d.get("uuid") == uuid), None)
        of = f" of {device}" if isinstance(device, str) and device else ""
        return f"{_called('Output', output)}{of} > controlled by"
    p = find("panels", sink)
    return f"{panel_name(p) if p else _called('Panel', sink)} > channel"


def _devices(doc: Any) -> list:
    found = doc.get("devices") if isinstance(doc, dict) else None
    return [d for d in found if isinstance(d, dict)] if isinstance(found, list) else []


# --- panels ----------------------------------------------------------------------------

_BY_HAND = "where a control stands: the last one to move it is right"
_WINDOW = "the size and the docks of the window of the bench that wrote the file"

#: at a panel or as the project's default. 1.4.4 and older write it without the theme
EXPORT = Record({
    "width": Value(), "height": Value(), "dpi": Value(),
    "theme": Value("theme", since="1.4.5", default="light"),
    REST: Value(),
}, together={"size": ("width", "height", "dpi")}, optional=True, label="plot export settings")


def _state(together: "dict | None" = None, **fields: Node) -> Record:
    """The settings of a panel of a known kind: the app always writes all of them. The
    keys of a later version stand in front."""
    return Record({REST: Value(), **fields}, together=together or {})


def _panel(state: Node) -> Record:
    return Record({
        "id": Value(),
        "kind": Value(),
        "title": Value("title"),
        "group": Value("group box", optional=True, follow=(_PANEL,)),
        "state": state,
        "export_spec": EXPORT,
        REST: Value(),
    })


def _same_output(was: dict, now: dict) -> Any:
    """Where a slider stands under another range: at the output it had, as far as the range
    goes. As ``SliderPanel`` does it when a person sets the range there (ui/panels.py)."""
    def scale(state: dict) -> "tuple[float, float, float]":
        lo, hi, step = (float(state.get(k, d)) for k, d in (("min", 0), ("max", 1), ("step", .001)))
        return lo, hi, step or .001
    try:
        (lo, _, step), (new_lo, new_hi, new_step) = scale(was), scale(now)
        share = (lo + was["pos"] * step - new_lo) / (new_hi - new_lo or 1)
        return round(min(1.0, max(0.0, share)) * max(1, round(abs(new_hi - new_lo) / abs(new_step))))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return was.get("pos", 0)


_ROWS = Value("resolution (rows)", default=400)
_HOLD = Value("fill gaps", default=True)
#: kinds without settings, and those of plugins: 1.4.x writes back what it does not know
_WHOLE_STATE = _panel(Value("settings", optional=True))

PANELS = Keyed("id", ByKind("kind", {
    "chart": _panel(_state(
        ylabel=Value("Y-axis label", default=""),
        show_sigma=Value(default=False),
        sigma_k=Value(default=1.0),
        # missing is "automatic", and nobody can go back to that: never a clear
        logy=Value("logarithmic Y"),
        together={"uncertainty band": ("show_sigma", "sigma_k")})),
    "spectrum": _panel(_state(logy=Value("logarithmic Y", default=True))),
    "waterfall": _panel(_state(rows=_ROWS, hold=_HOLD)),
    "specwf": _panel(_state(logy=Value("logarithmic Y", default=True), rows=_ROWS, hold=_HOLD)),
    "gauge": _panel(_state(
        min=Value(default=0.0),
        max=Value(default=100.0),
        step=Value(default=0.0),
        decimals=Value(default=1),
        zones=Value("zones", default=""),
        marker=Value("limit marker", default=None),
        together={"range": ("min", "max"), "scale": ("step", "decimals")})),
    "composition": _panel(Silent(newer_wins, optional=True, why=(
        "a copy of the settings of its gas analysis (in processors): the app takes those "
        "when it opens the layout, so they are merged, and asked about, there. Only a "
        "panel that never had a spectrum has its settings here alone"),
        order=("mc", "sparsity", "gases", "peak_fwhm"))),
    "slider": _panel(_state(
        # pos counts steps from min: under another range it is another output value
        pos=Silent(newer_wins, why=_BY_HAND, goes_with=("min", "max", "step", "unit"),
                   moved=_same_output),
        min=Value(default=0.0),
        max=Value(default=1.0),
        step=Value(default=0.001),
        unit=Value(default=""),
        together={"range, step and unit": ("min", "max", "step", "unit")})),
    "button": _panel(_state(label=Value("button label", default="Trigger"))),
    "toggle": _panel(_state(on=Silent(newer_wins, why=_BY_HAND),
                            label=Value("toggle label", default="On"))),
    "doc": _panel(Record({REST: Value(), "path": Value("file", optional=True)}, optional=True)),
    # Of the window's state only this part stands inside the content. Each group's is for
    # itself, so it does not matter that two of them can come from two sides.
    "group": _panel(Record({REST: Value(), "dock": Silent(
        newer_wins, optional=True, why=_WINDOW, follow=(_dock_names,))}, optional=True)),
}, other=_WHOLE_STATE), label="Panel", name=panel_name, ids=Counted("panel", _panel_links))


# --- readings from a camera view, and processors ----------------------------------------

READER = Record({
    "id": Value(),
    "name": Value("name"),
    "sink": Value("camera view", follow=(_PANEL,)),
    "roi": Value("region"),
    "engine": Value(default="general"),
    "parse_as": Value(default="float"),
    "on_fail": Value("when it cannot read", default="nan"),
    "whitelist": Value(default="0123456789.,+-eE"),
    "decimal": Value(default="auto"),
    "min_conf": Value(default=0.7),
    "unit": Value(default=""),
    "scale": Value("scale", default=3),
    "invert": Value("invert", default=False),
    "threshold": Value(default=False),
    "adaptive": Value(default=False),
    "thresh_value": Value(default=0),
    "denoise": Value("denoise", default=False),
    "rotate": Value("rotate", default=0.0),
    "gain": Value(default=1.0),
    "offset": Value(default=0.0),
    "vmin": Value(default=None),
    "vmax": Value(default=None),
    "smooth": Value("smoothing", default=1),
    "rate_hz": Value("readings per second", default=5.0),
    REST: Value(),
}, together={
    "engine and confidence": ("engine", "min_conf"),
    "type of value": ("parse_as", "whitelist", "decimal"),
    "threshold": ("threshold", "adaptive", "thresh_value"),
    "gain, offset and unit": ("gain", "offset", "unit"),
    "limits": ("vmin", "vmax")})

READERS = Keyed("id", READER, label="Text detection", name=_reader_name, ids=Counted(
    "reader", _reader_links, kind=_which_reader, title=lambda r: r.get("name"), tells=True,
    # Kept without it, a reading would never read again. And the versions up to 1.4.6
    # leave one without a panel on the screen, and write it into the next layout.
    on=("panel", "sink")))


def _processor(state: Node) -> Record:
    return Record({
        "kind": Value(),
        "id": Value(),
        # null when nothing is connected
        "input": Silent(newer_wins, follow=(source,), why=(
            "the route into procin/<id> says the same, and the app takes that one; so the "
            "question which channel it is, is asked there")),
        "state": state,
        REST: Value(),
    })


_GAS = ("gases", "sparsity", "mc", "peak_fwhm")
#: what a composition panel creates by itself when it first sees a spectrum
_NEW_GAS_ANALYSIS = {
    "gases": ["H2", "H2O", "N2", "O2", "Ar", "CO", "CO2", "CH4", "He", "Ne"],
    "sparsity": 0.0, "mc": 64, "peak_fwhm": 0.7}

PROCESSORS = Keyed("id", ByKind("kind", {
    "cursor": _processor(Record({
        "mz": Value(), "name": Value("name"), "mode": Value(default="peak"),
        "width": Value(default=1.0), REST: Value(),
    }, together={"mass, width and mode": ("mz", "mode", "width")})),
    # one model: half of one person's settings with half of another's fits nothing
    "gas": _processor(Value("settings", order=_GAS, default=_NEW_GAS_ANALYSIS)),
}, other=_processor(Value("settings"))), label="Processor", name=_processor_name, ids=Counted(
    "processor", _processor_links, kind=_which_processor, title=lambda p: None, tells=True))


# --- the file --------------------------------------------------------------------------

def _shared(tree: Any) -> tuple:
    """The order of two shared arrangements, as ``core/arrangement.py`` ``order``: the
    later stamp, then who, and then the content, so that it is always decided. One
    without a readable stamp is older than any."""
    at, by = (tree.get(k) for k in ("shared_at", "shared_by")) if isinstance(tree, dict) \
        else (None, None)
    try:
        when = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").isoformat() \
            if isinstance(at, str) else ""
    except ValueError:
        when = ""
    return when, by if isinstance(by, str) else "", strict(tree)


def _later_share(base: Any, older: Any, newer: Any) -> Any:
    there = [v for v in (older, newer) if v is not MISSING]
    return max(there, key=_shared, default=base)


LAYOUT = Record({
    "version": Silent(highest, why="the format number: a newer writer raises it"),
    "devices": Silent(not_empty, order=(
        "uuid", "driver", "hardware_id", "friendly", "friendly_user", "options", "rate_hz",
        "sink_values"), why=(
        "what was connected to the bench that wrote the file: since 1.4.3 opening a shared "
        "layout starts none of them. 1.4.2 and older do start them, and empty the list "
        "when they only open the layout without the instruments")),
    "layout": Record({
        "panels": PANELS,
        "detectors": READERS,
        "processors": PROCESSORS,
        "routes": Map(Set(follow=(_PANEL, _PROCESSOR_INPUT)), ordered=True,
                      single=_takes_one, name=_sink_name, follow=(source,)),
        "default_sink": Silent(newer_wins, follow=(_PANEL,), why=(
            "the app picks it itself, the first chart there is, and does nothing with it")),
        "export_default": EXPORT,
        REST: Value(),
    }),
    # only for 1.4.0 to 1.4.2: a copy of the arrangement it was written with
    "dock": Silent(newer_wins, why=_WINDOW, goes_with=("arrangement",),
                   follow=(_dock_names,), order=("geometry", "window", "workspace")),
    REST: Value(),                      # (and _conflicts)
    # The order of the channels in a panel. A bench leaves an entry out when it does not
    # know the order, or when fewer than two channels are left: nobody deletes one.
    "panel_order": Map(Silent(newer_wins, follow=(source,), why=(
        "the order of the curves: at worst they are drawn in the other bench's")),
        since="1.4.3", sticky=True, follow=(_PANEL,)),
    # DESIGN §8.5: one value, whoever shared last. Nobody clears it, but every bench up
    # to 1.4.2 drops it; so one that is there always counts more than none.
    "arrangement": Silent(_later_share, since="1.4.3", follow=(_PANEL,), why=(
        "a Share is meant to replace the arrangement of everybody (DESIGN 8.5)"), order=(
        "format", "areas", "top", "bottom", "left", "right", "size", "node", "panel", "tabs",
        "current", "split", "sizes", "items", "groups", "legends", "shared_by", "shared_at")),
})

KIND = Kind(TYPED, LAYOUT, 'Layout "{}"')
