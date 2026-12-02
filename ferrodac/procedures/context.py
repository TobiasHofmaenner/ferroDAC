"""``ctx`` — the API a procedure handler programs against (DESIGN §18.4 "The ctx API").

One ``Context`` per run, built by the runner from a frozen snapshot taken at firing
time: the trigger event, the instance's ``sink → source key`` map, its params, and
its project's id, path and span. A route changed or a project switched mid-run does
not change what the run reads or where it writes.

Time is DATA time throughout. ``wait_until`` is a polling cursor over
``services.read_raw``: it reads from the cursor towards the present, keeps only
samples it has not seen (strictly later than the cursor, with samples sharing the
cursor's timestamp counted so none is lost or repeated), sleeps ``poll_s`` on the
run's cancel event only when it has caught up with ``services.now()``, and raises
``Timeout`` when a sample lies past the deadline or the present has moved past the
deadline (plus a short grace for late samples). The same code therefore serves a
live run and a re-run months later, and a handler cannot tell them apart. There is
deliberately no ``ctx.latest``: it would answer today's value inside a replay.

Reads return values in the SINK's declared unit (``core.units.convert``), so a Pa
gauge routed into an mbar sink meets an mbar threshold.
"""

from __future__ import annotations

import math
import os
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from ..core import units as _units
from ..core.wirecheck import contained
from . import docsection, templates
from ._files import atomic_write
from .contract import Cancelled, ProcedureError, Timeout
from .events import PredicateEvent, SpanEvent, TagEvent, ThresholdEvent
from .services import NOT_PLACED, PlotJob
from .triggers import REF_PROCEDURE, REF_PROJECT, REF_SAMPLE, refs_of, tag_refs

#: uuid5 namespace of result-tag ids: uuid5(NAMESPACE, "<instance>:<event>:<key>").
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://ferrodac/procedures/result-tag")
SEVERITY_ALIASES = {"warning": "warn", "err": "error", "information": "info"}
SEVERITIES = ("info", "warn", "error", "critical")
LATE_S = 10.0           # grace after a deadline for samples still in flight
READ_CHUNK_S = 3600.0   # wait_until reads history at most this much at a time
_SAFE_SEG = re.compile(r"[^A-Za-z0-9_.-]+")


def safe_segment(text: str) -> str:
    """``text`` as one portable path segment (event ids carry ``:``)."""
    s = _SAFE_SEG.sub("_", str(text)).strip("._") or "_"
    return s[:120]


def block_id_for(instance_id: str, event_id: str) -> str:
    bid = f"{instance_id}:{event_id}".replace('"', "_").replace("\n", "_")
    while "--" in bid:
        bid = bid.replace("--", "-_")
    return bid


@dataclass(frozen=True)
class InstanceRef:
    id: str
    name: str
    template: str


@dataclass(frozen=True)
class ProjectRef:
    id: str
    name: str
    path: str
    span: "tuple | None"


@dataclass(frozen=True)
class SinkHandle:
    name: str
    key: str            # the bound source key ("" when unrouted)
    unit: str           # the sink's declared unit (reads arrive in it)
    label: str
    routed: bool
    source_unit: str = ""
    required: bool = True


class AssetPath(str):
    """A project-relative POSIX path to a file the run wrote (``ctx.plot``,
    ``ctx.save``). ``ctx.report`` rewrites it relative to the doc's own folder, so
    an image link works wherever the doc sits in the project."""

    abs_path: str = ""

    def __new__(cls, rel: str, abs_path: str = ""):
        obj = super().__new__(cls, rel)
        obj.abs_path = abs_path
        return obj


