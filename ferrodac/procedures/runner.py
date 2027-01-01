"""ProcedureRunner — arms instances, matches triggers, runs handlers (DESIGN §18.4
"Triggers", "Runs").

Threads, and who owns what:

* **The dispatcher thread** owns every piece of instance state. ``feed_tag``,
  ``feed_readings`` and the setters only post closures to its inbox, so the GUI
  thread never waits on a predicate and never shares a container with a worker.
  Predicates (``on_event``) and the threshold state machines run here.
* **One daemon thread per firing** runs the handler (one running per instance;
  later firings queue). It reads only its job's frozen snapshot (the spec copy:
  bindings, params, project id/path/span; the trigger tag copy), reports back by
  posting to the dispatcher, and blocks only on its own cancel event.
* **The caller's thread** for ``build_report`` / ``wait_run`` / ``wait_idle``,
  which wait on events; never call them from the dispatcher.

Per-machine state lives in ``<project>/procedures/local.json`` (``RunLog``):
``enabled`` per instance (so a cloned project arrives disabled) and the run log
keyed ``(instance, event id, event time, t_end)``. An automatic event runs once per
instance: it counts as run when the LATEST run for ``(instance, event id)`` has
its key and finished ``done``. A moved trigger tag therefore runs again (replacing
its block and updating its result tags, whose ids are deterministic), and moving
it back runs it once more; a failed, cancelled or interrupted run runs again on
the next firing and on Build report. A deleted trigger tag marks its runs
orphaned. ``Run again`` and targeted manual runs bypass the dedupe. A run
cancelled by disable, remove, a project switch or shutdown is ``interrupted``; at
load every ``started`` entry becomes ``interrupted`` too.
"""

from __future__ import annotations

import enum
import json
import logging
import math
import os
import queue
import shutil
import threading
import time
import traceback
import uuid
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Callable, TypeVar

import numpy as np

from ..core import units as _units
from ..core.recordkind import DurableJson
from . import docsection
from ._files import atomic_write, bundle_stamp
from .context import NAMESPACE, Context, InstanceRef, ProjectRef, SinkHandle
from .contract import (Cancelled, EventTrigger, LoadedProcedure, ProcedureError,
                       ProcedureLoadError, ProcedureMeta, RecordingTrigger, SpanTrigger,
                       TagTrigger, ThresholdTrigger, Timeout, is_trusted, load_metadata,
                       load_module)
from .events import (PredicateEvent, ReadingEvent, SpanEvent, TagEvent, ThresholdEvent,
                     event_from_dict, event_to_dict)
from .services import NOT_PLACED
from .templates import duration
from .triggers import (REF_PROCEDURE, EdgeDetector, PredicateView, ThresholdDetector,
                       dedupe_key, in_project, in_window, is_own, resolve_window,
                       tag_fires, tag_matches, targets, window_closed)

log = logging.getLogger("ferrodac.procedures")
_T = TypeVar("_T")

PREDICATE_BUDGET_S = 0.05      # a predicate slower than this counts as a stall
PREDICATE_STRIKES = 3          # consecutive failures/stalls before the instance stops
SKIPPED_KEEP = 200             # skipped-while-inactive events remembered per instance
LOCAL_FILE = "local.json"


class Status(enum.StrEnum):
    """The card's trigger-state light (§18.4 "The UI")."""
    PAUSED = "paused"              # durable store disabled — nothing arms
    DISABLED = "disabled"
    UNTRUSTED = "untrusted"        # the file changed / was never trusted here
    LOAD_ERROR = "load_error"
    UNROUTED = "unrouted"
    ARMED = "armed"
    RUNNING = "running"
    QUEUED = "queued"
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"
    INTERRUPTED = "interrupted"
    OUTSIDE_WINDOW = "outside_window"


@dataclass(frozen=True)
class InstanceSpec:
    """One procedure instance as the app knows it (``instances.json`` + the project).
    ``params`` holds per-instance overrides ``{name: value}``; ``watch`` is
    ``"campaign" | "live" | {"t0", "t1"}``; ``bindings`` maps sink → source key."""
    id: str
    name: str
    template_path: str
    template_id: str = ""
    params: dict = field(default_factory=dict)
    watch: Any = "campaign"
    heading: str = ""
    doc: str = ""
    bindings: dict = field(default_factory=dict)
    project_id: str = ""
    project_path: str = ""
    project_span: "tuple | None" = None
    project_name: str = ""


@dataclass
class InstanceState:
    id: str
    name: str
    status: str
    status_text: str = ""
    enabled: bool = False
    routed: int = 0                 # required sinks with a binding
    required: int = 0
    sinks: list = field(default_factory=list)     # [{name,label,unit,required,key,routed}]
    last_result: "dict | None" = None             # {result, status, t, ended, event_id, message}
    running: bool = False
    queued: int = 0
    skipped: int = 0
    skipped_events: list = field(default_factory=list)   # [event dict + run_key]
    orphaned: list = field(default_factory=list)         # event ids of orphaned runs
    edited_blocks: list = field(default_factory=list)    # block ids kept as hand-edited
    multiple_headings: bool = False
    error: str = ""                                      # load error / last traceback
    disabled_reason: str = ""
    window: tuple = (-math.inf, None)
    template_path: str = ""
    template_id: str = ""
    manual_kinds: list = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["status"] = str(self.status)
        return d


@dataclass
class RunOutcome:
    instance_id: str
    name: str
    run_id: str
    run_key: str
    event_id: str
    event_t: float
    status: str                     # done | failed | cancelled | interrupted | skipped
    #                                 (Build report also: busy | timeout | incomplete)
    result: "str | None" = None     # ok | warning | error
    block: "str | None" = None      # the last block's action (docsection outcomes, not_placed)
    blocks: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    files: list = field(default_factory=list)
    error: str = ""
    problems: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
