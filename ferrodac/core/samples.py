"""Samples — physical samples, their lineage, and when each was mounted (DESIGN §18.2).

A **Sample** is a lab-wide record (a wafer, a die, a chip in a cryostat) with a stable
uuid-hex id, a name, a description, free key/value ``fields`` and ``parents`` (the
ids it came from: the lineage DAG). Samples mirror **Tags**, not Projects: a flat
table merged last-write-wins on ``version`` (``recordkind.accepts``) with durable
tombstones, auto-published to the hub with tombstones on connect, persisted in
``<data root>/samples.json`` through ``recordkind.DurableJson``.

Data is pinned to a sample by a ``sample:<id>`` ref on tags, never by re-keying the
store. **Membership is a time span**: choosing sample X as the current sample opens
a region tag of kind ``sample`` carrying ``sample:X`` (and closes the previous one);
:func:`current_sample_at` answers "which sample was mounted at t" from those spans,
which is what ``MarkerModel.stamp_membership`` stamps new tags with. The current
sample is per machine: a span tag carries its machine's ``origin_id`` and the
span helpers take an ``origin`` so one setup's chooser never closes another's
span. Deleting a
sample never rewrites the tags that reference it: :meth:`SampleStore.name_of` shows
such a ref as "(deleted sample)".

Qt-free; the store notifies plain callbacks (``add_listener``). One owner thread
(the GUI thread) mutates it.
"""

from __future__ import annotations

import logging
import os
import uuid as _uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from .errors import report
from .recordkind import DurableJson, LoadStatus, accepts_record
from .tag import REF_SAMPLE, SAMPLE_KIND, make_ref, parse_ref

log = logging.getLogger("ferrodac.samples")

SAMPLES_FILE = "samples.json"
DELETED_NAME = "(deleted sample)"
UNKNOWN_NAME = "(unknown sample)"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_sample_id() -> str:
    return _uuid.uuid4().hex


def samples_path(data_root: str) -> str:
    """Where a machine keeps its sample catalog: ``<data root>/samples.json``."""
    return os.path.join(data_root, SAMPLES_FILE)


@dataclass
class Sample:
    """One physical sample. See the module docstring."""
    id: str                                       # uuid hex
    name: str = ""
    description: str = ""
    parents: list = field(default_factory=list)   # lineage: the ids it came from
    fields: dict = field(default_factory=dict)    # free key/value (str -> str)
    created: str = ""                             # ISO-8601 UTC
    modified: str = ""                            # ISO-8601 UTC
    origin_id: str = ""                           # who created/last edited it
    version: int = 1                              # LWW: higher wins on merge by id
    deleted: bool = False                         # tombstone


def sample_to_dict(s: Sample) -> dict:
    return {"id": s.id, "name": s.name, "description": s.description,
            "parents": list(s.parents), "fields": dict(s.fields),
            "created": s.created, "modified": s.modified, "origin_id": s.origin_id,
            "version": s.version, "deleted": s.deleted}


def sample_from_dict(d: dict) -> "Sample | None":
    """A dict as written by :func:`sample_to_dict` (missing keys default). None
    without an id; raises ValueError/TypeError on a field of the wrong shape."""
    sid = d.get("id")
    if not sid:
        return None
    if not isinstance(sid, str):
        raise ValueError(f"sample id must be a string, not {type(sid).__name__}")
    parents = d.get("parents") or []
    fields = d.get("fields") or {}
    if not isinstance(parents, list) or not isinstance(fields, dict):
        raise ValueError("sample parents must be a list and fields a mapping")
    return Sample(
        sid, str(d.get("name") or ""), str(d.get("description") or ""),
        [str(p) for p in parents], {str(k): str(v) for k, v in fields.items()},
        str(d.get("created") or ""), str(d.get("modified") or ""),
        str(d.get("origin_id") or ""), int(d.get("version", 1)),
        bool(d.get("deleted", False)))


def _copy(s: Sample) -> Sample:
    return Sample(s.id, s.name, s.description, list(s.parents), dict(s.fields),
                  s.created, s.modified, s.origin_id, s.version, s.deleted)


