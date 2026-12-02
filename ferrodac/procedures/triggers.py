"""Trigger logic, shared by the live path and history replay (DESIGN §18.4 "Triggers").

Everything here is a pure function or a small state machine fed with *ok,
non-partial scalar samples in data-time order*. The runner feeds the live engine
subscription through it sample by sample; Build report and *Run over window…* feed
``read_raw`` results through it in one batch. Because nothing here looks at the
wall clock, the two paths produce the same events with the same ids — the tests
pin exactly that.

Delivery rules for tags (``tag_fires``):

* a tag is never delivered to the instance that produced it (origin
  ``procedure`` with origin id = the instance): results and error tags cannot
  re-trigger their own procedure;
* hub arrivals (``local=False``) never fire automatically (§18.4 "Not in this
  step"), targeted or not: a manual run made on another machine ran THERE, and
  running it again here would write a second report block and a colliding commit;
* a tag carrying ``procedure:<id>`` refs is *targeted*: among local firings (and
  in a replay) it fires those instances and no other, whatever the watch window
  says;
* an untargeted tag fires every declaring instance; a user tag always, a
  device/processor/system/procedure tag only when its data time lies inside the
  instance's watch window.
"""

from __future__ import annotations

import math
from typing import Callable

from ..store.intervals import GAP_MIN_S
from .contract import RecordingTrigger, TagTrigger, ThresholdTrigger
from .events import PredicateEvent, ThresholdEvent, ms

ORIGIN_PROCEDURE = "procedure"
REF_PROCEDURE = "procedure"
REF_SAMPLE = "sample"
REF_PROJECT = "project"


# -- refs ------------------------------------------------------------------------
def tag_refs(tag) -> list:
    """The tag's non-project refs (``Marker.refs`` once §18.2 lands; [] before)."""
    return [str(r) for r in (getattr(tag, "refs", None) or [])]


def refs_of(tag, dim: str) -> list:
    """The ids of ``tag``'s refs in dimension ``dim`` (``sample`` → ``["s1", …]``)."""
    out = []
    for r in tag_refs(tag):
        d, sep, ident = r.partition(":")
        if sep and d == dim and ident:
            out.append(ident)
    if dim == REF_PROJECT:
        out += [str(p) for p in (getattr(tag, "projects", None) or []) if p not in out]
    return out


def targets(tag) -> set:
    """The instance ids a tag is aimed at (its ``procedure:<id>`` refs)."""
    return set(refs_of(tag, REF_PROCEDURE))


def in_project(tag, project_id: str) -> bool:
    """The Events-lens rule for a run of ``project_id``: an unfiled tag belongs to
    every project, a filed one (``Marker.projects`` or ``project:`` refs) only to
    the projects it names, and a tag aimed at an instance (``procedure:`` refs)
    belongs wherever that instance runs. A parallel chamber's tags in an
    overlapping span therefore never fire, nor show in ``ctx.tags``, here."""
    if not project_id:
        return True
    projects = refs_of(tag, REF_PROJECT)
    return not projects or project_id in projects or bool(targets(tag))


def is_own(instance_id: str, tag) -> bool:
    return (getattr(tag, "origin_kind", "") == ORIGIN_PROCEDURE
            and getattr(tag, "origin_id", "") == instance_id)


# -- watch windows ---------------------------------------------------------------
def resolve_window(watch, *, span=None, enabled_at: "float | None" = None) -> tuple:
    """``(t0, t1)`` (``t1`` None = towards live) for an instance's ``watch`` setting:
    ``"campaign"`` (the project span; ``"live"`` without one), ``"live"`` (from
    ``enabled_at``), ``{"t0": T, "t1": None}`` or a fixed ``{"t0", "t1"}``."""
    if isinstance(watch, dict):
        t0 = watch.get("t0")
        t1 = watch.get("t1")
        return (float(t0) if t0 is not None else -math.inf,
                float(t1) if t1 is not None else None)
    if watch in (None, "", "campaign") and span is not None and span[0] is not None:
        t1 = span[1] if len(span) > 1 else None
        return (float(span[0]), None if t1 is None else float(t1))
    # "live", or a campaign without a span
    return (float(enabled_at) if enabled_at is not None else math.inf, None)


def in_window(t: float, window: tuple) -> bool:
    t0, t1 = window
    return t >= t0 and (t1 is None or t <= t1)


def window_closed(window: tuple, now: float) -> bool:
    """The window lies wholly in the past: nothing automatic can fire any more."""
    return window[1] is not None and window[1] < now


# -- tags ------------------------------------------------------------------------
def tag_matches(trig, tag) -> bool:
    """Does ``tag`` satisfy one tag-shaped trigger (on_tag kind/label; on_recording =
    a closed recording)?"""
    if getattr(tag, "deleted", False):
        return False
    if isinstance(trig, TagTrigger):
        return (getattr(tag, "kind", None) == trig.kind
                and (trig.label is None or getattr(tag, "label", None) == trig.label))
    if isinstance(trig, RecordingTrigger):
        return getattr(tag, "kind", None) == "recording" and \
            getattr(tag, "t_end", None) is not None
    return False


def tag_fires(instance_id: str, tag, *, local: bool, window: tuple,
              replay: bool = False) -> bool:
    """Whether ``tag`` may fire ``instance_id`` at all (the trigger match aside).
    ``replay`` (Build report, *Run over window…*) admits hub arrivals: the window
    scan is the explicit, by-hand path."""
    if is_own(instance_id, tag):
        return False
    if not local and not replay:
        return False                      # hub arrivals never fire live, aimed or not
    aimed = targets(tag)
    if aimed:
        return instance_id in aimed
    if getattr(tag, "origin_kind", "user") == "user" and not replay:
        return True
    return in_window(float(tag.t), window)