class Context:
    """See the module docstring and docs/procedures.md for the handler's view."""

    def __init__(self, services, *, instance: InstanceRef, project: ProjectRef, event,
                 params: dict, sinks: dict, template_path: str, heading: str, doc: str,
                 cancel, window_end: "float | None" = None,
                 tag_source: "Callable | None" = None,
                 status_cb: "Callable[[str], None] | None" = None,
                 procedure_title: str = ""):
        self._s = services
        self.instance = instance
        self.project = project
        self.event = event
        self.params = dict(params)
        self._sinks = dict(sinks)
        self._template_path = template_path
        self._heading = heading
        self._doc = doc
        self._cancel = cancel
        self._window_end = window_end
        self._tag_source = tag_source
        self._status_cb = status_cb
        self._title = procedure_title or instance.template
        self._calls = 0
        self.problems: list = []
        self.logs: list = []
        self.outputs: dict = {"tags": [], "files": [], "blocks": []}
        self.warned = False
        self._horizon: "float | None" = None   # the latest data time a wait returned
        self.run_dir = os.path.join(project.path, "reports", "procedures",
                                    safe_segment(instance.id), safe_segment(event.id))

    # -- cancellation ----------------------------------------------------------
    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check(self) -> None:
        """Raise Cancelled when the run was cancelled (call it in long loops)."""
        if self._cancel.is_set():
            raise Cancelled()

    def _sleep(self, seconds: float) -> None:
        if self._cancel.wait(max(0.0, seconds)):
            raise Cancelled()

    # -- sinks + reads ---------------------------------------------------------
    def sink(self, name: str) -> "SinkHandle | None":
        return self._sinks.get(name)

    def _handle(self, name: str) -> SinkHandle:
        h = self._sinks.get(name)
        if h is None:
            raise ProcedureError(f"no sink named {name!r} (SINKS declares "
                                 f"{', '.join(sorted(self._sinks)) or 'none'})")
        if not h.routed or not h.key:
            raise ProcedureError(f"sink {name!r} is not routed")
        return h

    def _convert(self, h: SinkHandle, v):
        if not h.unit or not h.source_unit or h.unit == h.source_unit:
            return v
        out = _units.convert(v, h.source_unit, h.unit)
        if out is None:
            raise ProcedureError(f"sink {h.name!r}: cannot convert {h.source_unit!r} "
                                 f"to {h.unit!r}")
        return out

    def _raw(self, h: SinkHandle, t0: float, t1: float) -> tuple:
        self.check()
        problems: list = []
        t, v = self._s.read_raw(h.key, float(t0), float(t1), problems)
        for p in problems:
            if p not in self.problems:
                self.problems.append(p)
        t = np.asarray(t, dtype=float)
        v = np.asarray(self._convert(h, np.asarray(v, dtype=float)), dtype=float)
        return t, v

    def read(self, name: str, t0: float, t1: float) -> tuple:
        """Full-resolution ``(t, v)`` arrays of sink ``name`` in ``[t0, t1]``."""
        return self._raw(self._handle(name), t0, t1)

    def query(self, name: str, t0: float, t1: float, max_points: int = 2000) -> tuple:
        """Like ``read`` but decimated to about ``max_points`` (min/max per bucket,
        so peaks survive) — for summaries over long windows."""
        t, v = self.read(name, t0, t1)
        n = len(t)
        if n <= max_points * 2 or max_points < 1:
            return t, v
        f = max(2, n // max_points)
        m = (n // f) * f
        tb, vb = t[:m].reshape(-1, f), v[:m].reshape(-1, f)
        rows = np.arange(tb.shape[0])
        lo, hi = np.argmin(vb, axis=1), np.argmax(vb, axis=1)
        first = np.minimum(lo, hi)
        second = np.maximum(lo, hi)
        ts = np.column_stack([tb[rows, first], tb[rows, second]]).ravel()
        vs = np.column_stack([vb[rows, first], vb[rows, second]]).ravel()
        if m < n:
            ts, vs = np.concatenate([ts, t[m:]]), np.concatenate([vs, v[m:]])
        return ts, vs

    def value_at(self, name: str, t: float) -> "tuple | None":
        """The last ok sample of ``name`` at or before ``t`` as ``(t, v)``, or None."""
        h = self._handle(name)
        t = float(t)
        ivs = sorted((iv for iv in (self._s.coverage(h.key) or []) if iv[0] <= t),
                     key=lambda iv: iv[0], reverse=True)
        for a, b in ivs:
            # Both edges of the read are widened by a second and the result masked
            # to <= t: a trigger tag placed exactly on the first stored sample puts t
            # on the coverage edge, and the resolver partitions a window that ENDS on
            # a coverage edge as a gap (no segment midpoint falls inside the
            # interval), so a read [lo, t] returns nothing while [lo, t + 1] finds it.
            a = float(a) - 1.0
            hi = min(float(b), t)
            span = 60.0
            while True:
                lo = max(a, hi - span)
                ts, vs = self._raw(h, lo, hi + 1.0)
                keep = ts <= t
                if keep.any():
                    i = int(np.nonzero(keep)[0][-1])
                    return float(ts[i]), float(vs[i])
                if lo <= a:
                    break
                hi, span = lo, span * 8
        return None

    def _deadline(self, after: float, timeout: "float | None") -> "float | None":
        deadline = None if timeout is None else after + float(timeout)
        cap = self._window_end
        if cap is not None and cap >= after:
            deadline = cap if deadline is None else min(deadline, cap)
        return deadline

    def wait_until(self, name: str, pred: Callable, after: "float | None" = None,
                   timeout: "float | None" = None, poll_s: float = 1.0) -> tuple:
        """The first sample of ``name`` after ``after`` (default: the event time) for
        which ``pred(value)`` is true, as ``(t, v)``. The deadline is ``after +
        timeout`` in data time, capped at the run window's end. Raises Timeout or
        Cancelled."""
        h = self._handle(name)
        after = float(self.event.t if after is None else after)
        deadline = self._deadline(after, timeout)
        cursor, seen_at_cursor = after, 0
        while True:
            self.check()
            now = float(self._s.now())
            hi = min(now, cursor + READ_CHUNK_S)
            ts, vs = self._raw(h, cursor, hi) if hi >= cursor else ((), ())
            skip = seen_at_cursor
            for tt, vv in zip(ts, vs, strict=True):
                tt = float(tt)
                if tt < cursor:
                    continue
                if tt == cursor:
                    if skip > 0:
                        skip -= 1
                        continue
                    seen_at_cursor += 1
                else:
                    cursor, seen_at_cursor, skip = tt, 1, 0
                if deadline is not None and tt > deadline:
                    raise Timeout(f"{name}: condition not reached by the deadline",
                                  what=name, after=after, deadline=deadline,
                                  timeout=timeout)
                if pred(float(vv)):
                    self._seen(tt)
                    return tt, float(vv)
            if hi < now:                          # history left to read: move on
                if deadline is not None and hi > deadline:
                    # the chunk covered everything up to the deadline and nothing
                    # matched: a re-run of an old event must not walk the rest of
                    # the store to the present (a year of empty reads) before
                    # saying so
                    raise Timeout(f"{name}: condition not reached by the deadline",
                                  what=name, after=after, deadline=deadline,
                                  timeout=timeout)
                if cursor < hi:                   # nothing at hi itself, or it was read
                    cursor, seen_at_cursor = hi, 0
                continue
            if deadline is not None and now >= deadline + LATE_S:
                raise Timeout(f"{name}: condition not reached within the window",
                              what=name, after=after, deadline=deadline, timeout=timeout)
            self._sleep(poll_s)

    # -- tags --------------------------------------------------------------------
    def tags(self, kind: "str | None" = None, t0: "float | None" = None,
             t1: "float | None" = None) -> list:
        """Copies of the tags of ``kind`` (all for None) in ``[t0, t1]``, by time."""
        if self._tag_source is None:
            return []
        return list(self._tag_source(kind, t0, t1))

    def wait_for_tag(self, kind: str, after: "float | None" = None,
                     timeout: "float | None" = None, poll_s: float = 1.0):
        """The first tag of ``kind`` strictly after ``after`` (default: the event
        time), waiting in data time like ``wait_until``. Raises Timeout/Cancelled."""
        after = float(self.event.t if after is None else after)
        deadline = self._deadline(after, timeout)
        own = getattr(self.event, "id", None)
        while True:
            self.check()
            hits = [m for m in self.tags(kind, None, None)
                    if float(m.t) > after and m.id != own and not getattr(m, "deleted", False)]
            hits.sort(key=lambda m: m.t)
            if hits:
                if deadline is not None and float(hits[0].t) > deadline:
                    raise Timeout(f"no {kind!r} tag by the deadline", what=kind, after=after,
                                  deadline=deadline, timeout=timeout)
                self._seen(float(hits[0].t))
                return hits[0]
            now = float(self._s.now())
            if deadline is not None and now >= deadline + LATE_S:
                raise Timeout(f"no {kind!r} tag within the window", what=kind, after=after,
                              deadline=deadline, timeout=timeout)
            self._sleep(poll_s)

    def _seen(self, t: float) -> None:
        if self._horizon is None or t > self._horizon:
            self._horizon = float(t)

    def _default_t1(self) -> float:
        """``ctx.plot``'s end when none is given, in DATA time so a re-run months
        later draws the same chart: the event's end, else the latest time a wait
        returned, else the run window's end. Never the wall clock."""
        te = getattr(self.event, "t_end", None)
        for t in (te, self._horizon, self._window_end):
            if t is not None and float(t) > float(self.event.t):
                return float(t)
        raise ProcedureError("ctx.plot needs t1 here: the event is a point in time and "
                             "the run has no window end (pass t1, e.g. the time "
                             "wait_until returned)")

    def _trigger_tag(self):
        ev = self.event
        while isinstance(ev, PredicateEvent):
            ev = ev.source
        return ev.tag if isinstance(ev, TagEvent) else None

    def result_refs(self) -> list:
        """Refs for a result tag: the trigger tag's ``sample:`` refs (else the sample
        whose span covers the event time), then this instance's ``procedure:`` ref."""
        refs: list = []
        trig = self._trigger_tag()
        if trig is not None:
            refs += [r for r in tag_refs(trig)
                     if r.partition(":")[0] not in (REF_PROCEDURE, REF_PROJECT)]
        if not any(r.startswith(REF_SAMPLE + ":") for r in refs):
            t = float(self.event.t)
            cover = [m for m in self.tags("sample", None, None)
                     if float(m.t) <= t and (getattr(m, "t_end", None) is None
                                             or t <= float(m.t_end))]
            cover.sort(key=lambda m: m.t)
            if cover:
                refs += [f"{REF_SAMPLE}:{s}" for s in refs_of(cover[-1], REF_SAMPLE)]
        own = f"{REF_PROCEDURE}:{self.instance.id}"
        if own not in refs:
            refs.append(own)
        return refs

    def tag_id(self, key=None) -> str:
        """The deterministic id ``ctx.tag`` would use for ``key`` (no call counted)."""
        k = key if key is not None else self._calls
        return uuid.uuid5(NAMESPACE, f"{self.instance.id}:{self.event.id}:{k}").hex

    def tag(self, t: float, label: str, kind: str = "result", comment: str = "",
            severity: str = "info", t_end: "float | None" = None,
            payload: "dict | None" = None, key=None) -> str:
        """Upsert a result tag with a deterministic id ``uuid5(instance:event:key)``
        (``key`` defaults to this call's index in the run), so a re-run updates its
        tags instead of adding new ones. Returns the id."""
        self.check()
        if key is None:
            key = self._calls
            self._calls += 1
        tid = uuid.uuid5(NAMESPACE, f"{self.instance.id}:{self.event.id}:{key}").hex
        sev = SEVERITY_ALIASES.get(str(severity), str(severity))
        if sev not in SEVERITIES:
            sev = "info"
        if sev in ("warn", "error", "critical"):
            self.warned = True
        spec = {"id": tid, "kind": str(kind), "label": str(label), "comment": str(comment),
                "severity": sev, "t": float(t),
                "t_end": None if t_end is None else float(t_end),
                "payload": {str(k): _stringify(v) for k, v in (payload or {}).items()},
                "origin_kind": "procedure", "origin_id": self.instance.id,
                "projects": [self.project.id] if self.project.id else [],
                "refs": self.result_refs()}
        out = self._s.upsert_tag(spec) or tid
        self.outputs["tags"].append(out)
        return out

    # -- assets ------------------------------------------------------------------
    def _asset(self, abs_path: str) -> AssetPath:
        rel = os.path.relpath(abs_path, self.project.path).replace(os.sep, "/")
        if rel not in self.outputs["files"]:
            self.outputs["files"].append(rel)
        return AssetPath(rel, abs_path)

    def save(self, name: str, data) -> AssetPath:
        """Write ``data`` (bytes or text) as ``name`` in the run's asset folder
        (overwritten on a re-run); returns its project-relative path."""
        self.check()
        if not name or os.path.basename(name) != name or name.startswith(".") \
                or "\\" in name or "/" in name:
            raise ProcedureError(f"asset name {name!r} must be a plain file name")
        path = os.path.join(self.run_dir, name)
        atomic_write(path, data)
        return self._asset(path)

    def plot(self, sinks=None, t0: "float | None" = None, t1: "float | None" = None,
             title: "str | None" = None, name: str = "plot", log_y: "bool | None" = None,
             hlines=(), marks=(), *, panel: "str | None" = None) -> AssetPath:
        """Render a chart of ``sinks`` over ``[t0, t1]`` (or the dashboard chart
        ``panel``) to ``<run_dir>/<name>.png`` through the app's renderer; returns
        its project-relative path. Sinks of different dimensions raise. ``t0``
        defaults to the event time, ``t1`` to the event's end, else the latest
        time a ``wait_until``/``wait_for_tag`` returned, else the run window's end
        (data time, so a re-run draws the same chart; a point event with none of
        these raises)."""
        self.check()
        if t0 is None:
            t0 = float(self.event.t)
        if t1 is None:
            t1 = self._default_t1()
        keys: list = []
        names: list = []
        unit_list: list = []
        if panel is None:
            if sinks is None:
                sinks = [n for n, h in self._sinks.items() if h.routed]
            elif isinstance(sinks, str):
                sinks = [sinks]
            for s in sinks:
                h = self._handle(s)
                keys.append(h.key)
                names.append(f"{self.instance.name} · {h.label}")
                unit_list.append(h.unit or h.source_unit)
            real = [u for u in unit_list if u]
            for u in real[1:]:
                if not _units.compatible(real[0], u):
                    raise ProcedureError(f"one chart owns one dimension: {real[0]!r} and "
                                         f"{u!r} do not mix")
        if not name or os.path.basename(name) != name or name.startswith("."):
            raise ProcedureError(f"plot name {name!r} must be a plain file name")
        dest = os.path.join(self.run_dir, f"{name}.png")
        os.makedirs(self.run_dir, exist_ok=True)
        job = PlotJob(keys=tuple(keys), names=tuple(names), units=tuple(unit_list),
                      t0=float(t0), t1=float(t1), title=title, log_y=log_y,
                      hlines=tuple(float(x) for x in hlines),
                      marks=tuple(float(x) for x in marks), dest_path=dest, panel=panel,
                      project_path=self.project.path, cancel=self._cancel)
        written = self._s.render_plot(job) or dest
        if not os.path.isabs(written):
            written = os.path.join(self.project.path, written)
        return self._asset(written)

    # -- report ------------------------------------------------------------------
    def _event_vars(self) -> dict:
        ev = self.event
        d: dict = {"id": ev.id, "t": float(ev.t), "t_end": getattr(ev, "t_end", None),
                   "type": type(ev).__name__}
        src = ev.source if isinstance(ev, PredicateEvent) else ev
        if isinstance(src, TagEvent):
            d.update(kind=getattr(src.tag, "kind", ""), label=getattr(src.tag, "label", ""),
                     comment=getattr(src.tag, "comment", ""), tag=src.tag)
        elif isinstance(src, ThresholdEvent):
            d.update(sink=src.sink, value=src.value)
        elif isinstance(ev, SpanEvent):
            d.update(t0=ev.t0, t1=ev.t1)
        return d

    def template_values(self, values: dict, doc_dir: str) -> dict:
        """The variables a report template sees: the kwargs (asset paths made
        relative to ``doc_dir``) over ``procedure``, ``instance``, ``event``,
        ``project``, ``params`` and ``ok`` (True unless given)."""
        out: dict = {
            "procedure": {"id": self.instance.template, "title": self._title},
            "instance": {"id": self.instance.id, "name": self.instance.name,
                         "template": self.instance.template},
            "event": self._event_vars(),
            "project": {"id": self.project.id, "name": self.project.name,
                        "path": self.project.path, "span": self.project.span},
            "params": dict(self.params),
            "ok": True,
        }
        for k, v in values.items():
            out[k] = _doc_relative(v, doc_dir)
        return out

    def report(self, template: "str | None" = None, text: "str | None" = None,
               heading: "str | None" = None, doc: "str | None" = None, *,
               anchor: "str | None" = None, **values) -> str:
        """Render the report snippet (``text`` as an inline template, else the
        template ``template``, else the procedure's own ``<stem>.md``) and upsert it
        as this run's managed block under ``heading`` of ``doc`` (the instance's
        settings by default). Returns the rendered snippet."""
        self.check()
        doc_rel = doc or self._doc or "README.md"
        doc_path = contained(self.project.path, doc_rel)
        if doc_path is None:
            raise ProcedureError(f"doc {doc_rel!r} is not inside the project")
        vals = self.template_values(values, os.path.dirname(doc_path))
        if text is not None:
            snippet = templates.render_string(text, vals)
        else:
            name = template or os.path.splitext(os.path.basename(self._template_path))[0]
            snippet = templates.render(name, vals, project_dir=self.project.path)
        head = heading or self._heading or self.instance.name
        bid = block_id_for(self.instance.id, self.event.id)

        def mutate(current: str):
            return docsection.upsert_block(current, head, bid, snippet, anchor=anchor)

        outcome = self._s.write_doc(doc_path, mutate)
        rec = {"block_id": bid, "doc": os.path.relpath(doc_path, self.project.path)
               .replace(os.sep, "/"), "heading": head, "anchor": anchor,
               "action": getattr(outcome, "action", outcome if isinstance(outcome, str)
                                 else NOT_PLACED),
               "multiple": bool(getattr(outcome, "multiple", False)),
               "reason": str(getattr(outcome, "reason", "") or ""), "body": snippet}
        self.outputs["blocks"].append(rec)
        return snippet

    # -- card --------------------------------------------------------------------
    def log(self, msg: str) -> None:
        self.logs.append(str(msg))
        self._s.log("info", f"{self.instance.name}: {msg}")

    def status(self, msg: str) -> None:
        """Show ``msg`` on the instance's card while the run lasts."""
        if self._status_cb is not None:
            self._status_cb(str(msg))


def _stringify(v: Any) -> str:
    if isinstance(v, float):
        return repr(v) if math.isfinite(v) else str(v)
    return str(v)


def _doc_relative(v, doc_dir: str):
    if isinstance(v, AssetPath) and v.abs_path:
        return os.path.relpath(v.abs_path, doc_dir).replace(os.sep, "/")
    if isinstance(v, (list, tuple)):
        return type(v)(_doc_relative(x, doc_dir) for x in v)
    return v
