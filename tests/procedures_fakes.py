"""In-memory ``Services`` for the procedures core tests (DESIGN §18.4).

``FakeServices`` implements ferrodac.procedures.services.Services over:

* ``series`` — synthetic data per source key, ``add(key, ts, vs, unit)``; a read
  only sees samples at or before the clock (``now()``), so a test can load a
  whole pump-down curve and let it "arrive" by advancing the clock;
* ``tags`` — a dict of Marker objects (with a ``refs`` attribute), filled by
  ``upsert_tag`` and ``put_tag``;
* real files for docs (``write_doc`` reads, mutates and writes the path, one
  writer at a time) and plots (``render_plot`` writes a tiny PNG and records the
  job);
* ``commits``, ``notified`` and ``logs`` lists for assertions.

``FakeClock`` is the controllable clock: ``clock()`` returns the time, ``advance``
and ``set`` move it. Pass the same clock to the runner.

Import with ``from procedures_fakes import ...`` (pytest puts tests/ on sys.path).
"""

from __future__ import annotations

import os
import threading
import time

import numpy as np

from ferrodac.core.tag import Marker

T0 = 1_700_000_000.0
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
       b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01"
       b"\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


class FakeClock:
    def __init__(self, t: float = T0):
        self._t = float(t)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._t

    def set(self, t: float) -> None:
        with self._lock:
            self._t = float(t)

    def advance(self, dt: float) -> None:
        with self._lock:
            self._t += float(dt)


def make_tag(tid: str, t: float, kind: str = "tag", *, label: str = "", t_end=None,
             origin_kind: str = "user", origin_id: str = "", refs=(), projects=(),
             deleted: bool = False) -> Marker:
    m = Marker(id=tid, t=float(t), kind=kind, label=label, t_end=t_end,
               origin_kind=origin_kind, origin_id=origin_id, projects=list(projects),
               deleted=deleted)
    m.refs = list(refs)                      # type: ignore[attr-defined]
    return m


class FakeServices:
    def __init__(self, clock: "FakeClock | None" = None):
        self.clock = clock or FakeClock()
        self.series: dict = {}
        self.units: dict = {}
        self.tags: dict = {}
        self.plots: list = []
        self.commits: list = []
        self.notified: list = []
        self.logs: list = []
        self.doc_writes: list = []
        self.problems: dict = {}               # key -> sentence appended on every read
        self.read_calls: list = []
        self.not_placed = False                # make write_doc report NOT_PLACED
        self._lock = threading.Lock()
        self._doc_lock = threading.Lock()

    # -- data ----------------------------------------------------------------
    def add(self, key: str, ts, vs, unit: str = "") -> None:
        ts = np.asarray(ts, dtype=float)
        vs = np.asarray(vs, dtype=float)
        order = np.argsort(ts, kind="stable")
        with self._lock:
            self.series[key] = (ts[order], vs[order])
            if unit:
                self.units[key] = unit

    def now(self) -> float:
        return self.clock()

    def read_raw(self, key, t0, t1, problems):
        self.read_calls.append((key, float(t0), float(t1)))
        if key in self.problems:
            problems.append(self.problems[key])
        with self._lock:
            ts, vs = self.series.get(key, (np.array([]), np.array([])))
        now = self.clock()
        m = (ts >= t0) & (ts <= t1) & (ts <= now)
        return ts[m], vs[m]

    def coverage(self, key):
        with self._lock:
            ts, _vs = self.series.get(key, (np.array([]), np.array([])))
        vis = ts[ts <= self.clock()]
        return [(float(vis[0]), float(vis[-1]))] if len(vis) else []

    def source_unit(self, key) -> str:
        return self.units.get(key, "")

    # -- tags ----------------------------------------------------------------
    def put_tag(self, m) -> None:
        with self._lock:
            self.tags[m.id] = m

    def upsert_tag(self, spec: dict) -> str:
        m = make_tag(spec["id"], spec["t"], spec.get("kind") or "tag",
                     label=spec.get("label") or "", t_end=spec.get("t_end"),
                     origin_kind=spec.get("origin_kind") or "user",
                     origin_id=spec.get("origin_id") or "", refs=spec.get("refs") or (),
                     projects=spec.get("projects") or ())
        m.comment = spec.get("comment") or ""
        m.severity = spec.get("severity") or "info"
        m.payload = dict(spec.get("payload") or {})
        m.local = bool(spec.get("local", False))        # type: ignore[attr-defined]
        with self._lock:
            old = self.tags.get(m.id)
            if old is not None:
                m.version = old.version + 1
            self.tags[m.id] = m
        return m.id

    def list_tags(self, kind, t0, t1):
        with self._lock:
            items = list(self.tags.values())
        out = [m for m in items if not m.deleted and (kind is None or m.kind == kind)
               and (t0 is None or m.t >= t0) and (t1 is None or m.t <= t1)]
        return sorted(out, key=lambda m: m.t)

    def results(self, kind: str = "result") -> list:
        return [m for m in self.list_tags(kind, None, None)]

    # -- GUI-side services ---------------------------------------------------
    def render_plot(self, job) -> str:
        os.makedirs(os.path.dirname(job.dest_path), exist_ok=True)
        with open(job.dest_path, "wb") as fh:
            fh.write(PNG)
        self.plots.append(job)
        return job.dest_path

    def write_doc(self, path, mutate):
        from ferrodac.procedures.services import NOT_PLACED
        with self._doc_lock:
            try:
                with open(path, encoding="utf-8", newline="") as fh:
                    text = fh.read()
            except FileNotFoundError:
                text = ""
            new, outcome = mutate(text)
            self.doc_writes.append((path, outcome))
            if self.not_placed:
                return NOT_PLACED
            if new != text:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new)
            return outcome

    def schedule_commit(self, project_path, message) -> None:
        self.commits.append((project_path, message))

    def notify(self, pid, state) -> None:
        self.notified.append((pid, state))

    def log(self, level, msg) -> None:
        self.logs.append((level, msg))


def wait_for(pred, timeout: float = 5.0, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


# Hooks for procedure files written by the tests: a procedure does
# ``import procedures_fakes as F`` and records its calls in ``F.CALLS`` or blocks on
# ``F.GATES[instance id]`` (a threading.Event) — the test owns both.
CALLS: list = []
GATES: dict = {}