# -- thresholds ------------------------------------------------------------------
_UNKNOWN, _FALSE, _TRUE = "unknown", "false", "true"


class ThresholdDetector:
    """``on_threshold`` as a state machine over data time (§18.4):

    * the state starts *unknown*; the first sample only sets it and never fires;
    * from *false*, the first sample meeting the condition marks ``t_cross``; the
      condition must hold for every sample until the first one with
      ``t >= t_cross + hold_s``, which fires (event time ``t_cross``, value at
      ``t_cross``) and moves to *true*;
    * from *true*, re-arming needs the opposite condition to hold for ``hold_s``
      (hysteresis by construction);
    * a gap longer than ``gap_s`` (GAP_MIN_S) between samples resets to *unknown*;
    * NaN and out-of-order samples are ignored.
    """

    def __init__(self, trig: ThresholdTrigger, key: str = "", gap_s: float = GAP_MIN_S):
        self.trig = trig
        self.key = key
        self.gap_s = float(gap_s)
        self.reset()

    def reset(self) -> None:
        self.state = _UNKNOWN
        self._pending: "tuple[float, float] | None" = None
        self._last_t: "float | None" = None

    def cond(self, v: float) -> bool:
        if self.trig.below is not None:
            return v < self.trig.below
        return self.trig.above is not None and v > self.trig.above

    def feed(self, t: float, v: float) -> "ThresholdEvent | None":
        t, v = float(t), float(v)
        if math.isnan(v) or math.isnan(t):
            return None
        if self._last_t is not None:
            if t < self._last_t:
                return None
            if t - self._last_t > self.gap_s:
                self.state, self._pending = _UNKNOWN, None
        self._last_t = t
        c = self.cond(v)
        if self.state == _UNKNOWN:
            self.state = _TRUE if c else _FALSE
            self._pending = None
            return None
        hold = self.trig.hold_s
        if self.state == _FALSE:
            if not c:
                self._pending = None
                return None
            if self._pending is None:
                self._pending = (t, v)
            if t >= self._pending[0] + hold:
                t_cross, v_cross = self._pending
                self.state, self._pending = _TRUE, None
                return ThresholdEvent(sink=self.trig.sink, key=self.key,
                                      t_cross=t_cross, value=v_cross,
                                      below=self.trig.below, above=self.trig.above,
                                      hold_s=float(self.trig.hold_s or 0.0))
            return None
        # state TRUE: wait for the opposite condition to hold for hold_s
        if c:
            self._pending = None
            return None
        if self._pending is None:
            self._pending = (t, v)
        if t >= self._pending[0] + hold:
            self.state, self._pending = _FALSE, None
        return None

    def feed_many(self, ts, vs) -> list:
        out = []
        for t, v in zip(ts, vs, strict=True):
            ev = self.feed(t, v)
            if ev is not None:
                out.append(ev)
        return out


# -- on_event --------------------------------------------------------------------
class PredicateView:
    """The restricted view a predicate gets: the event, the params and the last
    value per routed sink. No reads, no waits — a predicate is a fast filter run
    on the runner thread, not a handler."""

    __slots__ = ("event", "params", "last")

    def __init__(self, event, params: dict, last: dict):
        self.event = event
        self.params = params
        self.last = last                   # {sink: (t, v)}

    def value(self, sink: str):
        tv = self.last.get(sink)
        return None if tv is None else tv[1]


class EdgeDetector:
    """Edge-triggering for ``on_event``: a predicate returning a bool fires on each
    False→True transition; one returning a key (anything but a bool or None) fires
    once per distinct key, and a falsy result resets the bool edge. Exceptions
    propagate to the runner, which counts them against the instance.

    Like the threshold state machine, the detector starts in an *unknown* state:
    the first evaluation after (re)arming only records what the predicate says and
    never fires. Live, a re-arm (restart, enable toggle, rebinding) therefore does
    not fire again inside a condition that already held, and a Build report whose
    window starts inside a true region does not invent an event live never had."""

    def __init__(self, fn: Callable, name: str = ""):
        self.fn = fn
        self.name = name or getattr(fn, "__name__", "predicate")
        self._known = False
        self._prev = False
        self._keys: set = set()

    def feed(self, view: PredicateView) -> "tuple[bool, object]":
        r = self.fn(view, view.event)
        first = not self._known
        self._known = True
        if r is None or r is False:
            self._prev = False
            return False, None
        if r is True:
            fire = not self._prev and not first
            self._prev = True
            return fire, None
        try:
            key = r if isinstance(r, (str, int, float, tuple)) else repr(r)
            hash(key)
        except TypeError:
            key = repr(r)
        if key in self._keys:
            return False, key
        self._keys.add(key)
        return not first, key


def dedupe_key(instance_id: str, event) -> str:
    """The run log key ``(instance, event id, event time, t_end)`` as one string.
    A keyed predicate event leaves the times out: its key is its identity, so a
    key that already ran is not run again after a restart or re-arm, nor by a
    Build report whose window starts later (the run log still records the real
    event time)."""
    if isinstance(event, PredicateEvent) and event.keyed:
        return f"{instance_id}|{event.id}||"
    te = getattr(event, "t_end", None)
    return f"{instance_id}|{event.id}|{ms(event.t)}|{'' if te is None else ms(te)}"