#  The per-machine run log
# --------------------------------------------------------------------------- #
class RunLog:
    """``<project>/procedures/local.json``: ``{"enabled": {pid: bool}, "enabled_at":
    {pid: t}, "runs": {run_key: {instance, status, started, ended, event, outputs,
    error, result, orphaned}}, "errors": {pid: {"gen": n, "open": bool}}}``.
    Written atomically under a lock after every change.

    Like ``DurableJson``, it never overwrites a file it could not read: an
    unreadable or wrongly shaped file is moved aside (``.corrupt-<stamp>``,
    collision-proof) before a fresh log starts, a document with a wrongly shaped
    section is copied aside (``.partial-<stamp>``) before that section is replaced,
    and when the aside fails too (a Windows sharing violation, a permission error)
    saving is blocked for the session (``save_blocked``) so the enable switches
    and the run history on disk survive."""

    def __init__(self, project_path: str):
        self.path = os.path.join(project_path, "procedures", LOCAL_FILE)
        self.save_blocked = False
        self._save_warned = False
        self._lock = threading.Lock()
        self._data: dict = {"enabled": {}, "enabled_at": {}, "runs": {}, "errors": {}}
        self._latest: dict = {}            # (instance, event id) -> newest run key
        self._load()
        self._index()

    def _index(self) -> None:
        best: dict = {}
        for k, r in self._data["runs"].items():
            if not isinstance(r, dict):
                continue
            ident = (r.get("instance"), (r.get("event") or {}).get("id"))
            started = float(r.get("started") or 0.0)
            if ident not in best or started >= best[ident][0]:
                best[ident] = (started, k)
        self._latest = {ident: k for ident, (_t, k) in best.items()}

    def _set_aside(self, kind: str, *, move: bool) -> None:
        """Move (``move``) or copy the file to a collision-proof ``.<kind>-<stamp>``
        sibling; when that fails, block saving so the original is never
        overwritten."""
        aside = DurableJson.aside_path(self.path, kind)
        try:
            if move:
                os.replace(self.path, aside)
            else:
                shutil.copy2(self.path, aside)
        except OSError:
            self.save_blocked = True
            log.warning("procedures: could not set the run log %s aside; it is not "
                        "written this session so nothing in it is lost", self.path,
                        exc_info=True)
            return
        log.warning("procedures: the run log %s was kept as %s", self.path,
                    os.path.basename(aside))

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("procedures: unreadable run log %s; starting a new one",
                        self.path, exc_info=True)
            self._set_aside("corrupt", move=True)
            return
        if not isinstance(data, dict):
            log.warning("procedures: run log %s is not an object; starting a new one",
                        self.path)
            self._set_aside("corrupt", move=True)
            return
        if any(k in data and not isinstance(data[k], dict) for k in self._data):
            log.warning("procedures: run log %s has a malformed section", self.path)
            self._set_aside("partial", move=False)
        for k in self._data:
            if isinstance(data.get(k), dict):
                self._data[k] = data[k]
        changed = False
        for rec in self._data["runs"].values():
            if isinstance(rec, dict) and rec.get("status") == "started":
                rec["status"] = "interrupted"
                rec["result"] = "interrupted"
                changed = True
        if changed:
            self._save()

    def _save(self) -> None:
        if self.save_blocked:
            if not self._save_warned:
                self._save_warned = True
                log.warning("procedures: not writing %s (it could not be read nor set "
                            "aside)", self.path)
            return
        try:
            atomic_write(self.path, json.dumps(self._data, indent=1, sort_keys=True,
                                               default=str) + "\n")
        except OSError:
            log.warning("procedures: could not write the run log %s", self.path,
                        exc_info=True)

    def enabled(self, pid: str) -> bool:
        with self._lock:
            return bool(self._data["enabled"].get(pid, False))

    def enabled_at(self, pid: str) -> "float | None":
        with self._lock:
            v = self._data["enabled_at"].get(pid)
            return float(v) if v is not None else None

    def set_enabled(self, pid: str, flag: bool, t: float) -> None:
        with self._lock:
            self._data["enabled"][pid] = bool(flag)
            if flag:
                self._data["enabled_at"][pid] = float(t)
            self._save()

    def switched_on(self, pids: list, off: bool = False) -> list:
        """Those of ``pids`` that are switched on; ``off``: and are not any more."""
        with self._lock:
            on = [pid for pid in pids if self._data["enabled"].get(pid)]
            if on and off:
                self._data["enabled"].update(dict.fromkeys(on, False))
                self._save()
            return on

    def has(self, key: str) -> bool:
        with self._lock:
            return key in self._data["runs"]

    def latest_key(self, pid: str, event_id: str) -> "str | None":
        """The key of the newest run of ``event_id`` by ``pid`` (None: never run)."""
        with self._lock:
            return self._latest.get((pid, event_id))

    def has_completed(self, pid: str, event_id: str, key: str) -> bool:
        """The dedupe test: the newest run of ``(pid, event_id)`` is ``key`` and it
        finished ``done``. A moved-back tag (an older key) and a failed, cancelled
        or interrupted run are not completed, so they run again."""
        with self._lock:
            if self._latest.get((pid, event_id)) != key:
                return False
            rec = self._data["runs"].get(key)
            return isinstance(rec, dict) and rec.get("status") == "done"

    def get(self, key: str) -> "dict | None":
        with self._lock:
            rec = self._data["runs"].get(key)
            return dict(rec) if isinstance(rec, dict) else None

    def start(self, key: str, rec: dict) -> None:
        with self._lock:
            self._data["runs"][key] = dict(rec)
            self._latest[(rec.get("instance"), (rec.get("event") or {}).get("id"))] = key
            self._save()

    def finish(self, key: str, **fields) -> None:
        with self._lock:
            rec = self._data["runs"].setdefault(key, {})
            rec.update(fields)
            self._save()

    def entries(self, pid: "str | None" = None) -> list:
        """``[(run_key, record)]`` for ``pid`` (all instances for None), oldest first."""
        with self._lock:
            items = [(k, dict(r)) for k, r in self._data["runs"].items()
                     if isinstance(r, dict) and (pid is None or r.get("instance") == pid)]
        items.sort(key=lambda kr: kr[1].get("started") or 0)
        return items

    def mark_orphaned(self, event_id: str) -> list:
        """Flag the runs triggered by ``event_id`` (a deleted tag); returns their
        instance ids."""
        out = []
        with self._lock:
            for r in self._data["runs"].values():
                if isinstance(r, dict) and (r.get("event") or {}).get("id") == event_id \
                        and not r.get("orphaned"):
                    r["orphaned"] = True
                    out.append(r.get("instance"))
            if out:
                self._save()
        return out

    def interrupt_started(self) -> None:
        with self._lock:
            hit = False
            for r in self._data["runs"].values():
                if isinstance(r, dict) and r.get("status") == "started":
                    r["status"] = "interrupted"
                    r["result"] = "interrupted"
                    hit = True
            if hit:
                self._save()

    def error_gen(self, pid: str) -> int:
        with self._lock:
            return int((self._data["errors"].get(pid) or {}).get("gen", 0))

    def note_result(self, pid: str, failed: bool) -> None:
        """Error tags carry a generation: at most one per instance and failure kind
        until a run succeeds, then a later failure files a fresh one."""
        with self._lock:
            e = self._data["errors"].setdefault(pid, {"gen": 0, "open": False})
            if failed:
                e["open"] = True
            elif e.get("open"):
                e["gen"] = int(e.get("gen", 0)) + 1
                e["open"] = False
            self._save()


# --------------------------------------------------------------------------- #
#  The runner's own tag index (ctx.tags, wait_for_tag, rerun lookups)
# --------------------------------------------------------------------------- #
class TagIndex:
    def __init__(self):
        self._lock = threading.Lock()
        self._by_id: dict = {}

    def put(self, m) -> None:
        with self._lock:
            if getattr(m, "deleted", False):
                self._by_id.pop(m.id, None)
            else:
                self._by_id[m.id] = m

    def remove(self, tid: str) -> None:
        with self._lock:
            self._by_id.pop(tid, None)

    def get(self, tid: str):
        with self._lock:
            return self._by_id.get(tid)

    def seed(self, markers) -> None:
        with self._lock:
            self._by_id = {m.id: m for m in markers if not getattr(m, "deleted", False)}

    def query(self, kind: "str | None" = None, t0: "float | None" = None,
              t1: "float | None" = None) -> list:
        with self._lock:
            items = list(self._by_id.values())
        out = [m for m in items if (kind is None or m.kind == kind)
               and (t0 is None or m.t >= t0) and (t1 is None or m.t <= t1)]
        out.sort(key=lambda m: m.t)
        return out


# --------------------------------------------------------------------------- #
#  Jobs + instances (dispatcher-owned)
# --------------------------------------------------------------------------- #
class _Untrusted(ProcedureError):
    pass


@dataclass
class _Job:
    run_id: str
    pid: str
    kind: str                       # event | scan | block
    spec: InstanceSpec
    event: Any = None
    handlers: tuple = ()
    force: bool = False
    span: "tuple | None" = None
    window_end: "float | None" = None
    create_tag: "dict | None" = None
    block: "dict | None" = None
    run_key: str = ""
    cancel_reason: str = ""         # set when disable/remove/switch/shutdown cancels it
    done: threading.Event = field(default_factory=threading.Event)
    outcomes: list = field(default_factory=list)


@dataclass
class _Skipped:
    """A trigger matched while its instance could not run it: the event, the
    handlers it matched (so *Run again* runs exactly those) and, for a dropped
    manual run, the trigger tag it was to create."""
    event: Any
    handlers: tuple = ()
    create_tag: "dict | None" = None


class _Inst:
    def __init__(self, spec: InstanceSpec, meta: ProcedureMeta):
        self.spec = spec
        self.meta = meta
        self.enabled = False
        self.enabled_at: "float | None" = None
        self.untrusted = False
        self.load_error = ""
        self.tag_trigs: list = []          # [(handler, trigger)]
        self.detectors: dict = {}          # ThresholdTrigger -> (detector, [handlers])
        self.edges: list = []              # [(handler, EdgeDetector)]
        self.last: dict = {}               # sink -> (t, v) for predicate views
        self.queue: deque = deque()
        self.current: "_Job | None" = None
        self.cancel: "threading.Event | None" = None
        self.status_text = ""
        self.last_result: "dict | None" = None
        self.skipped: OrderedDict = OrderedDict()   # run_key -> _Skipped
        self.orphaned: set = set()
        self.edited: dict = {}             # block_id -> block record
        self.multiple_headings = False
        self.strikes = 0
        self.disabled_reason = ""
        self.error = ""


