"""The events a procedure reacts to (DESIGN §18.4 "Triggers", "The ctx API").

Every event has an ``id`` and a data time ``t`` (and ``t_end`` for regions); the
pair plus ``t_end`` is the run log's dedupe key, and ``id`` names the report block
and the run's asset folder. Ids are pure functions of the data, so the live path
and a history replay produce the same id for the same happening:

* ``TagEvent`` — the tag's id;
* ``ThresholdEvent`` — ``thr:<sink>:<below|above><level>[:h<hold_s>]:<t_cross ms>``:
  the trigger is part of the id, so two thresholds on one sink crossed by the same
  sample are two events (two runs, two blocks), and *Run again* finds exactly the
  handler that detected the crossing;
* ``SpanEvent`` — ``span:<t0 ms>-<t1 ms>``;
* ``PredicateEvent`` (an ``on_event`` firing, the handler's view of it) —
  ``evt:<handler>:<key>`` for a predicate that returned a key (no time: the key IS
  the identity, so a key that already ran dedupes across restarts and between live
  and replay), else ``evt:<handler>:<t ms>``. ``ReadingEvent`` only ever reaches
  predicates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def ms(t: float) -> int:
    """Epoch seconds as integer milliseconds (event ids, dedupe keys)."""
    return int(round(float(t) * 1000.0))


def num(x: float) -> str:
    """A level or hold time as it appears in an event id: exact (``repr``), with a
    whole number written without ``.0`` (``2``, ``0.001``, ``1e-05``)."""
    x = float(x)
    return str(int(x)) if x.is_integer() and abs(x) < 1e15 else repr(x)


@dataclass(frozen=True)
class TagEvent:
    tag: Any                       # a Marker copy (never a GUI-owned object)
    local: bool = True             # created on this machine (not a hub arrival)
    targeted: bool = False         # carries a procedure:<id> ref

    def __getattr__(self, name: str):
        # handlers written as ``def run(ctx, tag)`` read tag.label / tag.kind straight
        # off the event; only attributes the event itself lacks get here
        if name == "tag" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.tag, name)

    @property
    def id(self) -> str:
        return str(self.tag.id)

    @property
    def t(self) -> float:
        return float(self.tag.t)

    @property
    def t_end(self) -> "float | None":
        te = getattr(self.tag, "t_end", None)
        return None if te is None else float(te)


@dataclass(frozen=True)
class ThresholdEvent:
    sink: str
    key: str                       # the source key the sink was bound to
    t_cross: float
    value: float
    below: "float | None" = None   # the trigger that detected it (ThresholdTrigger)
    above: "float | None" = None
    hold_s: float = 0.0

    @property
    def trigger_tag(self) -> str:
        """``below<level>`` / ``above<level>`` plus ``:h<hold_s>`` when held ("" for
        an event without its trigger)."""
        if self.below is not None:
            out = f"below{num(self.below)}"
        elif self.above is not None:
            out = f"above{num(self.above)}"
        else:
            return ""
        return out + (f":h{num(self.hold_s)}" if self.hold_s else "")

    @property
    def id(self) -> str:
        trig = self.trigger_tag
        return f"thr:{self.sink}:{trig + ':' if trig else ''}{ms(self.t_cross)}"

    @property
    def t(self) -> float:
        return self.t_cross

    @property
    def t_end(self) -> None:
        return None


@dataclass(frozen=True)
class ReadingEvent:
    sink: str
    key: str
    t: float
    value: float

    @property
    def id(self) -> str:
        return f"rd:{self.sink}:{ms(self.t)}"

    @property
    def t_end(self) -> None:
        return None


@dataclass(frozen=True)
class SpanEvent:
    t0: float
    t1: float

    @property
    def id(self) -> str:
        return f"span:{ms(self.t0)}-{ms(self.t1)}"

    @property
    def t(self) -> float:
        return self.t0

    @property
    def t_end(self) -> float:
        return self.t1


@dataclass(frozen=True)
class PredicateEvent:
    """What an ``on_event`` handler receives: the event that made its predicate
    fire (``source``, a TagEvent or ReadingEvent) and the key it returned."""
    source: Any
    handler: str
    key: Any = None

    @property
    def keyed(self) -> bool:
        return self.key is not None and self.key is not True

    @property
    def id(self) -> str:
        if self.keyed:
            return f"evt:{self.handler}:{self.key}"
        return f"evt:{self.handler}:{ms(self.source.t)}"

    @property
    def t(self) -> float:
        return float(self.source.t)

    @property
    def t_end(self) -> "float | None":
        return getattr(self.source, "t_end", None)


def event_to_dict(ev) -> dict:
    """A JSON-able description of ``ev`` for the run log (enough to run it again)."""
    if isinstance(ev, TagEvent):
        tag = ev.tag
        return {"type": "tag", "id": ev.id, "t": ev.t, "t_end": ev.t_end,
                "kind": getattr(tag, "kind", ""), "label": getattr(tag, "label", ""),
                "refs": list(getattr(tag, "refs", None) or []),
                "projects": list(getattr(tag, "projects", None) or []),
                "origin_kind": getattr(tag, "origin_kind", "user"),
                "local": ev.local, "targeted": ev.targeted}
    if isinstance(ev, ThresholdEvent):
        return {"type": "threshold", "id": ev.id, "t": ev.t, "t_end": None,
                "sink": ev.sink, "key": ev.key, "value": ev.value,
                "below": ev.below, "above": ev.above, "hold_s": ev.hold_s}
    if isinstance(ev, SpanEvent):
        return {"type": "span", "id": ev.id, "t": ev.t0, "t_end": ev.t1}
    if isinstance(ev, PredicateEvent):
        out = {"type": "predicate", "id": ev.id, "t": ev.t, "t_end": ev.t_end,
               "handler": ev.handler, "key": _key_out(ev.key),
               "source": event_to_dict(ev.source)}
        if isinstance(ev.key, tuple):
            out["key_tuple"] = True            # JSON has no tuples: restore one
        return out
    if isinstance(ev, ReadingEvent):
        return {"type": "reading", "id": ev.id, "t": ev.t, "t_end": None,
                "sink": ev.sink, "key": ev.key, "value": ev.value}
    raise TypeError(f"not an event: {ev!r}")


def event_from_dict(d: dict, tag_lookup=None):
    """The inverse of ``event_to_dict``. A tag event takes the current tag from
    ``tag_lookup(id)`` when it still exists, else a Marker rebuilt from the log."""
    kind = d.get("type")
    if kind == "tag":
        tag = tag_lookup(d["id"]) if tag_lookup is not None else None
        if tag is None:
            from ..core.tag import Marker
            tag = Marker(id=d["id"], t=float(d["t"]), kind=d.get("kind") or "tag",
                         label=d.get("label") or "", t_end=d.get("t_end"),
                         origin_kind=d.get("origin_kind") or "user",
                         projects=list(d.get("projects") or []))
            tag.refs = list(d.get("refs") or [])        # type: ignore[attr-defined]
        return TagEvent(tag=tag, local=bool(d.get("local", True)),
                        targeted=bool(d.get("targeted", False)))
    if kind == "threshold":
        return ThresholdEvent(sink=d["sink"], key=d.get("key") or "",
                              t_cross=float(d["t"]), value=float(d.get("value") or 0.0),
                              below=_opt_float(d.get("below")),
                              above=_opt_float(d.get("above")),
                              hold_s=float(d.get("hold_s") or 0.0))
    if kind == "span":
        return SpanEvent(t0=float(d["t"]), t1=float(d["t_end"]))
    if kind == "reading":
        return ReadingEvent(sink=d["sink"], key=d.get("key") or "", t=float(d["t"]),
                            value=float(d.get("value") or 0.0))
    if kind == "predicate":
        src = event_from_dict(d["source"], tag_lookup)
        key = d.get("key")
        if d.get("key_tuple") and isinstance(key, list):
            key = _tuplify(key)
        return PredicateEvent(source=src, handler=d.get("handler") or "", key=key)
    raise ValueError(f"unknown event type {kind!r}")


def _key_out(key):
    """A predicate key as JSON can hold it (tuples as lists, recursively)."""
    if isinstance(key, tuple):
        return [_key_out(k) for k in key]
    if key is None or isinstance(key, (str, int, float)):
        return key
    return repr(key)


def _tuplify(v):
    return tuple(_tuplify(x) for x in v) if isinstance(v, list) else v


def _opt_float(v) -> "float | None":
    return None if v is None else float(v)