class SampleStore:
    """The sample catalog: id-keyed, LWW by version, tombstoned, persisted.

    Listeners (``add_listener(fn)``) are called as ``fn(sample, local)`` after
    every change: ``local`` True for an edit made here (the hub glue publishes
    it), False for a peer's record merged by :meth:`upsert` (never re-published).
    Records handed out are the stored objects: treat them as read-only and change
    them through the store."""

    def __init__(self, path: "str | None" = None, *, origin_id: str = "",
                 on_save_error=None):
        self.path = path
        self.origin_id = origin_id                # stamped on local edits
        self._samples: dict[str, Sample] = {}
        self._unparsed: list = []                 # entries load() could not read
        self._listeners: list = []
        # on_save_error(path) is called inside the except block of a failed save
        # (the app shows it in the status bar, like a failed tags.json save)
        self._file = (DurableJson(path, label="Sample catalog", noun="sample",
                                  on_save_error=on_save_error)
                      if path else None)

    # -- listeners ---------------------------------------------------------------
    def add_listener(self, fn: "Callable[[Sample, bool], None]") -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def _notify(self, s: Sample, local: bool) -> None:
        for fn in list(self._listeners):
            try:
                fn(s, local)
            except Exception:                     # noqa: BLE001 — one bad observer
                report(log, "sample listener", key=s.id)   # never breaks the store

    # -- merge ---------------------------------------------------------------------
    def upsert(self, s: Sample) -> bool:
        """Merge a peer's sample (``recordkind.accepts``). Returns True if it
        changed our state; listeners get ``local=False``."""
        if not accepts_record(self._samples.get(s.id), s):
            return False                          # stale, or a same-version re-send
        self._samples[s.id] = s
        self._notify(s, False)
        return True

    def upsert_local(self, s: Sample) -> bool:
        """Store a sample edited HERE: the same acceptance rule as :meth:`upsert`,
        then version +1, ``modified`` = now (``created`` too when empty) and
        ``origin_id``; listeners get ``local=True`` so the hub glue publishes it."""
        if not accepts_record(self._samples.get(s.id), s):
            return False
        self._store_local(s)
        return True

    def _store_local(self, s: Sample) -> None:
        """Commit a local write: version +1, timestamps, origin, notify."""
        s.version += 1
        s.modified = _now()
        s.created = s.created or s.modified
        s.origin_id = self.origin_id or s.origin_id
        self._samples[s.id] = s
        self._notify(s, True)

    def create(self, name: str, description: str = "", parents: Iterable = (),
               fields: "dict | None" = None, sid: "str | None" = None) -> Sample:
        """A new local sample (version 1). Parents must exist (live or deleted)."""
        s = Sample(sid or new_sample_id(), name, description, [], dict(fields or {}),
                   version=0)
        if not self.upsert_local(s):
            raise ValueError(f"sample {s.id} already exists")
        parents = list(parents)
        if parents:
            self.set_parents(s.id, parents)
        return self._samples[s.id]

    def update(self, sid: str, **changes: Any) -> "Sample | None":
        """Edit a live sample's name/description/fields/parents (a local write).
        Parents go through :meth:`set_parents` (the cycle check). None if there is
        no live sample ``sid``."""
        cur = self.get(sid)
        if cur is None:
            return None
        if "parents" in changes:
            self.set_parents(sid, changes.pop("parents"))
            cur = self._samples[sid]
        if not changes:
            return cur
        bad = set(changes) - {"name", "description", "fields"}
        if bad:
            raise ValueError(f"not editable: {sorted(bad)}")
        new = _copy(cur)
        for k, v in changes.items():
            setattr(new, k, {str(a): str(b) for a, b in dict(v).items()}
                    if k == "fields" else str(v))
        self._store_local(new)
        return new

    def remove(self, sid: str) -> bool:
        """Tombstone a live sample (version +1) so the delete propagates. Tags
        that reference it are left alone; they show "(deleted sample)"."""
        cur = self.get(sid)
        if cur is None:
            return False
        tomb = _copy(cur)
        tomb.deleted = True
        self._store_local(tomb)
        return True

    # -- lineage -------------------------------------------------------------------
    def set_parents(self, sid: str, parents: Iterable) -> Sample:
        """Replace a live sample's parents (a local write). Raises ValueError for
        an unknown sample, an unknown parent, itself as a parent, or a set that
        would close a cycle in the lineage."""
        cur = self.get(sid)
        if cur is None:
            raise ValueError(f"no sample {sid}")
        ps: list = []
        for p in parents:
            p = str(p)
            if p not in ps:
                ps.append(p)
        unknown = [p for p in ps if p not in self._samples]
        if unknown:
            raise ValueError(f"unknown parent sample(s): {unknown}")
        if self.would_cycle(sid, ps):
            raise ValueError("those parents would make the lineage circular")
        new = _copy(cur)
        new.parents = ps
        self._store_local(new)
        return new

    def would_cycle(self, sid: str, parents: Iterable) -> bool:
        """Whether giving ``sid`` these ``parents`` closes a cycle: one of them is
        ``sid`` itself or descends from it."""
        ps = set(parents)
        return sid in ps or bool(ps & set(self.descendants(sid)))

    def ancestors(self, sid: str) -> list:
        """Every sample ``sid`` came from (parents, their parents, …), nearest
        first; cycle-safe (a cycle made by peers' edits ends the walk)."""
        return self._walk(sid, lambda x: self._parents_of(x))

    def descendants(self, sid: str) -> list:
        """Every sample that came from ``sid``, nearest first; cycle-safe."""
        children: dict = {}
        for s in self._samples.values():
            if not s.deleted:
                for p in s.parents:
                    children.setdefault(p, []).append(s.id)
        return self._walk(sid, lambda x: children.get(x, []))

    def _parents_of(self, sid: str) -> list:
        s = self._samples.get(sid)
        return list(s.parents) if s is not None else []

    @staticmethod
    def _walk(start: str, nxt: Callable[[str], list]) -> list:
        seen = {start}
        out: list = []
        frontier = [start]
        while frontier:
            step: list = []
            for x in frontier:
                for y in nxt(x):
                    if y not in seen:
                        seen.add(y)
                        out.append(y)
                        step.append(y)
            frontier = step
        return out

    # -- queries -------------------------------------------------------------------
    def get(self, sid: str) -> "Sample | None":
        """The live sample, or None (unknown or deleted)."""
        s = self._samples.get(sid)
        return None if s is None or s.deleted else s

    def raw(self, sid: str) -> "Sample | None":
        """The sample INCLUDING a tombstone (what the hub glue publishes)."""
        return self._samples.get(sid)

    def all(self) -> list:
        """Every live sample, oldest first."""
        return sorted((s for s in self._samples.values() if not s.deleted),
                      key=lambda s: (s.created, s.name, s.id))

    def visible(self) -> list:
        """Every live sample by name — what a list or chooser shows."""
        return sorted((s for s in self._samples.values() if not s.deleted),
                      key=lambda s: (s.name.casefold(), s.id))

    def name_of(self, sid: str) -> str:
        """A sample's name for display: "(deleted sample)" for a tombstone,
        "(unknown sample)" for an id this catalog has never seen."""
        s = self._samples.get(sid)
        if s is None:
            return UNKNOWN_NAME
        if s.deleted:
            return DELETED_NAME
        return s.name or s.id[:8]

    def snapshot(self) -> list:
        """Every sample, tombstones included — pushed to a hub on connect."""
        return list(self._samples.values())

    # -- persistence -----------------------------------------------------------------
    def load(self) -> LoadStatus:
        """Replace the catalog from ``path`` (DurableJson: a corrupt file is
        quarantined and restored from ``.bak``, a partial one copied aside, the
        unreadable entries kept for the next save). Listeners are not called."""
        if self._file is None:
            return LoadStatus("missing")
        value, status = self._file.load(self._parse)
        if value is not None:
            self._samples, self._unparsed = value
        if status.message:
            log.warning("%s", status.message)
        return status

    @staticmethod
    def _parse(raw: Any) -> "tuple[Any, int, list]":
        if not isinstance(raw, list):
            raise ValueError(f"sample catalog must be a list, not {type(raw).__name__}")
        fresh: dict[str, Sample] = {}
        bad: list = []
        for d in raw:
            try:
                s = sample_from_dict(d) if isinstance(d, dict) else None
            except (TypeError, ValueError, OverflowError):
                s = None
            if s is None:
                bad.append(d)
                continue
            cur = fresh.get(s.id)
            if cur is None or s.version >= cur.version:
                fresh[s.id] = s
        return (fresh, bad), len(fresh), bad

    def save(self) -> bool:
        """Write the catalog (tombstones and unreadable entries included)."""
        if self._file is None:
            return False
        data = [sample_to_dict(s) for s in
                sorted(self._samples.values(), key=lambda s: (s.created, s.id))]
        return self._file.save(data + list(self._unparsed))


