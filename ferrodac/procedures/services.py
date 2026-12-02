"""The services object: everything the Qt-free core needs from the app (DESIGN §18.4
"Execution": "the app adapts it through an injected services object").

The runner and the contexts call these from their OWN threads — the runner's
dispatcher thread and one daemon thread per run — never from the GUI thread. An
app implementation therefore bridges the GUI-owned ones (tag upsert, plot render,
doc write, commit scheduling) with ``GuiBridge.post_and_wait`` and may block; the
read ones (``read_raw``, ``coverage``, ``source_unit``) must be safe to call from a
worker thread (the resolver is, §21.3). A call made after the app shut down should
raise ``Cancelled``.

``tests/procedures_fakes.py`` holds ``FakeServices``, the in-memory implementation
the tests run against (synthetic series, a controllable clock, a dict of tags and
a dict of docs).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .docsection import NOT_PLACED as NOT_PLACED   # one constant, re-exported


@dataclass(frozen=True)
class PlotJob:
    """One chart to render off-screen (``ctx.plot``). Either ``keys`` (the run's
    captured source keys, one curve each, labelled ``names``, axis unit = the
    sinks' declared ``units``) or ``panel`` (an existing dashboard chart's id or
    title). ``dest_path`` is the absolute PNG path inside the run's asset folder;
    ``cancel`` is the run's cancel event, for the app's wait on the GUI FIFO."""
    keys: tuple
    names: tuple
    units: tuple
    t0: float
    t1: float
    title: "str | None"
    log_y: "bool | None"
    hlines: tuple
    marks: tuple
    dest_path: str
    panel: "str | None" = None
    project_path: str = ""
    cancel: "threading.Event | None" = field(default=None, compare=False)


class Services(Protocol):
    def now(self) -> float:
        """Wall-clock epoch seconds — where "the present" of the data is."""
        ...

    def read_raw(self, key: str, t0: float, t1: float, problems: list) -> tuple:
        """Full-resolution ok samples of ``key`` in ``[t0, t1]`` (inclusive), as two
        float arrays sorted by time: ``Resolver.read_raw(key, t0, t1, strict=True,
        problems=problems)``. Coverage that could not be fetched is appended to
        ``problems`` as a sentence."""
        ...

    def coverage(self, key: str) -> list:
        """``[(t0, t1)]`` intervals where ``key`` has data (``Resolver.coverage``)."""
        ...

    def source_unit(self, key: str) -> str:
        """The declared unit of the source ``key`` ("" when unknown). Reads convert
        from it to the sink's unit."""
        ...

    def upsert_tag(self, spec: dict) -> str:
        """Create or update the tag ``spec["id"]`` (keys: id, kind, label, comment,
        severity, t, t_end, payload, origin_kind, origin_id, projects, refs, and
        ``local`` for tags that must not be published). Returns the id."""
        ...

    def list_tags(self, kind: "str | None", t0: "float | None", t1: "float | None") -> list:
        """Copies of the live (not deleted) tags of ``kind`` (all kinds for None)
        whose time lies in ``[t0, t1]`` (open ends for None)."""
        ...

    def render_plot(self, job: PlotJob) -> str:
        """Render ``job`` to ``job.dest_path``; returns the written path (absolute,
        or relative to ``job.project_path``)."""
        ...

    def write_doc(self, path: str, mutate: Callable[[str], tuple]) -> Any:
        """Apply ``mutate(text) -> (new_text, outcome)`` to the doc at ``path`` (a
        missing doc reads as ""), with one writer per path; returns ``outcome``, or
        ``NOT_PLACED`` when the result could not be written or verified."""
        ...

    def schedule_commit(self, project_path: str, message: str) -> None:
        """Ask for a boundary commit of THAT project (not the active one)."""
        ...

    def notify(self, pid: str, state: Any) -> None:
        """The instance's card state changed (called from runner threads)."""
        ...

    def log(self, level: str, msg: str) -> None:
        ...