class ProcedureRunner:
    """See the module docstring. ``services`` implements services.Services;
    ``clock`` is only the wall clock for log stamps and ``run_now`` without ``t``
    (data time comes from the events and ``services.now()``)."""

    def __init__(self, services, clock: Callable[[], float] = time.time):
        self._s = services
        self._clock = clock
        self._insts: dict = {}
        self._detached: dict = {}          # pid -> _Inst that left the set mid-run
        self._logs: dict = {}
        self._logs_lock = threading.Lock()
        self._tags = TagIndex()
        self._paused = ""
        self._closing = False
        self._units: dict = {}
        self._key_map: dict = {}
        self._modules: dict = {}           # realpath -> (stamp, LoadedProcedure)
        self._mod_lock = threading.Lock()
        self._states: dict = {}
        self._state_lock = threading.Lock()
        self._callbacks: list = []
        self._runs: OrderedDict = OrderedDict()     # run_id -> _Job
        self._threads: set = set()
        self._pending = 0
        self._idle = threading.Condition()
        self._inbox: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="procedures-dispatch",
                                        daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ plumbing --
    def _loop(self) -> None:
        while True:
            item = self._inbox.get()
            if item is None:
                return
            try:
                item()
            except Exception:
                log.exception("procedures: dispatcher step failed")
            finally:
                with self._idle:
                    self._pending -= 1
                    self._idle.notify_all()

    def _post(self, fn: Callable[[], None]) -> None:
        if self._closing:
            return
        with self._idle:
            self._pending += 1
        self._inbox.put(fn)

    def _call(self, fn: "Callable[[], _T]", timeout: float = 30.0) -> "_T":
        """Run ``fn`` on the dispatcher and return its result (or raise its error)."""
        if threading.current_thread() is self._thread:
            return fn()
        if self._closing:
            raise Cancelled()
        box: dict = {}
        done = threading.Event()

        def step():
            try:
                box["v"] = fn()
            except BaseException as e:  # noqa: BLE001 — handed to the caller, re-raised there
                box["e"] = e
            finally:
                done.set()
        self._post(step)
        if not done.wait(timeout):
            raise ProcedureError("the procedure runner did not answer")
        if "e" in box:
            raise box["e"]
        return box["v"]

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until the inbox is drained and no run is running or queued (tests,
        shutdown paths). Returns False on timeout."""
        end = time.monotonic() + timeout
        with self._idle:
            while True:
                insts = list(self._insts.values()) + list(self._detached.values())
                busy = self._pending > 0 or any(i.current is not None or i.queue
                                                for i in insts)
                if not busy:
                    return True
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._idle.wait(min(left, 0.05))

    def _log(self, project_path: str) -> RunLog:
        # run threads and the dispatcher both get here: exactly one RunLog per file,
        # or two in-memory copies would overwrite each other's entries
        project_path = os.path.abspath(project_path)
        with self._logs_lock:
            rl = self._logs.get(project_path)
            if rl is None:
                rl = RunLog(project_path)
                self._logs[project_path] = rl
            return rl

    # -------------------------------------------------------------- public --
    def on_state(self, cb: Callable[[str, InstanceState], None]) -> None:
        """``cb(pid, state)`` after every change — from runner threads."""
        self._callbacks.append(cb)

    def state(self, pid: str) -> "InstanceState | None":
        with self._state_lock:
            st = self._states.get(pid)
            return replace(st) if st is not None else None

    def states(self) -> dict:
        with self._state_lock:
            return {k: replace(v) for k, v in self._states.items()}

    def set_instances(self, specs) -> None:
        """Replace the armed set (the active project's instances). Instances that
        leave the set are disarmed and their queued firings dropped (visibly), but a
        run in progress finishes against its own project (a project switch cancels
        nothing) and stays reachable: ``remove`` and shutdown still cancel it, and
        an instance that comes back (switching back, *Update from library*) queues
        behind it instead of starting a second concurrent run."""
        specs = list(specs)
        self._post(lambda: self._set_instances(specs))

    def remove(self, pid: str) -> None:
        """Drop an instance and cancel its run and queue."""
        self._post(lambda: self._remove(pid))

    def set_enabled(self, pid: str, flag: bool) -> None:
        self._post(lambda: self._set_enabled(pid, bool(flag), ""))

    def switched_on(self, project_path: str, pids: list, off: bool = False,
                    why: str = "changed by a sync") -> list:
        """Those of ``pids`` that are switched on in the project's folder, whether it is open or
        not. ``off``: and are not any more, when this returns: a sync, or what somebody has
        chosen (``why``), is about to make other procedures of them. (Any thread.)"""
        rl = self._log(project_path)
        on = rl.switched_on(pids, off)
        for pid in on if off else ():
            self._post(lambda pid=pid: self._changed_elsewhere(rl, pid, why))
        return on

    def _changed_elsewhere(self, rl: RunLog, pid: str, why: str) -> None:
        inst = self._insts.get(pid)
        if inst is not None and self._log(inst.spec.project_path) is rl:
            self._set_enabled(pid, False, why)

    def set_bindings(self, pid: str, mapping: dict) -> None:
        mapping = dict(mapping)
        self._post(lambda: self._set_bindings(pid, mapping))

    def set_paused(self, reason: "str | None") -> None:
        """Pause everything (``reason`` shown on the cards), e.g. "durable store
        disabled — procedures paused"; None resumes."""
        self._post(lambda: self._set_paused(reason or ""))

    def refresh_units(self) -> None:
        """The sources' units may have changed (the app's ports changed): forget the
        cached units so the next readings ask ``services.source_unit`` again."""
        self._post(self._units.clear)

    def load_tags(self, markers) -> None:
        """Seed the tag index with copies of every current tag (no triggering)."""
        markers = list(markers)
        self._post(lambda: self._tags.seed(markers))

    def feed_tag(self, marker_copy, local: bool, removed: bool = False) -> None:
        """A tag was added/changed (or removed) — a COPY, queued from the GUI thread.
        ``local`` is False for hub arrivals, which never fire automatically."""
        self._post(lambda: self._on_tag(marker_copy, bool(local), bool(removed)))

    def feed_readings(self, samples) -> None:
        """``[(key, t, value, ok)]`` in data-time order per key — the lossless
        worker-lane engine subscription filtered to routed keys."""
        samples = list(samples)
        self._post(lambda: self._on_readings(samples))

    def routed_keys(self) -> set:
        """The source keys some instance is bound to (for the app's subscription
        filter)."""
        return self._call(lambda: set(self._key_map))

    def run_now(self, pid: str, *, t: "float | None" = None, span: "tuple | None" = None,
                tag=None) -> str:
        """Queue a targeted run and return its run id at once: at data time ``t``
        (a trigger tag aimed at this instance is created), over ``span=(t0, t1)``
        (a window run: trigger replay plus on_span), or for ``tag`` (a copy).
        Bypasses the watch window and the dedupe."""
        return self._call(lambda: self._run_now(pid, t, span, tag))

    def rerun(self, pid: str, event_id: str) -> str:
        """*Run again*: the logged or skipped event ``event_id``, bypassing dedupe."""
        return self._call(lambda: self._rerun(pid, event_id))

    def resolve_edited(self, pid: str, block_id: str, replace_block: bool) -> "str | None":
        """The card's *Replace* / *Keep* for a hand-edited block. Replace queues a
        forced rewrite (returns its run id); Keep forgets the warning."""
        return self._call(lambda: self._resolve_edited(pid, block_id, replace_block))

    @property
    def closing(self) -> bool:
        """True once ``shutdown`` started (a waiting caller stops waiting)."""
        return self._closing

    def has_run(self, run_id: str) -> bool:
        """Whether ``run_id`` is a run this runner queued this session (and still
        remembers: the newest 500 are kept), so ``wait_run`` can answer for it."""
        return run_id in self._runs

    def run_history(self, project_path: str, pid: "str | None" = None) -> list:
        """``[(run_key, record)]`` from that project's run log (``local.json``) for
        ``pid`` (every instance for None), oldest first — the records are copies."""
        return self._log(project_path).entries(pid)

    def wait_run(self, run_id: str, timeout: "float | None" = None) -> "list | None":
        """The outcomes of run ``run_id`` once it finished, None on timeout."""
        job = self._runs.get(run_id)
        if job is None:
            return None
        if not job.done.wait(timeout):
            return None
        return list(job.outcomes)

    def build_report(self, span: tuple, timeout: "float | None" = None, *,
                     cancelled: "Callable[[], bool] | None" = None,
                     progress: "Callable[[int, int], None] | None" = None) -> list:
        """Replay ``span`` for every enabled instance (tags, thresholds, predicates,
        then on_span) and return every run's outcome — done, failed, skipped as
        already run, with each block's action (``kept_edited`` included).

        An instance busy with a live run is not queued behind it: it gets an
        immediate ``busy`` outcome. ``timeout`` is ONE deadline for the whole
        report; ``cancelled()`` is polled (a cancellable task's flag) and
        ``progress(k, n)`` is called as instances finish. A job that is still
        queued when the deadline passes or the caller cancels is taken out of the
        queue (so no stray scan runs later with nobody to report to) and listed
        as ``timeout`` / ``cancelled``; one already running finishes on the card."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("build_report would deadlock on the dispatcher thread")
        jobs = self._call(lambda: self._build_report(tuple(span)))
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        out: list = []
        stop = ""
        for k, job in enumerate(jobs):
            if not stop:
                stop = self._await(job, deadline, cancelled)
            if stop and not job.done.is_set():
                self._post(lambda j=job, why=stop: self._abandon(j, why))
                out.append(RunOutcome(job.pid, job.spec.name, job.run_id, "", "",
                                      float(span[0]), stop,
                                      error="Build report " + ("timed out"
                                                               if stop == "timeout"
                                                               else "was cancelled")))
                out += list(job.outcomes)            # what a running scan did so far
            else:
                out += job.outcomes
            if progress is not None:
                try:
                    progress(k + 1, len(jobs))
                except Exception:
                    log.warning("procedures: progress callback failed", exc_info=True)
        return out

    @staticmethod
    def _await(job: "_Job", deadline: "float | None",
               cancelled: "Callable[[], bool] | None") -> str:
        """Wait for ``job``: "" once done, "timeout" past ``deadline``, "cancelled"
        when ``cancelled()`` says so."""
        while not job.done.is_set():
            if cancelled is not None and cancelled():
                return "cancelled"
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return "timeout"
            step = 0.1 if cancelled is not None else left
            if step is not None and left is not None:
                step = min(step, left)
            job.done.wait(step)
        return ""

    def shutdown(self, timeout: float = 2.0) -> None:
        """Cancel every run, join for about ``timeout`` seconds, mark stragglers
        interrupted and stop the dispatcher. Later calls are ignored."""
        if self._closing:
            return
        self._closing = True
        for inst in list(self._insts.values()) + list(self._detached.values()):
            self._drop_queue(inst, "the app closed", keep_skipped=False)
            self._cancel_current(inst, "shutdown")
        end = time.monotonic() + timeout
        for th in list(self._threads):
            th.join(max(0.0, end - time.monotonic()))
        with self._logs_lock:
            logs = list(self._logs.values())
        for rl in logs:
            rl.interrupt_started()
        self._inbox.put(None)
        self._thread.join(max(0.1, end - time.monotonic()))

    # --------------------------------------------------- dispatcher: setup --
    def _set_instances(self, specs: list) -> None:
        new: dict = {}
        for spec in specs:
            old = self._insts.get(spec.id)
            if old is not None:
                if old.spec.template_path != spec.template_path:
                    old.meta = load_metadata(spec.template_path)
                rebuild = old.spec.bindings != spec.bindings or \
                    old.spec.template_path != spec.template_path
                old.spec = spec
                if rebuild:
                    self._arm(old)
                new[spec.id] = old
                continue
            inst = _Inst(spec, load_metadata(spec.template_path))
            rl = self._log(spec.project_path)
            inst.enabled = rl.enabled(spec.id)
            inst.enabled_at = rl.enabled_at(spec.id)
            self._restore_from_log(inst, rl)
            det = self._detached.pop(spec.id, None)
            if det is not None and det.current is not None:
                # its run is still going: one run per instance, so new firings
                # queue behind it and remove/disable/shutdown can still cancel it
                inst.current, inst.cancel = det.current, det.cancel
            self._arm(inst)
            new[spec.id] = inst
        gone = [pid for pid in self._insts if pid not in new]
        for pid in gone:
            old = self._insts[pid]
            self._drop_queue(old, "its project is no longer active", keep_skipped=False)
            if old.current is not None:
                self._detached[pid] = old
        self._insts = new
        self._rebuild_key_map()
        with self._state_lock:
            for pid in gone:
                self._states.pop(pid, None)
        for inst in new.values():
            self._publish(inst)

    def _restore_from_log(self, inst: _Inst, rl: RunLog) -> None:
        entries = rl.entries(inst.spec.id)
        if entries:
            _k, rec = entries[-1]
            inst.last_result = _result_of(rec)
            if rec.get("status") == "failed":
                inst.error = str(rec.get("error") or "")
        inst.orphaned = {(r.get("event") or {}).get("id") for _k, r in entries
                         if r.get("orphaned")} - {None}

    def _remove(self, pid: str) -> None:
        det = self._detached.pop(pid, None)
        if det is not None:
            self._cancel_current(det, "removed")
        inst = self._insts.pop(pid, None)
        if inst is None:
            return
        self._drop_queue(inst, "the instance was removed", keep_skipped=False)
        self._cancel_current(inst, "removed")
        self._rebuild_key_map()
        with self._state_lock:
            self._states.pop(pid, None)

    def _set_enabled(self, pid: str, flag: bool, reason: str) -> None:
        inst = self._insts.get(pid)
        if inst is None:
            return
        now = float(self._clock())
        self._log(inst.spec.project_path).set_enabled(pid, flag, now)
        inst.enabled = flag
        if flag:
            inst.enabled_at = now
            inst.disabled_reason = ""
            inst.strikes = 0
        else:
            inst.disabled_reason = reason
            self._drop_queue(inst, "the instance was switched off", keep_skipped=True)
            self._cancel_current(inst, "disabled")
        self._arm(inst)
        self._publish(inst)

    def _drop_queue(self, inst: _Inst, reason: str, *, keep_skipped: bool) -> None:
        """Drop every queued job of ``inst`` without losing it silently (disable,
        remove, a project switch, shutdown)."""
        jobs = list(inst.queue)
        if jobs:
            self._drop_jobs(inst, jobs, reason, keep_skipped=keep_skipped,
                            persist_manual=True)

    def _drop_jobs(self, inst: _Inst, jobs: list, reason: str, *, keep_skipped: bool,
                   persist_manual: bool) -> None:
        """Take ``jobs`` out of the queue. Each gets a ``cancelled`` outcome and its
        ``done`` set (so Build report and ``wait_run`` return at once instead of
        waiting out their timeout); an event job is counted as skipped while
        inactive (``keep_skipped``) so *Run again* offers it; a manual run's
        trigger tag, which exists only in this runner until the run creates it, is
        kept in an ``interrupted`` run-log entry so *Run again* can still create it
        after a restart."""
        for job in jobs:                       # in place, by identity
            for i, q in enumerate(inst.queue):
                if q is job:
                    del inst.queue[i]
                    break
        for job in jobs:
            ev = job.event
            key = dedupe_key(inst.spec.id, ev) if ev is not None else ""
            if job.kind == "event" and ev is not None:
                if keep_skipped:
                    self._skip(inst, key, _Skipped(ev, tuple(job.handlers),
                                                   job.create_tag))
                if persist_manual and job.create_tag is not None:
                    now = float(self._clock())
                    self._log(job.spec.project_path).start(key, {
                        "instance": inst.spec.id, "status": "interrupted",
                        "result": "interrupted", "started": now, "ended": now,
                        "event": event_to_dict(ev), "outputs": {},
                        "error": f"not run: {reason}", "run_id": job.run_id,
                        "handlers": list(job.handlers),
                        "create_tag": dict(job.create_tag)})
            job.outcomes.append(RunOutcome(
                inst.spec.id, inst.spec.name, job.run_id, key,
                getattr(ev, "id", "") if ev is not None else "",
                float(ev.t) if ev is not None else float((job.span or (0.0,))[0]),
                "cancelled", error=f"not run: {reason}"))
            job.done.set()

    @staticmethod
    def _cancel_current(inst: _Inst, reason: str) -> None:
        """Cancel the instance's running job; its run is recorded ``interrupted``
        (not a result: the event runs again on its next firing and on Build
        report)."""
        if inst.current is not None and not inst.current.cancel_reason:
            inst.current.cancel_reason = reason
        if inst.cancel is not None:
            inst.cancel.set()

    def _set_bindings(self, pid: str, mapping: dict) -> None:
        inst = self._insts.get(pid)
        if inst is None:
            return
        inst.spec = replace(inst.spec, bindings=dict(mapping))
        inst.last = {}
        self._arm(inst)
        self._rebuild_key_map()
        self._publish(inst)

    def _set_paused(self, reason: str) -> None:
        self._paused = reason
        for inst in self._insts.values():
            self._arm(inst)
            self._publish(inst)

    def _rebuild_key_map(self) -> None:
        km: dict = {}
        for inst in self._insts.values():
            for sink, key in inst.spec.bindings.items():
                if key and sink in inst.meta.sinks:
                    km.setdefault(key, []).append((inst.spec.id, sink))
        self._key_map = km
        self._units = {}

    def _load(self, path: str) -> LoadedProcedure:
        """The exec'd module for ``path``, reloaded when the file changed; refuses
        a file this machine has not trusted (built-ins are always trusted)."""
        real = os.path.realpath(path)
        stamp = bundle_stamp(real)         # the code AND its templates (trust covers both)
        with self._mod_lock:
            hit = self._modules.get(real)
            if hit is not None and hit[0] == stamp:
                return hit[1]
            if not is_trusted(real):
                raise _Untrusted(f"{os.path.basename(path)} is not trusted on this "
                                 "machine (or changed since); trust it to run it")
            loaded = load_module(path)
            self._modules[real] = (stamp, loaded)
            return loaded

    def _arm(self, inst: _Inst) -> None:
        """(Re)build the instance's trigger machinery: from the exec'd module when it
        is enabled (and trusted), from the ``ast`` metadata otherwise — enough to
        count tag and threshold triggers missed while inactive."""
        inst.tag_trigs, inst.detectors, inst.edges = [], {}, []
        inst.untrusted, inst.load_error = False, ""
        handlers = None
        if inst.enabled and not self._paused:
            try:
                handlers = [(h.name, h.triggers) for h in
                            self._load(inst.spec.template_path).handlers]
            except _Untrusted:
                inst.untrusted = True
            except ProcedureLoadError as e:
                inst.load_error = e.details or str(e)
        if handlers is None:
            handlers = [(h.name, tuple(h.triggers)) for h in inst.meta.handlers]
        for name, trigs in handlers:
            for trig in trigs:
                if isinstance(trig, (TagTrigger, RecordingTrigger)):
                    inst.tag_trigs.append((name, trig))
                elif isinstance(trig, ThresholdTrigger):
                    if trig in inst.detectors:
                        inst.detectors[trig][1].append(name)
                    else:
                        det = ThresholdDetector(trig, inst.spec.bindings.get(trig.sink, ""))
                        inst.detectors[trig] = (det, [name])
                elif isinstance(trig, EventTrigger) and trig.fn is not None:
                    inst.edges.append((name, EdgeDetector(trig.fn, name)))

    def _window(self, inst: _Inst) -> tuple:
        return resolve_window(inst.spec.watch, span=inst.spec.project_span,
                              enabled_at=inst.enabled_at)

    def _params(self, spec: InstanceSpec, meta: ProcedureMeta) -> dict:
        out = {n: p.get("value") for n, p in meta.params.items()}
        out.update(spec.params or {})
        return out

    def _source_unit(self, key: str) -> str:
        """The source's unit, cached per key until bindings change or the app calls
        ``refresh_units``. An empty answer (the port list not refreshed yet) is
        NOT cached: the next reading asks again, so the live path never compares
        unconverted values with the sink's threshold for a whole session."""
        hit = self._units.get(key)
        if hit:
            return hit
        try:
            unit = str(self._s.source_unit(key) or "")
        except Exception:
            log.warning("procedures: no unit for %s", key, exc_info=True)
            unit = ""
        if unit:
            self._units[key] = unit
        return unit

    def _convert(self, sink_unit: str, src_unit: str, v):
        if not sink_unit or not src_unit or sink_unit == src_unit:
            return v
        return _units.convert(v, src_unit, sink_unit)

    # ------------------------------------------------- dispatcher: triggers --
    def _on_tag(self, m, local: bool, removed: bool) -> None:
        if removed or getattr(m, "deleted", False):
            self._tags.remove(m.id)
            self._orphan(m.id)
            return
        self._tags.put(m)
        if self._paused:
            return
        for inst in list(self._insts.values()):
            window = self._window(inst)
            if not in_project(m, inst.spec.project_id) or \
                    not tag_fires(inst.spec.id, m, local=local, window=window):
                continue
            names = [n for n, trig in inst.tag_trigs if tag_matches(trig, m)]
            ev = TagEvent(tag=m, local=local, targeted=bool(targets(m)))
            if names:
                self._fire(inst, ev, names)
            if inst.enabled and inst.edges:
                self._predicates(inst, ev)

    def _orphan(self, tag_id: str) -> None:
        hit: set = set()
        with self._logs_lock:
            logs = list(self._logs.values())
        for rl in logs:
            hit.update(rl.mark_orphaned(tag_id))
        for inst in self._insts.values():
            dropped = [j for j in inst.queue if getattr(j.event, "id", None) == tag_id]
            if dropped:
                self._drop_jobs(inst, dropped, "its trigger tag was deleted",
                                keep_skipped=False, persist_manual=False)
            for k in [k for k, sk in inst.skipped.items() if sk.event.id == tag_id]:
                del inst.skipped[k]
            if inst.spec.id in hit:
                inst.orphaned.add(tag_id)
            if inst.spec.id in hit or dropped:
                self._publish(inst)

    def _on_readings(self, samples: list) -> None:
        if self._paused:
            return
        for key, t, v, ok in samples:
            if not ok:
                continue
            try:
                t, v = float(t), float(v)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(t) and math.isfinite(v)):
                continue
            for pid, sink in self._key_map.get(key, ()):
                inst = self._insts.get(pid)
                if inst is None:
                    continue
                cv = self._convert(inst.meta.sinks[sink]["unit"], self._source_unit(key), v)
                if cv is None:
                    continue
                inst.last[sink] = (t, cv)
                window = self._window(inst)
                for trig, (det, names) in inst.detectors.items():
                    if trig.sink != sink:
                        continue
                    ev = det.feed(t, cv)
                    if ev is not None and in_window(ev.t, window):
                        self._fire(inst, ev, names)
                if inst.enabled and inst.edges and in_window(t, window):
                    self._predicates(inst, ReadingEvent(sink=sink, key=key, t=t, value=cv))

    def _predicates(self, inst: _Inst, ev) -> None:
        spec = inst.spec
        view = PredicateView(ev, self._params(spec, inst.meta), dict(inst.last))
        for name, edge in list(inst.edges):
            t0 = time.perf_counter()
            try:
                fire, key = edge.feed(view)
            except Exception as e:
                log.warning("procedure %s: predicate %s raised", spec.name, name,
                            exc_info=True)
                self._strike(inst, f"predicate {name} raised {type(e).__name__}: {e}")
                if not inst.enabled:
                    return
                continue
            took = time.perf_counter() - t0
            if took > PREDICATE_BUDGET_S:
                self._strike(inst, f"predicate {name} took {took * 1000:.0f} ms")
                if not inst.enabled:
                    return
            else:
                inst.strikes = 0
            if fire:
                self._fire(inst, PredicateEvent(source=ev, handler=name, key=key), [name])

    def _strike(self, inst: _Inst, reason: str) -> None:
        inst.strikes += 1
        if inst.strikes >= PREDICATE_STRIKES:
            log.warning("procedure %s disabled: %s", inst.spec.name, reason)
            self._set_enabled(inst.spec.id, False, f"stopped: {reason}")

    def _in_flight(self, inst: _Inst, key: str) -> bool:
        cur = inst.current
        if cur is not None and cur.kind == "event" and \
                dedupe_key(inst.spec.id, cur.event) == key:
            return True
        return any(j.kind == "event" and dedupe_key(inst.spec.id, j.event) == key
                   for j in inst.queue)

    def _window_end(self, inst: _Inst, ev) -> "float | None":
        t1 = self._window(inst)[1]
        return t1 if t1 is not None and float(ev.t) <= t1 else None

    def _fire(self, inst: _Inst, ev, names) -> None:
        key = dedupe_key(inst.spec.id, ev)
        if self._log(inst.spec.project_path).has_completed(inst.spec.id, ev.id, key) \
                or self._in_flight(inst, key):
            return
        if not inst.enabled:
            if key not in inst.skipped:
                self._skip(inst, key, _Skipped(ev, tuple(names)))
                self._publish(inst)
            return
        self._enqueue(inst, _Job(run_id=uuid.uuid4().hex, pid=inst.spec.id, kind="event",
                                 spec=inst.spec, event=ev, handlers=tuple(names),
                                 window_end=self._window_end(inst, ev)))

    @staticmethod
    def _skip(inst: _Inst, key: str, sk: _Skipped) -> None:
        inst.skipped[key] = sk
        while len(inst.skipped) > SKIPPED_KEEP:
            inst.skipped.popitem(last=False)

    # ----------------------------------------------------- dispatcher: jobs --
    def _enqueue(self, inst: _Inst, job: _Job) -> None:
        self._runs[job.run_id] = job
        while len(self._runs) > 500:
            self._runs.popitem(last=False)
        inst.queue.append(job)
        self._pump(inst)
        self._publish(inst)

    def _pump(self, inst: _Inst) -> None:
        if inst.current is not None or not inst.queue or self._closing:
            return
        job = inst.queue.popleft()
        inst.current = job
        cancel = threading.Event()
        inst.cancel = cancel
        inst.status_text = ""
        th = threading.Thread(target=self._run_thread, args=(job, cancel),
                              name=f"procedure-{inst.spec.id[:8]}", daemon=True)
        self._threads.add(th)
        th.start()

    def _job_done(self, job: _Job) -> None:
        try:
            self._note_result(job)
        finally:
            job.done.set()

    def _note_result(self, job: _Job) -> None:
        self._threads = {th for th in self._threads if th.is_alive()}
        det = self._detached.get(job.pid)
        if det is not None and det.current is job:
            del self._detached[job.pid]
        inst = self._insts.get(job.pid)
        if inst is None:
            return
        if inst.current is job:
            inst.current, inst.cancel = None, None
        for oc in job.outcomes:
            if oc.status == "skipped":
                continue
            result = oc.result
            if oc.status in ("cancelled", "interrupted"):
                result = "interrupted"                # visible, and runs again
            inst.last_result = {"result": result, "status": oc.status,
                                "t": float(self._clock()), "event_id": oc.event_id,
                                "run_key": oc.run_key, "message": oc.error[-500:],
                                "problems": list(oc.problems)}
            inst.error = oc.error if oc.status == "failed" else ""
            for b in oc.blocks:
                if b.get("action") == docsection.KEPT_EDITED:
                    inst.edited[b["block_id"]] = b
                else:
                    inst.edited.pop(b.get("block_id"), None)
                inst.multiple_headings = bool(b.get("multiple"))
            inst.orphaned.discard(oc.event_id)
        inst.status_text = ""
        self._pump(inst)
        self._publish(inst)

    def _run_now(self, pid: str, t, span, tag) -> str:
        inst = self._insts.get(pid)
        if inst is None:
            raise ProcedureError(f"no procedure instance {pid!r}")
        spec = inst.spec
        run_id = uuid.uuid4().hex
        if span is not None:
            t0, t1 = float(span[0]), float(span[1])
            job = _Job(run_id=run_id, pid=pid, kind="scan", spec=spec, span=(t0, t1),
                       force=True, window_end=t1)
        elif tag is not None:
            job = _Job(run_id=run_id, pid=pid, kind="event", spec=spec, force=True,
                       event=TagEvent(tag=tag, local=True, targeted=True))
        else:
            kinds = [trig.kind for _n, trig in inst.tag_trigs if isinstance(trig, TagTrigger)]
            kinds = kinds or inst.meta.manual_kinds
            if not kinds:
                raise ProcedureError(f"{spec.name} has no manual trigger")
            from ..core.tag import Marker
            t = float(self._clock() if t is None else t)
            refs = [f"{REF_PROCEDURE}:{pid}"]
            projects = [spec.project_id] if spec.project_id else []
            m = Marker(id=uuid.uuid4().hex, t=t, kind=kinds[0], label=spec.name,
                       projects=list(projects))
            m.refs = list(refs)                     # type: ignore[attr-defined]
            self._tags.put(m)
            create = {"id": m.id, "kind": m.kind, "label": m.label, "comment": "",
                      "severity": "info", "t": t, "t_end": None, "payload": {},
                      "origin_kind": "user", "origin_id": "", "projects": projects,
                      "refs": refs}
            job = _Job(run_id=run_id, pid=pid, kind="event", spec=spec, force=True,
                       event=TagEvent(tag=m, local=True, targeted=True), create_tag=create)
        self._enqueue(inst, job)
        return run_id

    def _rerun(self, pid: str, event_id: str) -> str:
        inst = self._insts.get(pid)
        if inst is None:
            raise ProcedureError(f"no procedure instance {pid!r}")
        ev, names, create = None, (), None
        for k, sk in list(inst.skipped.items()):
            if sk.event.id == event_id:
                ev, names, create = sk.event, sk.handlers, sk.create_tag
                del inst.skipped[k]
                break
        if ev is None:
            for _k, rec in reversed(self._log(inst.spec.project_path).entries(pid)):
                if (rec.get("event") or {}).get("id") == event_id:
                    ev = event_from_dict(rec["event"], self._tags.get)
                    names = tuple(rec.get("handlers") or ())
                    if rec.get("create_tag") and self._tags.get(event_id) is None:
                        create = dict(rec["create_tag"])     # a dropped manual run
                    break
        if ev is None:
            raise ProcedureError(f"no run of {inst.spec.name} for event {event_id!r}")
        job = _Job(run_id=uuid.uuid4().hex, pid=pid, kind="event", spec=inst.spec,
                   event=ev, handlers=tuple(names), force=True, create_tag=create,
                   window_end=self._window_end(inst, ev))
        self._enqueue(inst, job)
        return job.run_id

    def _resolve_edited(self, pid: str, block_id: str, replace_block: bool) -> "str | None":
        inst = self._insts.get(pid)
        if inst is None:
            raise ProcedureError(f"no procedure instance {pid!r}")
        rec = inst.edited.pop(block_id, None)
        if rec is None or not replace_block:
            self._publish(inst)
            return None
        job = _Job(run_id=uuid.uuid4().hex, pid=pid, kind="block", spec=inst.spec,
                   block=rec)
        self._enqueue(inst, job)
        return job.run_id

    def _build_report(self, span: tuple) -> list:
        jobs = []
        if self._paused:
            return jobs
        for inst in self._insts.values():
            if not inst.enabled:
                continue
            job = _Job(run_id=uuid.uuid4().hex, pid=inst.spec.id, kind="scan",
                       spec=inst.spec, span=(float(span[0]), float(span[1])),
                       window_end=float(span[1]))
            cur = inst.current
            if cur is not None and cur.kind != "scan":
                # a live run may wait for hours (a pump-down's wait_until): never
                # queue the report behind it
                what = getattr(cur.event, "id", "") if cur.event is not None else ""
                job.outcomes.append(RunOutcome(
                    inst.spec.id, inst.spec.name, job.run_id, "", what, float(span[0]),
                    "busy", error="a live run is in progress; Build report skipped "
                                  "this instance — build again when it has finished"))
                job.done.set()
                self._runs[job.run_id] = job
            else:
                self._enqueue(inst, job)
            jobs.append(job)
        return jobs

    def _abandon(self, job: _Job, why: str) -> None:
        """Build report gave up on ``job``: take it out of the queue if it has not
        started (a running one finishes and reports to the card)."""
        inst = self._insts.get(job.pid)
        if inst is None or job.done.is_set() or not any(j is job for j in inst.queue):
            return
        self._drop_jobs(inst, [job], "Build report " + ("timed out" if why == "timeout"
                                                        else "was cancelled"),
                        keep_skipped=False, persist_manual=False)
        self._publish(inst)

    def _set_status_text(self, pid: str, msg: str) -> None:
        def step():
            inst = self._insts.get(pid)
            if inst is not None and inst.current is not None:
                inst.status_text = msg
                self._publish(inst)
        self._post(step)

    # ---------------------------------------------------------- run thread --
    def _run_thread(self, job: _Job, cancel: threading.Event) -> None:
        try:
            if job.kind == "scan":
                self._run_scan(job, cancel)
            elif job.kind == "block":
                self._run_block(job)
            else:
                job.outcomes.append(self._execute(job, job.event, job.handlers, cancel,
                                                  job.window_end, job.force,
                                                  create_tag=job.create_tag))
        except Exception:
            log.exception("procedure run %s failed outside its handler", job.run_id)
        finally:
            # done once its result is noted: who waited for the run may ask for the
            # result, or for the same run again, at once
            self._post(lambda: self._job_done(job))
            if self._closing:                   # (then nobody notes it any more)
                job.done.set()

    def _context(self, spec: InstanceSpec, meta: ProcedureMeta, event, cancel,
                 window_end) -> Context:
        sinks = {}
        for name, s in meta.sinks.items():
            key = str(spec.bindings.get(name) or "")
            sinks[name] = SinkHandle(name=name, key=key, unit=s["unit"], label=s["label"],
                                     routed=bool(key),
                                     source_unit=self._source_unit_ro(key),
                                     required=s["required"])
        return Context(self._s,
                       instance=InstanceRef(spec.id, spec.name, spec.template_id or meta.id),
                       project=ProjectRef(spec.project_id, spec.project_name,
                                          spec.project_path, spec.project_span),
                       event=event, params=self._params(spec, meta), sinks=sinks,
                       template_path=spec.template_path,
                       heading=spec.heading or meta.heading, doc=spec.doc or meta.doc,
                       cancel=cancel, window_end=window_end,
                       tag_source=lambda k, a, b: [m for m in self._tags.query(k, a, b)
                                                   if in_project(m, spec.project_id)],
                       status_cb=lambda msg: self._set_status_text(spec.id, msg),
                       procedure_title=meta.title)

    def _source_unit_ro(self, key: str) -> str:
        """``source_unit`` from a run thread: the dispatcher's cache is not shared,
        so ask the services directly."""
        if not key:
            return ""
        try:
            return str(self._s.source_unit(key) or "")
        except Exception:
            log.warning("procedures: no unit for %s", key, exc_info=True)
            return ""

    @staticmethod
    def _handlers_for(loaded: LoadedProcedure, event, names) -> list:
        if names:
            return [h for h in loaded.handlers if h.name in names]
        src = event
        if isinstance(event, PredicateEvent):
            return [h for h in loaded.handlers if h.name == event.handler]
        if isinstance(src, TagEvent):
            hit = [h for h in loaded.handlers
                   if any(tag_matches(t, src.tag) for t in h.triggers)]
            return hit or [h for h in loaded.handlers
                           if any(isinstance(t, TagTrigger) for t in h.triggers)]
        if isinstance(src, ThresholdEvent):
            return [h for h in loaded.handlers
                    if any(_detected_by(t, src) for t in h.triggers)]
        if isinstance(src, SpanEvent):
            return loaded.handlers_for(SpanTrigger)
        return []

    def _execute(self, job: _Job, event, names, cancel: threading.Event,
                 window_end, force: bool, create_tag: "dict | None" = None) -> RunOutcome:
        spec = job.spec
        rl = self._log(spec.project_path)
        key = dedupe_key(spec.id, event)
        oc = RunOutcome(instance_id=spec.id, name=spec.name, run_id=job.run_id, run_key=key,
                        event_id=event.id, event_t=float(event.t), status="failed",
                        result="error")
        if not force and rl.has_completed(spec.id, event.id, key):
            prev = rl.get(key) or {}
            oc.status, oc.result = "skipped", prev.get("result")
            oc.blocks = list((prev.get("outputs") or {}).get("blocks") or [])
            oc.block = oc.blocks[-1].get("action") if oc.blocks else None
            return oc
        job.run_key = key
        rl.start(key, {"instance": spec.id, "status": "started",
                       "started": float(self._clock()), "ended": None,
                       "event": event_to_dict(event), "outputs": {}, "error": "",
                       "run_id": job.run_id, "handlers": list(names or ())})
        self._set_status_text(spec.id, "running")
        ctx = None
        error = ""
        try:
            if cancel.is_set():
                raise Cancelled()
            loaded = self._load(spec.template_path)
            fns = self._handlers_for(loaded, event, names)
            if not fns:
                raise ProcedureError(f"{spec.name} has no handler for {event.id}")
            if create_tag is not None:
                self._s.upsert_tag(dict(create_tag))
            ctx = self._context(spec, loaded.meta, event, cancel, window_end)
            for h in fns:
                try:
                    h.fn(ctx, event)
                except Timeout as e:
                    self._timeout_result(ctx, e)
            oc.status, oc.result = "done", ("warning" if ctx.warned else "ok")
            missed = [b for b in ctx.outputs["blocks"] if b.get("action") == NOT_PLACED]
            for b in missed:
                # §18.4: a block the doc service could not place marks the run
                # "report not placed" — never a plain "ok" on the card
                why = f" ({b['reason']})" if b.get("reason") else ""
                ctx.problems.append(f"report not placed in {b.get('doc')} under "
                                    f"{b.get('heading')!r}{why}")
            if missed and oc.result == "ok":
                oc.result = "warning"
        except Cancelled:
            if job.cancel_reason or self._closing:
                oc.status, oc.result = "interrupted", "interrupted"
            else:
                oc.status, oc.result = "cancelled", None
        except Exception as e:
            log.warning("procedure %s failed on %s", spec.name, event.id, exc_info=True)
            error = traceback.format_exc() if not isinstance(e, ProcedureLoadError) \
                else (e.details or str(e))
            oc.status, oc.result = "failed", "error"
            self._error_tag(spec, event, e, rl)
        oc.error = error
        if ctx is not None:
            oc.blocks = [dict(b) for b in ctx.outputs["blocks"]]
            oc.block = oc.blocks[-1]["action"] if oc.blocks else None
            oc.tags = list(ctx.outputs["tags"])
            oc.files = list(ctx.outputs["files"])
            oc.problems = list(ctx.problems)
        outputs = {"tags": oc.tags, "files": oc.files, "problems": oc.problems,
                   "blocks": [{k: v for k, v in b.items() if k != "body"}
                              for b in oc.blocks]}
        rl.finish(key, status=oc.status, result=oc.result, ended=float(self._clock()),
                  outputs=outputs, error=error[-4000:], orphaned=False)
        if oc.status in ("done", "failed"):
            rl.note_result(spec.id, failed=oc.status == "failed")
        if oc.blocks or oc.files:
            try:
                self._s.schedule_commit(spec.project_path,
                                        f"procedure {spec.name}: {event.id}")
            except Exception:
                log.warning("procedure %s: commit not scheduled", spec.name, exc_info=True)
        return oc

    def _timeout_result(self, ctx: Context, e: Timeout) -> None:
        """An uncaught Timeout is a result: a ``warn`` result tag at the deadline and
        the report rendered with ``ok=False`` (the template says "not reached")."""
        t = e.deadline if e.deadline is not None else float(ctx.event.t)
        within = f"not reached within {duration(e.timeout)}" if e.timeout else \
            "not reached within the window"
        # no explicit key: the call index, i.e. the key the handler's own next
        # result tag uses — a re-run that succeeds replaces this warning (and a
        # later timeout replaces a stale success) instead of piling up beside it
        ctx.tag(t, f"{ctx.instance.name}: {within}", severity="warn",
                payload={"ok": False, "reason": str(e), "timeout_s": e.timeout})
        try:
            ctx.report(ok=False, reason=str(e), timeout_s=e.timeout, deadline=e.deadline,
                       after=e.after, what=e.what)
        except Cancelled:
            raise
        except Exception as re:
            log.warning("procedure %s: timeout report not placed", ctx.instance.name,
                        exc_info=True)
            ctx.log(f"report not placed: {type(re).__name__}: {re}")
            ctx.problems.append(f"report not placed: {type(re).__name__}: {re}")

    def _error_tag(self, spec: InstanceSpec, event, e: BaseException, rl: RunLog) -> None:
        kind = type(e).__name__
        tid = uuid.uuid5(NAMESPACE, f"{spec.id}:error:{kind}:{rl.error_gen(spec.id)}").hex
        try:
            self._s.upsert_tag({
                "id": tid, "kind": "procedure-error", "label": f"{spec.name}: {kind}",
                "comment": str(e)[:500], "severity": "error", "t": float(event.t),
                "t_end": None, "payload": {"error": kind},
                "origin_kind": "procedure", "origin_id": spec.id,
                "projects": [spec.project_id] if spec.project_id else [],
                "refs": [f"{REF_PROCEDURE}:{spec.id}"], "local": True})
        except Exception:
            log.warning("procedure %s: error tag not filed", spec.name, exc_info=True)

    def _run_block(self, job: _Job) -> None:
        rec = job.block or {}
        spec = job.spec
        path = os.path.join(spec.project_path, *str(rec.get("doc", "")).split("/"))

        def mutate(text: str):
            return docsection.upsert_block(text, rec.get("heading") or "", rec["block_id"],
                                           rec.get("body") or "", anchor=rec.get("anchor"),
                                           force=True)
        outcome = self._s.write_doc(path, mutate)
        action = getattr(outcome, "action", outcome if isinstance(outcome, str) else None)
        job.outcomes.append(RunOutcome(spec.id, spec.name, job.run_id, "", rec["block_id"],
                                       0.0, "done", "ok", action,
                                       [dict(rec, action=action)]))
        try:
            self._s.schedule_commit(spec.project_path, f"procedure {spec.name}: block kept")
        except Exception:
            log.warning("procedure %s: commit not scheduled", spec.name, exc_info=True)

    def _run_scan(self, job: _Job, cancel: threading.Event) -> None:
        spec = job.spec
        assert job.span is not None
        t0, t1 = job.span
        try:
            loaded = self._load(spec.template_path)
            problems: list = []
            found = self._replay(spec, loaded, t0, t1, problems)
        except Exception as e:
            log.warning("procedure %s: window replay failed", spec.name, exc_info=True)
            job.outcomes.append(RunOutcome(spec.id, spec.name, job.run_id, "", "", t0,
                                           "failed", "error",
                                           error=f"{type(e).__name__}: {e}"))
            return
        if problems:
            # a hub gap in the history the triggers were replayed over: events in it
            # may be missing — say so instead of listing a quietly short report
            job.outcomes.append(RunOutcome(spec.id, spec.name, job.run_id, "", "", t0,
                                           "incomplete", "warning",
                                           error="incomplete data: triggers over the "
                                                 "missing span may be absent",
                                           problems=list(problems)))
        for ev, names in found:
            if cancel.is_set():
                break
            job.outcomes.append(self._execute(job, ev, tuple(names), cancel, t1, job.force))
        spans = loaded.handlers_for(SpanTrigger)
        if spans and not cancel.is_set():
            job.outcomes.append(self._execute(job, SpanEvent(t0, t1),
                                              tuple(h.name for h in spans), cancel, t1,
                                              True))

    def _series(self, spec: InstanceSpec, meta: ProcedureMeta, sink: str, key: str,
                t0: float, t1: float, problems: list) -> tuple:
        """``(t, v)`` of ``key`` over the window in the sink's unit; the resolver's
        problems (coverage it could not fetch) are appended to ``problems``."""
        got: list = []
        t, v = self._s.read_raw(key, t0, t1, got)
        for p in got:
            if p not in problems:
                problems.append(p)
        t = np.asarray(t, dtype=float)
        v = np.asarray(v, dtype=float)
        cv = self._convert(meta.sinks[sink]["unit"], self._source_unit_ro(key), v)
        if cv is None:
            raise ProcedureError(f"sink {sink!r}: units do not convert")
        return t, np.asarray(cv, dtype=float)

    def _replay(self, spec: InstanceSpec, loaded: LoadedProcedure, t0: float,
                t1: float, problems: "list | None" = None) -> list:
        """Every event the triggers would have produced over ``[t0, t1]`` — the same
        detectors as the live path over ``read_raw`` and the tag list — as
        ``[(event, [handler names])]`` sorted by event time. The reads' problems
        (hub gaps) go to ``problems``."""
        problems = [] if problems is None else problems
        window = (t0, t1)
        meta = loaded.meta
        found: OrderedDict = OrderedDict()

        def add(ev, name):
            k = dedupe_key(spec.id, ev)
            ent = found.setdefault(k, (ev, []))
            if name not in ent[1]:
                ent[1].append(name)

        edges = []
        series_cache: dict = {}

        def series(sink, key):
            if sink not in series_cache:
                series_cache[sink] = self._series(spec, meta, sink, key, t0, t1, problems)
            return series_cache[sink]

        for h in loaded.handlers:
            for trig in h.triggers:
                if isinstance(trig, (TagTrigger, RecordingTrigger)):
                    kind = trig.kind if isinstance(trig, TagTrigger) else "recording"
                    for tag in self._s.list_tags(kind, t0, t1):
                        if tag_matches(trig, tag) and in_project(tag, spec.project_id) \
                                and tag_fires(spec.id, tag, local=True, window=window,
                                              replay=True):
                            add(TagEvent(tag=tag, local=True, targeted=bool(targets(tag))),
                                h.name)
                elif isinstance(trig, ThresholdTrigger):
                    key = spec.bindings.get(trig.sink)
                    if not key or trig.sink not in meta.sinks:
                        continue
                    ts, vs = series(trig.sink, key)
                    for ev in ThresholdDetector(trig, key).feed_many(ts, vs):
                        if in_window(ev.t, window):
                            add(ev, h.name)
                elif isinstance(trig, EventTrigger) and trig.fn is not None:
                    edges.append((h.name, EdgeDetector(trig.fn, h.name)))
        if edges:
            stream: list = []
            seq = 0
            for tag in self._s.list_tags(None, t0, t1):
                if is_own(spec.id, tag) or not in_project(tag, spec.project_id) or \
                        not tag_fires(spec.id, tag, local=True, window=window, replay=True):
                    continue
                stream.append((float(tag.t), 0, seq,
                               TagEvent(tag=tag, local=True, targeted=bool(targets(tag)))))
                seq += 1
            for sink in meta.sinks:
                key = spec.bindings.get(sink)
                if not key:
                    continue
                ts, vs = series(sink, key)
                for tt, vv in zip(ts, vs, strict=True):
                    if math.isfinite(vv):
                        stream.append((float(tt), 1, seq, ReadingEvent(sink, key, float(tt),
                                                                       float(vv))))
                        seq += 1
            stream.sort(key=lambda x: (x[0], x[1], x[2]))
            params = self._params(spec, meta)
            last: dict = {}
            for _t, _o, _s, ev in stream:
                if isinstance(ev, ReadingEvent):
                    last[ev.sink] = (ev.t, ev.value)
                view = PredicateView(ev, params, dict(last))
                for name, edge in edges:
                    fire, key = edge.feed(view)
                    if fire:
                        add(PredicateEvent(source=ev, handler=name, key=key), name)
        return sorted(found.values(), key=lambda p: float(p[0].t))

    # ------------------------------------------------------------- state --
    def _compute_state(self, inst: _Inst) -> InstanceState:
        meta = inst.meta
        sinks = []
        for name, s in meta.sinks.items():
            key = str(inst.spec.bindings.get(name) or "")
            sinks.append({"name": name, "label": s["label"], "unit": s["unit"],
                          "required": s["required"], "key": key, "routed": bool(key)})
        required = sum(1 for s in sinks if s["required"])
        routed = sum(1 for s in sinks if s["required"] and s["routed"])
        window = self._window(inst)
        last = inst.last_result
        if self._paused:
            status = Status.PAUSED
        elif inst.current is not None:
            status = Status.RUNNING
        elif inst.queue:
            status = Status.QUEUED
        elif not inst.enabled:
            status = Status.DISABLED
        elif inst.untrusted:
            status = Status.UNTRUSTED
        elif inst.load_error or meta.error:
            status = Status.LOAD_ERROR
        elif routed < required:
            status = Status.UNROUTED
        elif window_closed(window, float(self._s.now())):
            status = Status.OUTSIDE_WINDOW
        elif last and last.get("result") in ("ok", "warning", "error", "interrupted"):
            status = Status(last["result"])
        else:
            status = Status.ARMED
        text = inst.status_text
        if status == Status.PAUSED:
            text = self._paused
        elif status == Status.DISABLED and inst.disabled_reason:
            text = inst.disabled_reason
        return InstanceState(
            id=inst.spec.id, name=inst.spec.name, status=status, status_text=text,
            enabled=inst.enabled, routed=routed, required=required, sinks=sinks,
            last_result=dict(last) if last else None, running=inst.current is not None,
            queued=len(inst.queue), skipped=len(inst.skipped),
            skipped_events=[dict(event_to_dict(sk.event), run_key=k)
                            for k, sk in inst.skipped.items()],
            orphaned=sorted(inst.orphaned), edited_blocks=sorted(inst.edited),
            multiple_headings=inst.multiple_headings,
            error=inst.load_error or meta.error or inst.error,
            disabled_reason=inst.disabled_reason, window=window,
            template_path=inst.spec.template_path,
            template_id=inst.spec.template_id or meta.id,
            manual_kinds=list(meta.manual_kinds))

    def _publish(self, inst: _Inst) -> None:
        st = self._compute_state(inst)
        with self._state_lock:
            self._states[inst.spec.id] = st
        for cb in list(self._callbacks):
            try:
                cb(inst.spec.id, st)
            except Exception:
                log.warning("procedures: state callback failed", exc_info=True)
        try:
            self._s.notify(inst.spec.id, st)
        except Exception:
            log.warning("procedures: notify failed", exc_info=True)


def _detected_by(trig, ev: ThresholdEvent) -> bool:
    """Whether threshold ``trig`` is the one that produced ``ev`` (an event logged
    without its trigger matches every threshold on its sink)."""
    if not isinstance(trig, ThresholdTrigger) or trig.sink != ev.sink:
        return False
    if ev.below is None and ev.above is None:
        return True
    return (trig.below == ev.below and trig.above == ev.above
            and float(trig.hold_s or 0.0) == float(ev.hold_s or 0.0))


def _result_of(rec: dict) -> dict:
    status = rec.get("status")
    result = rec.get("result")
    if status in ("interrupted", "cancelled"):
        result = "interrupted"
    return {"result": result, "status": status, "t": rec.get("ended") or rec.get("started"),
            "event_id": (rec.get("event") or {}).get("id"),
            "message": str(rec.get("error") or "")[-500:]}