# -- the current sample: "sample" region tags on the tag catalog ----------------------
def _markers_of(markers: Any) -> list:
    """The live tags of a MarkerModel (``.all()``) or of any iterable of tags."""
    allfn = getattr(markers, "all", None)
    items: Any = allfn() if callable(allfn) else markers
    return list(items)


def _sample_of(m) -> "str | None":
    for r in getattr(m, "refs", None) or ():
        dim, rid = parse_ref(r)
        if dim == REF_SAMPLE and rid:
            return rid
    return None


def _of_origin(m, origin: "str | None") -> bool:
    """Whether span tag ``m`` belongs to machine ``origin`` (None = any machine).
    A span with no origin_id (made before spans carried one) counts as this
    machine's, so a span opened by an older build still closes and still stamps."""
    if origin is None:
        return True
    mo = getattr(m, "origin_id", "") or ""
    return mo == origin or mo == ""


def sample_spans(markers, origin: "str | None" = None) -> list:
    """The live ``sample`` region tags that carry a sample ref, by start time.
    ``origin`` keeps only one machine's spans (see :func:`_of_origin`); None
    lists every machine's (the lab-wide record, for display and filtering)."""
    return sorted((m for m in _markers_of(markers)
                   if m.kind == SAMPLE_KIND and not m.deleted and _sample_of(m)
                   and _of_origin(m, origin)),
                  key=lambda m: m.t)


