"""What a place in a typed file, and a value in it, is called in the window "Changes to
decide" (``decisions.py``): with the words of the app's own menus and dialogs.

A question names its place by a path (``layout/panels[gauge-8]/state/min+max``) and its values
as JSON. A person knows a gauge called “Load lock” with a range. ``Words`` of one file says it
that way for every kind of entry the schemas can produce, and says something for what it does
not know: a later version's fields, a plugin's settings, a file somebody has damaged.

Plain text, no Qt, no disk. What only the running app knows (what the channels of its
instruments are called, what a procedure calls its settings) comes in as a mapping.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from posixpath import basename, splitext
from typing import Any

from .projects import span_text, span_time
from .sharedstate import answer, classify
from .sharedstate.conflicts import KEPT, Mark
from .sharedstate.merge3 import _child, _is_single, _name, _parts, _Place, _with_defaults
from .sharedstate.schema_layout import WORDS, _made_by, _sink_name
from .sharedstate.types import MISSING, Keyed, Map, Record, Silent, equal, fits, pick
from .sourceid import compose_label

USE, KEEP, DELETE = "use", "keep", "delete"         # what choosing a value does
LONGEST = 2000              # characters of one value: a plugin may keep a picture in its settings
_ODD = (TypeError, ValueError, KeyError, IndexError, AttributeError, ArithmeticError, OSError)

#: a file's own name, where the schema's label is not what the window calls it
_FILES = {"procedures/instances.json": "Procedures of the project",
          "sources.json": "Channels of the project"}

#: fields without a label in the schema, when one of them is asked about as a whole
_PLAIN = {
    "state": "settings", "routes": "connections", "panel_order": "order of the channels",
    "panels": "panels", "detectors": "text detections", "processors": "cursors and analyses",
    "instances": "procedures", "bindings": "channels", "windows": "bookmarks",
    "favorites": "bookmarks and favourites", "names": "channel names", "layout": "panels and connections",
    "filters": "filters", "devices": "instruments", "default_sink": "first chart",
    "export_default": "plot export settings", "sources": "channels of the project"}

#: a thing in a list, when it has no name of its own
_THINGS = {"panels": "Panel", "detectors": "Text detection", "processors": "Processor",
           "windows": "Bookmark", "sources": "Channel", "instances": "Procedure"}

#: the keys of settings, as the dialogs call them (ui/panels.py, ui/docks.py, ui/procedures_dock.py)
_KEYS = {
    "ylabel": "Y-axis label", "logy": "Logarithmic Y", "rows": "Resolution (rows)",
    "show_sigma": "Uncertainty band", "sigma_k": "Uncertainty in σ",
    "hold": "Fill gaps", "min": "Minimum", "max": "Maximum", "step": "Step", "unit": "Unit",
    "pos": "Position", "on": "On", "vmin": "Lowest value", "vmax": "Highest value",
    "decimals": "Decimals", "zones": "Zones", "marker": "Limit marker",
    "width": "Width", "height": "Height", "dpi": "DPI", "theme": "Theme",
    "title": "Title", "name": "Name", "path": "File", "group": "Group box", "kind": "Kind",
    "engine": "Engine", "min_conf": "Min confidence", "parse_as": "Type",
    "whitelist": "Whitelist", "decimal": "Decimal", "on_fail": "When it cannot read",
    "invert": "Invert", "threshold": "Threshold", "adaptive": "Adaptive",
    "thresh_value": "Threshold value", "denoise": "Denoise", "scale": "Scale", "rotate": "Rotate",
    "gain": "Gain", "offset": "Offset", "smooth": "Stabilise", "rate_hz": "Rate",
    "mz": "Mass", "mode": "Extract", "input": "Trace", "roi": "Region", "sink": "Camera view",
    "gases": "Gases", "sparsity": "Sparsity", "mc": "Monte-Carlo", "peak_fwhm": "Peak width",
    "template": "Procedure", "file": "Procedure file", "params": "Settings",
    "watch": "Watch window", "heading": "Report heading", "doc": "Report doc",
    "bindings": "Channels", "export_spec": "Plot export settings", "t0": "Start", "t1": "End", "state": "Settings"}

#: what one of a few words stands for (vision/detector.py, ui/docks.py, ui/procedures_dock.py)
_CHOICES = {
    "parse_as": {"float": "Float", "int": "Integer", "bool": "Boolean", "text": "Text"},
    "on_fail": {"nan": "Not-a-number (gap)", "zero": "Zero / empty", "hold": "Hold last good"},
    "decimal": {"auto": "Auto", ".": "Point", ",": "Comma"},
    "mode": {"peak": "Peak", "value": "Value at", "area": "Area"},
    "theme": {"light": "Light", "dark": "Dark"},
    "watch": {"campaign": "Campaign span", "live": "Live (from switching it on)"}}

#: what it means that there is nothing, or nothing in it
_NOTHING = {
    "title": "no title", "panels/group": "no group box", "panels/state/ylabel": "no label",
    "panels/state/logy": "automatic", "panels/state/zones": "no zones", "description": "no description",
    "panels/state/marker": "no limit marker", "panels/state/path": "no file",
    "panels/export_spec": "the project's default", "export_default": "the app's default",
    "detectors/sink": "no camera view", "routes[~]": "no channel", "routes[]": "nothing",
    "names[]": "no name of its own", "instances/bindings[]": "no channel", "span": "no campaign",
    "instances/params": "the procedure's own", "instances/heading": "the procedure's own",
    "instances/doc": "the procedure's own", "instances/file": "no file"}


def quoted(text: str) -> str:
    """``Chart "Pressure"`` as the window writes it: Chart “Pressure”. (A name may have
    such marks in it.)"""
    return re.sub(r'"(.*)"', "“\\1”", text, count=1, flags=re.DOTALL)


def one_line(text: str, most: int = 90) -> str:
    text = ", ".join(s.strip() for s in text.splitlines() if s.strip())
    return text if len(text) <= most else f"{text[:most - 1].rstrip()}…"


def _first(text: str, how: Any) -> str:
    """Only the first letter; what follows may be a name."""
    return how(text[:1]) + text[1:]


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def day(t: datetime, now: "datetime | None" = None) -> str:
    """"30 Dec", with the year when it is not this one. (Not ``strftime``'s month: that is in
    the PC's language, the rest of the window is not.)"""
    year = f" {t.year}" if t.year != (now or datetime.now()).year else ""
    return f"{t.day} {_MONTHS[t.month - 1]}{year}"


def when(at: Any, now: "datetime | None" = None) -> str:
    """"today 09:14", "yesterday 17:40", "30 Dec 15:21": local time, from seconds since 1970
    or from a text in ISO form; "" when it is neither."""
    try:
        t = datetime.fromtimestamp(at, timezone.utc) if isinstance(at, (int, float)) \
            else datetime.fromisoformat(at)
        t = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone()
    except _ODD:
        return ""
    now = now or datetime.now()
    ago = (now.date() - t.date()).days
    return f"{'today' if ago == 0 else 'yesterday' if ago == 1 else day(t, now)} " \
           f"{t.hour:02}:{t.minute:02}"


class Words:
    """The words for one file: ``rel`` ("/" between folders), and what is in it now.
    ``channels``: {source key: what the app calls it}; ``settings``: {id of a procedure:
    {setting: what the procedure calls it}}."""

    def __init__(self, rel: str, doc: Any, channels: "Mapping[str, str] | None" = None,
                 settings: "Mapping[str, Mapping[str, str]] | None" = None):
        self.rel, self.doc = rel, doc if isinstance(doc, dict) else {}
        self.channels, self.settings = channels or {}, settings or {}
        self.kind = classify(rel)
        self.schema: Any = self.kind.schema

    @property
    def file(self) -> str:
        """Layout “Bakeout”."""
        name = _FILES.get(self.rel) or quoted(self.kind.label or 'File "{}"')
        return name.replace("{}", splitext(basename(self.rel))[0])

    # -- a question ---------------------------------------------------------------------------
    def title(self, mark: Mark) -> str:
        """Gauge “Load lock” › range. A place that this version does not know goes by the
        words that the version had which has asked."""
        at = self.at(mark.path)
        if at is None:
            return " › ".join(map(quoted, (mark.label or mark.path).split(" > ")))
        said = sorted(mark.claims.values(), key=lambda c: c.rank, reverse=True)
        return self.called(at, (*(c.value for c in said), mark.base))

    def at(self, path: str) -> "_Place | None":
        try:
            return answer.place(self.schema, self.doc, path)
        except answer.NotHere:
            return None

    def called(self, at: _Place, known: Iterable = ()) -> str:
        """``known``: what the place held at other times, for an item that is not there now."""
        if at.up is None:
            return self.file
        words: list = []
        for p in _way(at):
            if isinstance(p.node, Keyed):
                words.append(self.thing(p, known if p is at else ()))
            elif isinstance(p.node, Map):
                words += self._entry(p, known)
            else:
                name, label = _name(p.key), _child(p.node, p.key).label
                if p is at or label and not isinstance(_child(p.node, p.key), (Keyed, Map)):
                    words.append(_PLAIN.get(name, name) if not label or
                                 isinstance(_child(p.node, p.key), (Keyed, Map)) else label)
        return _first(" › ".join(words), str.upper)

    def thing(self, at: _Place, known: Iterable = (), part: str = "") -> str:
        """An item of a list by its name: Trend cursor “N2”."""
        item = next((v for v in (*at.values, *known) if isinstance(v, dict)), {})
        space, key = part or _spot(at), _name(at.key)
        if space == "sources":
            return f"Channel “{self.channel(key)}”"
        if space == "processors" and item.get("kind") == "gas":
            return f"Gas analysis of {self.channel(item.get('input'))}"
        name = at.node.name(item) if at.node.name and item else ""
        return quoted(name) or f"{_THINGS.get(space, 'Entry')} “{key}”"

    def called_item(self, part: str, key: str, item: dict) -> str:
        """What ``thing`` says of an item of ``part`` ("panels") that is not in the file."""
        node = next((n for n in _lists(self.schema) if n[0] == part), None)
        return self.thing(_Place(_Place(), node[1], (key, 0), (item,)), part=part) if node \
            else f"{_THINGS.get(part, 'Entry')} “{key}”"

    def _entry(self, at: _Place, known: Iterable) -> list:
        spot, key = _spot(at), _name(at.key)
        if spot == "routes[~]":             # which channel goes into an input
            name, _, what = self._sink(key).rpartition(" > ")
            return [quoted(name), what]
        if spot == "routes[]":
            return [f"Connections of “{self.channel(key)}”"]
        if spot == "names[]":
            name = self.channel(key)
            same = name in [v for v in (*at.values, *known) if isinstance(v, str)]
            return [f"Name of channel “{name}”" + (f" ({key.rpartition('/')[2]})" if same else "")]
        if spot == "instances/bindings[]":
            return [f"channel for input “{key}”"]
        return [f"“{key}”"]

    def _sink(self, key: str) -> str:
        """(The name of a processor's input is its kind, not its number.)"""
        made = key.startswith("procin/") and self._made(f"gas/{key[7:]}")
        return f"{made} > input" if made else _sink_name(key, (self.doc,))

    # -- values -------------------------------------------------------------------------------
    def texts(self, mark: Mark) -> dict:
        """{``Claim.key``: how a person reads the value}. No two are the same: where the
        words do not tell two values apart, what is in the file stands behind them."""
        at, out = self.at(mark.path), {}
        values = {c.key: c.value for c in mark.claims.values()}
        for exact in (False, True):
            out = {k: self.text(at, v, [o for o in values.values() if o is not v], exact, mark.base)
                   for k, v in values.items()}
            if len({*out.values()}) == len(out):
                return out
        return {k: text if [*out.values()].count(text) == 1 else
                f"{text} ({_json(values[k])})" for k, text in out.items()}

    def text(self, at: "_Place | None", value: Any, others: Iterable = (), exact: bool = False,
             base: Any = MISSING) -> str:
        """One value. Of settings that are one value only what differs from the ``others``."""
        if at is None:
            return "the item as it is now" if value is KEPT else \
                "deleted" if value is MISSING else _cut(plain(value))
        does = self.does(at, value, others)
        if does == DELETE:
            return f"Delete the {self.word(at, (base, *others))}"
        if does == KEEP:
            return self._kept(at, at.values[0] if value is KEPT else value, base)
        try:
            return _cut(self._say(at, value, [o for o in others if o is not KEPT], exact))
        except _ODD:                        # not what this place usually holds
            return _cut("nothing" if value is MISSING else plain(value))

    @staticmethod
    def does(at: "_Place | None", value: Any, others: Iterable) -> str:
        """USE, or KEEP and DELETE where it is asked whether an item, or the file, stays."""
        if at is None or at.up is not None and not isinstance(at.node, Keyed):
            return USE
        return DELETE if value is MISSING else KEEP if value is KEPT or MISSING in others else USE

    def pair(self, at: _Place, a: Any, b: Any) -> tuple:
        """Two values of a place, told apart."""
        said = [(self.text(at, a, [b], exact), self.text(at, b, [a], exact))
                for exact in (False, True)]
        return next((p for p in said if p[0] != p[1]), said[1])

    def where(self, mark: Mark) -> str:
        """Layout “Bakeout” · “Pressure” before."""
        at, values = self.at(mark.path), [c.value for c in mark.claims.values()]
        if at is None:
            return self.file
        if KEEP in [self.does(at, v, values) for v in values]:
            what = "deleted on one PC, changed on another"
            return what if at.up is None else f"{self.file} · {what}"
        spot = _spot(at)
        before = self.text(at, mark.base, values) if mark.base is not MISSING else \
            _NOTHING.get(spot) or _NOTHING.get(spot.rpartition("/")[2])
        return self.file + (f" · {one_line(before)} before" if before else "")

    def word(self, at: _Place, known: Iterable = ()) -> str:
        """"gauge", in the middle of a sentence."""
        if at.up is None:
            return "layout" if self.rel.startswith("layouts/") else "file"
        item = next((v for v in (*at.values, *known) if isinstance(v, dict)), {})
        space, kind = _spot(at), item.get("kind")
        if space == "panels" and isinstance(kind, str):
            return WORDS.get(kind, "panel").lower()
        if space == "processors":
            return {"cursor": "trend cursor", "gas": "gas analysis"}.get(str(kind), "processor")
        return _THINGS.get(space, "entry").lower()

    def item(self, mark: Mark) -> str:
        """For "Delete … on every PC?": the gauge “Load lock”."""
        name = "the " + _first(self.title(mark), str.lower)
        return f"{name} from the project's list" if self.rel == "sources.json" else name

    def _kept(self, at: _Place, item: Any, base: Any) -> str:
        """What stays: with what somebody has changed about it, where the question says how it
        was before, else with what one knows such a thing by."""
        what, item = f"Keep the {self.word(at, (item, base))}", item if isinstance(item, dict) else {}
        new = [f"{_first(label, str.lower)} {text}" if text in ("on", "off") else
               f"the {_first(label, str.lower)} {text}"
               for label, text in self._news(at, item, base)] if isinstance(base, dict) else []
        if len(new) > 2:
            new = [new[0], f"{len(new) - 1} other changes"]
        try:
            new = new or [n for n in [self._known_by(at, item)] if n]
        except _ODD:
            pass
        what += f", with {' and '.join(new)}" if new else ", as it is now"
        return what + (". It comes back switched off." if at.up and at.node.deletion_stands else "")

    def _known_by(self, at: _Place, item: dict) -> str:
        spot, state = _spot(at), item.get("state")
        if at.up is None:
            return _some(len(self._items("panels")), "panel") if "layout" in self.doc else ""
        if spot == "windows":
            return f"the start and end {self._span(at, item, [], False)}"
        if not isinstance(state, dict):
            state = {}
        if spot == "processors" and item.get("kind") == "cursor":
            return f"the mass {plain(state['mz'])}"
        if spot != "panels":
            return ""
        if {"min", "max"} <= state.keys():
            span = state if item.get("kind") == "slider" else {k: state[k] for k in ("min", "max")}
            return f"the range {self._range(at, span, [], False)}"
        if state.get("path"):
            return f"the file “{basename(str(state['path']))}”"
        if item.get("kind") == "group":
            return _some(sum(p.get("group") == item["id"] for p in self._items("panels")), "panel")
        routes = self.doc["layout"].get("routes") or {}
        shown = [k for k, sinks in routes.items() if item["id"] in sinks]
        return f"the channel {self.channel(shown[0])}" if len(shown) == 1 \
            else _some(len(shown), "channel")

    def _news(self, at: _Place, item: Any, was: Any) -> Iterable:
        """What differs in an item, as (label, text)."""
        node = pick(at.node.item if isinstance(at.node, Keyed) else _child(at.node, at.key), item)
        if not fits(node, item) or not isinstance(node, Record):
            return
        now, old = (_parts(node, v) if isinstance(v, dict) else {} for v in (item, was))
        for key in sorted({*now, *old}, key=lambda k: (k == "state", str(k) != "title", str(k))):
            child = _child(node, key)
            a, b = (_with_defaults(node, key, v.get(key, MISSING)) for v in (now, old))
            if isinstance(child, Silent) or equal(a, b):
                continue
            place = _Place(_Place(at.up, at.node, at.key, (item,)), node, key, (a,))
            if isinstance(child, Record) and isinstance(a, dict):
                yield from self._news(place, a, b)
            elif isinstance(child, Map):
                yield _PLAIN.get(str(key), str(key)), "changed"
            else:
                yield child.label or _PLAIN.get(_name(key), _name(key)), one_line(self.text(
                    place, a, [b]), 60)

    def _say(self, at: _Place, v: Any, others: list, exact: bool) -> str:
        spot = _spot(at)
        name = spot.rpartition("/")[2]
        if v is MISSING or v is None or v in ("", [], {}):
            nothing = _NOTHING.get(spot) or _NOTHING.get(name)
            if spot == "sources" and v == []:
                return "All channels"
            return nothing or ("nothing" if v is MISSING else plain(v))
        say = getattr(self, "_" + _SPECIAL.get(spot, ""), None)
        if say is not None:
            return say(at, v, others, exact)
        if name in _CHOICES and isinstance(v, str):
            return _CHOICES[name].get(v) or plain(v)
        if isinstance(v, dict):
            return self.lines(at, v, others)
        return plain(v)

    def lines(self, at: _Place, v: dict, others: Iterable) -> str:
        """Settings that are one value: a line for each that differs."""
        others = [o for o in others if isinstance(o, dict)]
        keys = [*dict.fromkeys(k for d in (v, *others) for k in d)]
        keys = [k for k in keys if any(
            not equal(v.get(k, MISSING), o.get(k, MISSING)) for o in others)] or keys
        spot, out = _spot(at), []
        words = self.settings.get(_item_id(at), {}) if spot == "instances/params" else {}
        order = [*(words or _KEYS)]         # as the dialog has them; the file has them sorted
        keys.sort(key=lambda k: order.index(k) if k in order else len(order))
        node = pick(_child(at.node, at.key), v) if isinstance(at.node, Keyed) else None
        for k in keys:
            said = v.get(k, MISSING)
            label = words.get(k) or (k if spot == "instances/params" else
                                     _KEYS.get(k) or _PLAIN.get(k, k))
            if spot == "instances/params":
                text = "default" if said is MISSING else _bare(said)
            elif k == "kind":
                text = WORDS.get(str(said), _bare(said))
            elif isinstance(node, Record):      # a whole item: as its parts would be said
                text = one_line(self.text(_Place(at, node, k, (said,)), said,
                                          [o.get(k, MISSING) for o in others]), 200)
            else:
                text = "default" if said is MISSING else \
                    _CHOICES.get(k, {}).get(str(said)) or _bare(said)
            out.append(f"{label}: {text}")
        return "\n".join(out)

    # -- the places that have words of their own ------------------------------------------------
    def _range(self, _at: Any, v: dict, _others: list, _exact: bool) -> str:
        """0 to 30 V, step 0.5"""
        unit = f" {v['unit']}" if v.get("unit") else ""
        step = f", step {plain(v['step'])}" if "step" in v else ""
        return f"{plain(v['min'])} to {plain(v['max'])}{unit}{step}"

    def _scale(self, _at: Any, v: dict, others: list, _exact: bool) -> str:
        said = {"step": "Major ticks: " + (f"every {plain(v['step'])}" if v["step"]
                                           else "automatic"),
                "decimals": f"Decimals: {plain(v['decimals'])}"}
        return "\n".join([text for k, text in said.items() if any(
            not equal(v[k], o.get(k, MISSING)) for o in others)] or said.values())

    def _band(self, _at: Any, v: dict, others: list, _exact: bool) -> str:
        sigma = f"{plain(v['sigma_k'])}σ" + (" (95%)" if v["sigma_k"] == 2 else "")
        if v["show_sigma"]:
            return f"on, {sigma}"
        return "off" if all(o.get("show_sigma") for o in others if isinstance(o, dict)) \
            else f"off ({sigma})"

    def _size(self, _at: Any, v: dict, _others: list, _exact: bool) -> str:
        return f"{plain(v['width'])} × {plain(v['height'])} pixels, {plain(v['dpi'])} dpi"

    def _region(self, _at: Any, v: list, _others: list, _exact: bool) -> str:
        x, y, w, h = map(plain, v)
        return f"{w} × {h} pixels at {x}, {y}"

    def _limits(self, _at: Any, v: dict, _others: list, _exact: bool) -> str:
        lo, hi = v.get("vmin"), v.get("vmax")
        if lo is None or hi is None:
            return "any value" if lo is hi else f"up to {plain(hi)}" if lo is None \
                else f"from {plain(lo)}"
        return f"{plain(lo)} to {plain(hi)}"

    def _span(self, _at: Any, v: Any, _others: list, exact: bool) -> str:
        """A campaign, a bookmark, a watch window."""
        if isinstance(v, str):
            return _CHOICES["watch"].get(v) or plain(v)
        t0, t1 = v.get("t0"), v.get("t1")
        text = span_text(t0, t1)
        if exact or not text:
            text = " – ".join(_second(t) for t in (t0, t1) if t)
        return text or "no start"

    def _channel(self, _at: Any, v: Any, _others: list, _exact: bool) -> str:
        return self.channel(v)

    def _inputs(self, _at: Any, v: list, _others: list, _exact: bool) -> str:
        return "\n".join(quoted(self._sink(s).rpartition(" > ")[0]) for s in v)

    def _channels(self, _at: Any, v: list, _others: list, _exact: bool) -> str:
        return "\n".join(sorted(self.channel(c["key"] if isinstance(c, dict) else c) for c in v))

    def _panel(self, _at: Any, v: str, _others: list, _exact: bool) -> str:
        found = next((p for p in self._items("panels") if p.get("id") == v), None)
        kind = v.rpartition("-")[0]
        return quoted(_panel_name(found)) if found else f"{WORDS.get(kind, 'Panel')} “{v}”"

    def _items(self, part: str) -> list:
        layout = self.doc.get("layout")
        found = layout.get(part) if isinstance(layout, dict) else None
        return [i for i in found if isinstance(i, dict)] if isinstance(found, list) else []

    def channel(self, key: Any) -> str:
        """What the app calls a source: an instrument's channel, or something in this layout
        that gives values itself. Of an instrument that is not known here the key is all
        there is, and the name the layout has for it."""
        if not isinstance(key, str) or not key:
            return "no channel"
        if self.channels.get(key):
            return self.channels[key]
        if made := self._made(key):
            return made
        uuid, slash, channel = key.partition("/")
        if not slash:
            return key
        devices = self.doc.get("devices")
        device = next((d.get("friendly") for d in devices if isinstance(d, dict)
                       and d.get("uuid") == uuid), None) if isinstance(devices, list) else None
        return compose_label(channel, device if isinstance(device, str) and device
                             else "unknown instrument")

    def _made(self, key: str) -> str:
        """A source of this layout's own: a control, a text detection, a cursor."""
        made = _made_by(key)
        if made is None:
            return ""
        part = {"panel": "panels", "reader": "detectors"}.get(made[0], "processors")
        item = next((i for i in self._items(part) if i.get("id") == made[1]), None)
        word, _, rest = key.partition("/")
        if item is None:
            kind = {"panel": WORDS.get(made[1].rpartition("-")[0], "Panel"),
                    "reader": "Text detection"}.get(made[0]) or {
                        "cur": "Trend cursor", "gas": "Gas analysis", "model": "Gas analysis"}.get(
                            word, "Processor")
            return f"{kind} “{made[1]}”"
        if item.get("kind") == "gas":
            gas = rest.partition("/")[2]
            of = self.channel(item["input"]) if isinstance(item.get("input"), str) \
                and _made_by(item["input"]) is None else "a spectrum"
            return f"{gas or 'Fit'} (gas analysis of {of})"
        # (found with the item's own id, so the place is there)
        return self.called_item(part, made[1], item)


#: who says what stands in a place: the name of a method of ``Words``
_SPECIAL = {
    "panels/state/min+max": "range", "panels/state/min+max+step+unit": "range",
    "panels/state/step+decimals": "scale", "panels/state/show_sigma+sigma_k": "band",
    "panels/export_spec/width+height+dpi": "size", "export_default/width+height+dpi": "size",
    "detectors/roi": "region", "detectors/vmin+vmax": "limits", "detectors/sink": "panel",
    "panels/group": "panel", "windows/t0+t1": "span", "span": "span", "instances/watch": "span",
    "routes[~]": "channel", "instances/bindings[]": "channel", "processors/input": "channel",
    "routes[]": "inputs", "sources": "channels"}


def _some(n: int, what: str) -> str:
    return f"{n} {what}{'s' if n != 1 else ''}" if n else ""


def _lists(node: Any, name: str = "") -> Iterable:
    """The lists of things in a schema, as (name, node)."""
    if isinstance(node, Keyed):
        yield name, node
    for key, child in node.fields.items() if isinstance(node, Record) else ():
        yield from _lists(child, key)


def _panel_name(panel: dict) -> str:
    title = panel.get("title")
    return f'{WORDS.get(str(panel.get("kind")), "Panel")} ' \
           f'"{title if isinstance(title, str) and title else panel.get("id")}"'


def _way(at: _Place) -> list:
    """The places on the way to this one, the outermost first."""
    out: list = []
    p: "_Place | None" = at
    while p is not None and p.up is not None:
        out.insert(0, p)
        p = p.up
    return out


def _spot(at: _Place) -> str:
    """Which kind of place it is: panels/state/min+max, without the id of the panel. An entry
    of a map has [], an input that takes one source [~]."""
    names: list = []
    for p in _way(at):
        if isinstance(p.node, Map):
            names[-1:] = [(names or [""])[-1] + ("[~]" if _is_single(p.node, p.key) else "[]")]
        elif isinstance(p.node, Record):
            names.append(_name(p.key))
    return "/".join(names[1:] if len(names) > 1 and names[0] in ("layout", "favorites") else names)


def _item_id(at: _Place) -> str:
    return next((_name(p.key) for p in reversed(_way(at)) if isinstance(p.node, Keyed)), "")


# --- any value ---------------------------------------------------------------------------

def plain(v: Any) -> str:
    """A value of which nothing is known but what it is."""
    if isinstance(v, str):
        return f"“{v}”" if v else "empty"
    if isinstance(v, (list, tuple)):
        return ", ".join(map(_bare, v)) if v else "empty"
    if isinstance(v, dict):
        return ", ".join(f"{k}: {_bare(x)}" for k, x in v.items()) if v else "empty"
    return _bare(v)


def _bare(v: Any) -> str:
    """Behind a label, where nobody takes a text for a word of the window: without marks."""
    if v is None:
        return "none"
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, float):
        return repr(v).removesuffix(".0")
    if isinstance(v, str):
        return v or "empty"
    if not isinstance(v, (list, tuple, dict)):
        return str(v)
    if any(isinstance(x, (list, dict)) for x in (v.values() if isinstance(v, dict) else v)):
        return _some(len(v), "setting" if isinstance(v, dict) else "item")
    return ", ".join(f"{k}: {_bare(x)}" for k, x in v.items()) if isinstance(v, dict) and v else \
        ", ".join(map(_bare, v)) or "empty"


def _json(v: Any) -> str:
    return "nothing" if v is MISSING else "kept" if v is KEPT else \
        json.dumps(v, ensure_ascii=False, default=str)[:300]


def _cut(text: str) -> str:
    return text if len(text) <= LONGEST else text[:LONGEST] + " …"


def _second(t: Any) -> str:
    """A time to the second; the span's own words end with the minute."""
    at = span_time(t)
    return plain(t) if at is None else time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))
