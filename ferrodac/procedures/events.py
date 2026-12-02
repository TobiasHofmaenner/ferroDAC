"""The events a procedure reacts to (DESIGN §18.4 "Triggers", "The ctx API").

Every event has an ``id`` and a data time ``t`` (and ``t_end`` for regions); the
pair plus ``t_end`` is the run log's dedupe key, and ``id`` names the report block
and the run's asset folder. Ids are pure functions of the data, so the live path
and a history replay produce the same id for the same happening:

* ``TagEvent`` — the tag's id;
* ``ThresholdEvent`` — ``thr:<sink>:<t_cross in ms>``;
* ``SpanEvent`` — ``span:<t0 ms>-<t1 ms>``;
* ``PredicateEvent`` (an ``on_event`` firing, the handler's view of it) —
  ``evt:<key>`` for a predicate that returned a key, else
  ``evt:<handler>:<t ms>``. ``ReadingEvent`` only ever reaches predicates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def ms(t: float) -> int:
    """Epoch seconds as integer milliseconds (event ids, dedupe keys)."""
    return int(round(float(t) * 1000.0))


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

    @property
    def id(self) -> str:
        return f"thr:{self.sink}:{ms(self.t_cross)}"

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
    def id(self) -> str:
        if self.key is not None and self.key is not True:
            return f"evt:{self.key}"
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
                "sink": ev.sink, "key": ev.key, "value": ev.value}
    if isinstance(ev, SpanEvent):
        return {"type": "span", "id": ev.id, "t": ev.t0, "t_end": ev.t1}
    if isinstance(ev, PredicateEvent):
        key = ev.key if isinstance(ev.key, (str, int, float)) else None
        return {"type": "predicate", "id": ev.id, "t": ev.t, "t_end": ev.t_end,
                "handler": ev.handler, "key": key, "source": event_to_dict(ev.source)}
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
                              t_cross=float(d["t"]), value=float(d.get("value") or 0.0))
    if kind == "span":
        return SpanEvent(t0=float(d["t"]), t1=float(d["t_end"]))
    if kind == "reading":
        return ReadingEvent(sink=d["sink"], key=d.get("key") or "", t=float(d["t"]),
                            value=float(d.get("value") or 0.0))
    if kind == "predicate":
        src = event_from_dict(d["source"], tag_lookup)
        return PredicateEvent(source=src, handler=d.get("handler") or "", key=d.get("key"))
    raise ValueError(f"unknown event type {kind!r}")