def current_span_at(markers, t: float, origin: "str | None" = None) -> Any:
    """The ``sample`` region tag of machine ``origin`` whose ``[t, t_end]`` covers
    ``t`` (an open end = still mounted), or None. Where spans overlap (a switch
    instant, or a span edited to overlap) the one that started LAST wins."""
    best = None
    for m in sample_spans(markers, origin):
        if m.t <= t and (m.t_end is None or t <= m.t_end):
            if best is None or m.t >= best.t:
                best = m
    return best


def current_sample_at(markers, t: float, origin: "str | None" = None) -> "str | None":
    """The sample mounted at ``t`` on machine ``origin``: the sample ref of
    :func:`current_span_at`. None when no span covers ``t``.

    The current sample is PER MACHINE (each setup mounts its own sample; the span
    tags sync through the hub as data): the app passes its own origin id
    (``ferrodac@<hostname>``, the SampleStore's ``origin_id``) so a peer's
    mounted sample never becomes this machine's, nor stamps its tags."""
    best = current_span_at(markers, t, origin)
    return _sample_of(best) if best is not None else None


def close_current(markers, t: float, origin: str = "") -> list:
    """Close every OPEN sample span of machine ``origin`` that started at or before
    ``t`` by setting its end to ``t`` (a local edit through ``markers.update``).
    Never touches another machine's span (with the default ``origin`` "" only
    spans without an origin qualify). Returns their ids."""
    closed = []
    for m in sample_spans(markers, origin):
        if m.t_end is None and m.t <= t:
            markers.update(m.id, t_end=float(t))
            closed.append(m.id)
    return closed


def open_current(markers, sample_id: str, t: float, *, name: str = "",
                 origin: str = "") -> str:
    """Make ``sample_id`` machine ``origin``'s current sample from ``t``: close its
    open span(s) (:func:`close_current`), then add an open region tag of kind
    ``sample``, labelled with the sample's ``name``, carrying ``sample:<id>`` and
    ``origin_id=origin``. Returns the new tag's id. ``markers`` is the
    MarkerModel (``add``/``update``/``all``)."""
    close_current(markers, t, origin)
    return markers.add(float(t), name or f"sample {sample_id[:8]}", kind=SAMPLE_KIND,
                       refs=[make_ref(REF_SAMPLE, sample_id)], origin_id=origin)
