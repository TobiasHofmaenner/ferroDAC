"""ProcedureHost — the app side of procedures (DESIGN §18.4).

The Qt-free core (``ferrodac/procedures``) arms instances, matches triggers and runs
handlers; this host owns everything that needs the app:

* **The instances.** ``<project>/procedures/instances.json`` (``{id, name, template,
  file, params, watch, heading, doc, bindings}`` per instance) of the ACTIVE project.
  A project switch hands the runner the new project's instances; runs in flight
  finish against their own project. ``enabled`` and the run log are per machine and
  belong to the core's ``RunLog`` (``procedures/local.json``) — the host never writes
  that file, it only calls ``runner.set_enabled``.
* **The ports.** Each instance's sinks are projected onto the Dashboard as
  ``procedure`` sink ports; a route on one is handed back here and persisted in
  ``instances.json``, never in the layout.
* **The services.** The host implements the core's ``Services`` protocol. Reads go
  to ``app.resolver`` on the caller's (worker) thread; the GUI-owned services (tag
  upsert, tag listing, plot render, doc write, commit scheduling) hop to the GUI
  thread through the app's ``GuiBridge`` and raise ``Cancelled`` after shutdown.
* **The feeds.** Local tag changes (``tag_changed`` / ``tag_removed``) and hub
  arrivals (diffed on ``changed``) reach ``runner.feed_tag`` as copies; readings of
  the routed keys reach ``runner.feed_readings`` from a lossless worker-lane engine
  subscription (never the pipeline bus).
* **Trust.** The runner never asks; the host asks once per file (a QMessageBox with
  the path and its sha256) before the first exec and records the answer with
  ``contract.trust``.

The Procedures dock, the chart menu, the navigator and the control verbs are views
over this object; all its public methods run on the GUI thread unless noted.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
import time
import uuid
from dataclasses import replace

from qtpy.QtCore import QObject, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtWidgets import QMessageBox

from ..core import units
from ..core.projectlock import project_lock
from ..core.reserved import (READ_ONLY_TAG, RESERVED_KIND, is_reserved_project_id,
                             is_reserved_tag, is_reserved_tag_kind, lab_refusal)
from ..core.tag import (ORIGIN_PROCEDURE, SEVERITIES, Marker, color_for, is_movable,
                        split_refs)
from ..procedures import (Cancelled, InstanceSpec, ProcedureError, ProcedureRunner,
                          Status, contract, loader)
from ..procedures._files import atomic_write, sha256_file
from .docwrite import replace_retrying
from .tasks import GuiTimeout

log = logging.getLogger("ferrodac.procedures")

INSTANCES_FILE = "instances.json"
PAUSED_TEXT = "durable store disabled — procedures paused"
ERROR_KIND = "procedure-error"
GUI_TIMEOUT_S = 10.0         # a bridged tag upsert / tag listing
PLOT_TIMEOUT_S = 90.0        # ctx.plot waits this long on the render FIFO (§18.4)
DOC_TIMEOUT_S = 30.0         # ctx.report waits this long on the doc write
COMMIT_DEBOUNCE_MS = 5000    # procedure outputs → one commit per project per burst
RUN_WAIT_S = 900.0           # Build report / Run over window give up waiting after this
WAIT_SLICE_S = 0.25          # … and look at cancel / shutdown this often

STATUS_TEXT = {
    Status.PAUSED: "paused", Status.DISABLED: "off", Status.UNTRUSTED: "not trusted",
    Status.LOAD_ERROR: "load error", Status.UNROUTED: "unrouted", Status.ARMED: "armed",
    Status.RUNNING: "running", Status.QUEUED: "queued", Status.OK: "ok",
    Status.WARNING: "warning", Status.ERROR: "error",
    Status.INTERRUPTED: "interrupted", Status.OUTSIDE_WINDOW: "outside watch window",
}
STATUS_COLOR = {
    Status.PAUSED: "#6b7382", Status.DISABLED: "#6b7382", Status.UNTRUSTED: "#ffa94d",
    Status.LOAD_ERROR: "#ff6b6b", Status.UNROUTED: "#ffa94d", Status.ARMED: "#69db7c",
    Status.RUNNING: "#4dabf7", Status.QUEUED: "#74c0fc", Status.OK: "#69db7c",
    Status.WARNING: "#ffa94d", Status.ERROR: "#ff6b6b",
    Status.INTERRUPTED: "#ffa94d", Status.OUTSIDE_WINDOW: "#6b7382",
}

_CLOSED = object()           # a bridged call that found the host shut down
_NONE = object()             # _by_key: no such key


class WaitTimeout(ProcedureError):
    """A GUI-thread wait (``write_doc``, a plot) passed its deadline; the posted work
    was abandoned, but a doc change an open editor already took may still apply."""


class ImportConflict(ProcedureError):
    """``import_file``: a different file of that name is already in the project."""


def marker_copy(m) -> Marker:
    """A copy of a tag the runner may keep (its own lists and payload)."""
    return replace(m, payload=dict(m.payload or {}), projects=list(m.projects or []),
                   refs=list(getattr(m, "refs", None) or []))


def status_text(status) -> str:
    try:
        return STATUS_TEXT[Status(status)]
    except ValueError:
        return str(status)


def status_color(status) -> str:
    try:
        return STATUS_COLOR[Status(status)]
    except ValueError:
        return "#6b7382"


def _by_key(base: dict, ours: dict, theirs: dict) -> dict:
    """Three versions of a dict -> one: each key from the side that has changed it since
    ``base``, ours if both have."""
    out = {}
    for key in {**base, **ours, **theirs}:
        b, o, t = (side.get(key, _NONE) for side in (base, ours, theirs))
        value = t if o == b else o
        if value is not _NONE:
            out[key] = value
    return out


def normalise_watch(watch):
    """``"campaign"`` | ``"live"`` | ``{"t0": T, "t1": T | None}``; anything else is
    the default, ``"campaign"``."""
    if watch in ("campaign", "live"):
        return watch
    if isinstance(watch, dict) and watch.get("t0") is not None:
        try:
            t0 = float(watch["t0"])
            t1 = watch.get("t1")
            return {"t0": t0, "t1": float(t1) if t1 is not None else None}
        except (TypeError, ValueError):
            return "campaign"
    return "campaign"


class ProcedureHost(QObject):
    """See the module docstring. ``app`` is the MainWindow."""

    instances_changed = Signal()       # added / removed / renamed / project switched
    state_changed = Signal(str)        # an instance's runner state changed (pid)

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self._bridge = app._gui_bridge
        self._gui_thread = threading.current_thread()
        self._closed = False
        self._project = None
        self._entries: list = []           # instances.json entries (dicts), in order
        self._saved: dict = {}             # id -> entry, as last read from or written to it
        self._metas: dict = {}             # pid -> ProcedureMeta (ast, never exec'd)
        self._states: dict = {}            # pid -> InstanceState (GUI copy)
        self._lib_differs: dict = {}       # pid -> bool
        self._badges: dict = {}            # pid -> the routed badge last shown
        self._units: dict = {}             # source key -> unit (GUI snapshot)
        self._routed: frozenset = frozenset()
        self._applying = False             # re-applying bindings onto the dashboard
        self._seen: dict = {}              # tag id -> (version, deleted): hub diffing
        self._waits: set = set()           # threading.Events run threads wait on
        self._commit_timers: dict = {}     # project path -> (QTimer, [messages])
        self.docs = self._make_doc_service()
        self.runner = ProcedureRunner(self)

        dash = app.dashboard
        markers = dash.markers
        markers.tag_changed.connect(self._on_tag_changed)
        markers.tag_removed.connect(self._on_tag_removed)
        markers.changed.connect(self._diff_tags)
        dash.on_procedure_route = self._on_route
        dash.on_layout_imported = self._reapply_bindings
        dash.ports_changed.connect(self._on_ports_changed)
        dash.set_procedure_menu_provider(self.menu_entries)
        self._sub = app.engine.subscribe(self._on_readings, thread="worker",
                                         mode="lossless", name="procedures")
        if app.resolver is None:
            self.runner.set_paused(PAUSED_TEXT)
        self._refresh_units()
        self._mark_local_error_tags()
        self._seen = {m.id: (m.version, m.deleted) for m in markers.snapshot()}
        mgr = getattr(app, "_project_mgr", None)
        self.set_project(mgr.active if mgr is not None else None)

    def _make_doc_service(self):
        try:
            from .docs import DocWriteService
        except ImportError:                  # no QtWebEngine: no views to apply into
            log.info("procedures: doc views unavailable; report blocks write the file")
            return None
        return DocWriteService(self)

    # ------------------------------------------------------------ project --
    @property
    def project(self):
        return self._project

    @property
    def paused(self) -> bool:
        return self.app.resolver is None

    def instances_path(self, project=None) -> str:
        p = project or self._require_project()
        return os.path.join(loader.project_procedures_dir(p.path), INSTANCES_FILE)

    def set_project(self, project) -> None:
        """Follow the active project: drop the old instances' ports, load the new
        project's instances, project their ports (before any layout import's routes
        loop) and hand the runner the new set. Runs in flight are not cancelled."""
        entries = self._read_entries(project) if project is not None else []
        for e in self._entries:
            self.app.dashboard.remove_procedure_ports(e["id"])
        self._project = project
        self._entries = entries
        self._note_saved()
        self._metas = {}
        self._states = {pid: st for pid, st in self._states.items()
                        if any(e["id"] == pid for e in self._entries)}
        for e in self._entries:
            self._metas[e["id"]] = contract.load_metadata(self._abs(e))
        self._apply_ports()
        self._push_instances()
        self.runner.load_tags([marker_copy(m) for m in self.app.dashboard.markers.all()])
        self._refresh_library_state()
        self.instances_changed.emit()

    def refresh_project(self) -> None:
        """The project's span (or name) changed: hand the runner fresh specs."""
        if self._project is not None:
            self._push_instances()
            self.instances_changed.emit()

    def _read_entries(self, project) -> list:
        """The project's instances. A file of the wrong shape (not JSON, no instance
        list, an entry without an id or with wrongly typed fields) never raises: what
        can be read is used, the original is copied aside (``instances.json.bad-…``,
        so the next save does not lose it) and the status bar says so."""
        path = self.instances_path(project)
        problems: list = []
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return []
        except ValueError:
            data = None
            problems.append("it is not valid JSON")
        except OSError as exc:
            log.warning("procedures: unreadable %s — no instances loaded (the file is "
                        "left as it is)", path, exc_info=True)
            self._say(f"Procedures: {path} could not be read ({exc}) — no instances "
                      "loaded", 12000)
            return []
        raw = data.get("instances") if isinstance(data, dict) else data
        if data is not None and not isinstance(raw, list):
            problems.append("it holds no instance list")
        out = []
        for e in raw if isinstance(raw, list) else []:
            if not self._has_id(e):
                problems.append("an entry without an id was skipped")
                continue
            out.append(self._clean_entry(e, problems))
        if problems:
            self._set_aside(path, problems)
        return out

    @staticmethod
    def _has_id(e) -> bool:
        return isinstance(e, dict) and bool(e.get("id")) and isinstance(e["id"], (str, int))

    @staticmethod
    def _clean_entry(e: dict, problems: list) -> dict:
        """One instances.json entry with every field of the type the host expects
        (a wrongly typed field takes its default and is noted in ``problems``)."""
        pid = str(e["id"])

        def mapping(name: str) -> dict:
            v = e.get(name)
            if v is None:
                return {}
            if not isinstance(v, dict):
                problems.append(f"{pid}: {name} is not a mapping (reset)")
                return {}
            return v

        def text(name: str, default: str = "") -> str:
            v = e.get(name)
            if v is None or v == "":
                return default
            if not isinstance(v, (str, int, float)):
                problems.append(f"{pid}: {name} is not text (reset)")
                return default
            return str(v)

        return {
            "id": pid, "name": text("name", pid), "template": text("template"),
            "file": text("file"), "params": {str(k): v for k, v in
                                             mapping("params").items()},
            "watch": normalise_watch(e.get("watch", "campaign")),
            "heading": text("heading"), "doc": text("doc"),
            "bindings": {str(k): str(v) for k, v in mapping("bindings").items()
                         if isinstance(v, str) and v},
        }

    def _set_aside(self, path: str, problems: list) -> None:
        import shutil
        aside = f"{path}.bad-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            shutil.copy2(path, aside)
        except OSError:
            log.warning("procedures: could not copy %s aside", path, exc_info=True)
            aside = ""
        why = "; ".join(problems[:5]) + (" …" if len(problems) > 5 else "")
        log.warning("procedures: %s has the wrong shape (%s)%s", path, why,
                    f" — the original is kept as {aside}" if aside else "")
        self._say(f"Procedures: {os.path.basename(path)} had the wrong shape ({why})"
                  + (f" — the original is kept as {os.path.basename(aside)}"
                     if aside else ""), 15000)

    def _say(self, msg: str, ms: int = 8000) -> None:
        bar = getattr(self.app, "statusBar", None)
        if bar is not None:
            bar().showMessage(msg, ms)

    def _save_entries(self) -> None:
        """Write what was changed HERE since the file was last read or written into the
        file as it is now. A colleague's procedures and settings that git brought and we
        have not read yet (History ▸ Pull: not before the project is opened again) stay,
        and so do an open question of a merge (``_conflicts``) and what a later version
        wrote. A file that cannot be read now is left as it is, and the next save tries
        again."""
        if self._project is None:
            return
        path = self.instances_path()
        try:
            with project_lock(self._project.path).brief():
                doc = self._merged_with_file(path)
                atomic_write(path, json.dumps(doc, indent=1, sort_keys=True) + "\n")
        except OSError:
            log.warning("procedures: could not write %s", path, exc_info=True)
        else:
            self._note_saved()

    def _note_saved(self) -> None:
        self._saved = {e["id"]: copy.deepcopy(e) for e in self._entries}

    def _merged_with_file(self, path: str) -> dict:
        """``self._entries`` merged into what ``path`` holds, against what it held when we
        last read or wrote it (``_saved``); without such a file all of ours."""
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (FileNotFoundError, ValueError):
            doc = {}
        doc = doc if isinstance(doc, dict) else {"instances": doc}
        there, last = doc.get("instances"), self._saved
        if not isinstance(there, list):
            there, last = [], {}
        ours, out = {e["id"]: e for e in self._entries}, []
        for raw in there:
            if not self._has_id(raw):
                continue
            pid = str(raw["id"])
            mine, was = ours.pop(pid, None), last.get(pid, {})
            if mine is not None:
                theirs = {**raw, **self._clean_entry(raw, [])}
                raw = {**_by_key(was, mine, theirs),
                       **{k: _by_key(was.get(k, {}), mine[k], theirs[k])
                          for k in ("params", "bindings")}}
            elif was:
                continue                      # removed here
            out.append(raw)
        # not in the file: added here, or removed by a colleague (unless changed here)
        out += [e for pid, e in ours.items() if e != last.get(pid)]
        return {"version": 1, **doc, "instances": out}

    def _abs(self, entry: dict) -> str:
        """The absolute path of the procedure file an instance runs."""
        rel = entry.get("file") or ""
        if rel and self._project is not None:
            return os.path.join(self._project.path, *rel.split("/"))
        info = loader.find_template(entry.get("template") or "",
                                    self._project.path if self._project else None,
                                    sources=("project",))
        return info.path if info is not None else rel

    def _spec(self, e: dict) -> InstanceSpec:
        p = self._project
        span = None
        if p is not None:
            t0, t1 = p.span
            span = (t0, t1) if t0 else None
        return InstanceSpec(
            id=e["id"], name=e["name"], template_path=self._abs(e),
            template_id=e.get("template") or "", params=dict(e.get("params") or {}),
            watch=e.get("watch", "campaign"), heading=e.get("heading") or "",
            doc=e.get("doc") or "", bindings=dict(e.get("bindings") or {}),
            project_id=p.id if p is not None else "",
            project_path=p.path if p is not None else "",
            project_span=span, project_name=p.name if p is not None else "")

    def _push_instances(self) -> None:
        self.runner.set_instances([self._spec(e) for e in self._entries])
        self._update_routed()

    def _update_routed(self) -> None:
        self._routed = frozenset(k for e in self._entries
                                 for k in (e.get("bindings") or {}).values() if k)

    # ----------------------------------------------------------- queries --
    def entries(self) -> list:
        return [dict(e) for e in self._entries]

    def entry(self, pid: str) -> "dict | None":
        for e in self._entries:
            if e["id"] == pid:
                return e
        return None

    def _need(self, pid: str) -> dict:
        e = self.entry(pid)
        if e is None:
            raise ProcedureError(f"no procedure instance {pid!r}")
        return e

    def meta(self, pid: str):
        return self._metas.get(pid)

    def state(self, pid: str):
        st = self._states.get(pid)
        return st if st is not None else self.runner.state(pid)

    def path(self, pid: str) -> str:
        return self._abs(self._need(pid))

    def has_library(self, pid: str) -> bool:
        """Whether the user library (or the built-in set) has a procedure with this
        instance's ID, i.e. whether *Update from library* can do anything."""
        return loader.library_counterpart(self._abs(self._need(pid))) is not None

    def run_history(self, pid: "str | None" = None) -> list:
        """``[(run_key, record)]`` of this machine's run log for the active project
        (``pid``'s runs, or every instance's), oldest first."""
        return self.runner.run_history(self._require_project().path, pid)

    def library_differs(self, pid: str) -> bool:
        return bool(self._lib_differs.get(pid))

    def _refresh_library_state(self) -> None:
        out = {}
        for e in self._entries:
            try:
                out[e["id"]] = loader.library_differs(self._abs(e))
            except OSError:
                out[e["id"]] = False
        self._lib_differs = out

    def templates(self) -> list:
        """Every template this project can add, one per ID (project > library >
        built-in), read with ``ast`` only."""
        return loader.discover_templates(self._project.path if self._project else None)

    def sinks_info(self, pid: str) -> list:
        """``[{name, label, unit, required, key, source, derived}]`` — each declared
        sink with the source bound to it (its display name) and whether that source
        is derived (never stored: the badge turns amber)."""
        e = self._need(pid)
        meta = self._metas.get(pid)
        dash = self.app.dashboard
        out = []
        for name, s in (meta.sinks if meta is not None else {}).items():
            key = (e.get("bindings") or {}).get(name, "")
            src = dash._sources.get(key) if key else None
            out.append({"name": name, "label": s.get("label") or name,
                        "unit": s.get("unit") or "", "required": bool(s.get("required")),
                        "key": key, "source": (src.label if src is not None else key),
                        "derived": bool(key) and dash.is_derived_key(key)})
        return out

    def badge(self, pid: str) -> tuple:
        """``(text, amber, tooltip)`` for the routed badge: "2/3 routed", amber when a
        required sink is open or any sink is bound to a derived source."""
        sinks = self.sinks_info(pid)
        req = [s for s in sinks if s["required"]]
        routed = sum(1 for s in req if s["key"])
        derived = any(s["derived"] for s in sinks)
        lines = []
        for s in sinks:
            unit = f" [{s['unit']}]" if s["unit"] else ""
            if s["key"]:
                tail = s["source"] + ("  ⚠ derived — never stored, not readable"
                                      if s["derived"] else "")
            else:
                tail = "— not routed" + (" (required)" if s["required"] else "")
            lines.append(f"{s['label']}{unit} ← {tail}")
        total = len(req) if req else len(sinks)
        done = routed if req else sum(1 for s in sinks if s["key"])
        return (f"{done}/{total} routed", routed < len(req) or derived,
                "\n".join(lines) or "no sinks")

    def manual_kinds(self, pid: str) -> list:
        st = self.state(pid)
        kinds = list(getattr(st, "manual_kinds", []) or [])
        if not kinds:
            meta = self._metas.get(pid)
            kinds = list(meta.manual_kinds) if meta is not None else []
        return kinds

    def trigger_kinds(self) -> list:
        """``[(kind, label)]`` — the manual trigger kinds of ENABLED instances, labelled
        with the procedure names (for the tag dialog's Type list)."""
        out: dict = {}
        for e in self._entries:
            st = self.state(e["id"])
            if st is None or not st.enabled:
                continue
            for k in self.manual_kinds(e["id"]):
                out.setdefault(k, []).append(e["name"])
        return [(k, ", ".join(names)) for k, names in out.items()]

    def status_line(self, pid: str) -> str:
        st = self.state(pid)
        if st is None:
            return "loading…"
        return status_text(st.status) + (f" — {st.status_text}" if st.status_text else "")

    # -------------------------------------------------------- mutations --
    def _unique_name(self, base: str, skip: str = "") -> str:
        names = {e["name"] for e in self._entries if e["id"] != skip}
        if base not in names:
            return base
        n = 2
        while f"{base} {n}" in names:
            n += 1
        return f"{base} {n}"

    def add(self, template, name: "str | None" = None, *, trust=None) -> str:
        """Add an instance of ``template`` (a TemplateInfo or a template ID): copy the
        file and its report template into the project's ``procedures/`` and ask the
        trust question (``trust``: None asks, True trusts, False leaves it). The new
        instance starts disabled on this machine. Returns its id."""
        p = self._require_project()
        info = template
        if isinstance(template, str):
            info = loader.find_template(template, p.path)
            if info is None:
                raise ProcedureError(f"no procedure template {template!r}")
        if info.error:
            raise ProcedureError(f"{os.path.basename(info.path)}: {info.error}")
        path = loader.copy_into_project(info, p.path)
        meta = contract.load_metadata(path)
        pid = uuid.uuid4().hex
        rel = os.path.relpath(path, p.path).replace(os.sep, "/")
        entry = {"id": pid, "name": self._unique_name((name or meta.title or meta.id)
                                                       .strip() or meta.id),
                 "template": meta.id, "file": rel, "params": {}, "watch": "campaign",
                 "heading": "", "doc": "", "bindings": {}}
        self._entries.append(entry)
        self._metas[pid] = meta
        self._save_entries()
        self._apply_ports()
        self._push_instances()
        self._refresh_library_state()
        self.instances_changed.emit()
        self._decide_trust(path, trust)
        self._schedule_commit(p.path, f"procedure added: {entry['name']}")
        return pid

    def import_file(self, path: str, *, replace: bool = False):
        """Copy a procedure file from anywhere into the project's ``procedures/``;
        returns the TemplateInfo of the COPY (ready to ``add``). Refuses a file whose
        ID another project file already has (the add would pick that one), and raises
        ``ImportConflict`` when a different file of the same name is there — call
        again with ``replace=True`` to overwrite it (kept first as ``<name>.bak``)."""
        p = self._require_project()
        meta = contract.load_metadata(path)
        if meta.error:
            raise ProcedureError(f"{os.path.basename(path)}: {meta.error}")
        folder = loader.project_procedures_dir(p.path)
        dest = os.path.join(folder, os.path.basename(path))
        same = os.path.exists(dest) and os.path.samefile(path, dest)
        for other in self._project_files(folder):
            if os.path.normcase(other) == os.path.normcase(dest):
                continue
            if contract.load_metadata(other).id == meta.id:
                raise ProcedureError(
                    f"the project already has a procedure with ID {meta.id!r} "
                    f"({os.path.basename(other)}); change ID in "
                    f"{os.path.basename(path)} before importing it, or remove that "
                    "file from the project's procedures/ folder")
        if not same:                          # the .py and its report templates
            pairs = [(path, dest)] + [(src, os.path.join(folder, *rel.split("/")))
                                      for src, rel in loader.companion_files(path)]
            clash = [d for src, d in pairs
                     if os.path.isfile(d) and sha256_file(d) != sha256_file(src)]
            if clash and not replace:
                names = ", ".join(os.path.relpath(d, folder).replace(os.sep, "/")
                                  for d in clash)
                raise ImportConflict(
                    f"the project already has a different {names} — replace it with "
                    "the imported file? (each current file is kept as <name>.bak)")
            for d in clash:
                with open(d, "rb") as fh:
                    atomic_write(d + ".bak", fh.read())
            info = loader.TemplateInfo(id=meta.id, title=meta.title,
                                       doc=meta.docstring, path=path, source="import",
                                       sha=sha256_file(path), meta=meta)
            dest = loader.copy_into_project(info, p.path)
        dmeta = contract.load_metadata(dest)
        return loader.TemplateInfo(id=dmeta.id, title=dmeta.title, doc=dmeta.docstring,
                                   path=dest, source="project", sha=sha256_file(dest),
                                   error=dmeta.error, meta=dmeta)

    @staticmethod
    def _project_files(folder: str) -> list:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return []
        return [os.path.join(folder, n) for n in names
                if n.endswith(".py") and not n.startswith(("_", "."))
                and os.path.isfile(os.path.join(folder, n))]

    def remove(self, pid: str) -> None:
        """Drop the instance (cancels its run); its file stays in the project."""
        e = self._need(pid)
        self.runner.remove(pid)
        self.app.dashboard.remove_procedure_ports(pid)
        self._entries = [x for x in self._entries if x["id"] != pid]
        self._metas.pop(pid, None)
        self._states.pop(pid, None)
        self._save_entries()
        self._update_routed()
        self.instances_changed.emit()
        if self._project is not None:
            self._schedule_commit(self._project.path, f"procedure removed: {e['name']}")

    def update(self, pid: str, *, name=None, params=None, heading=None, doc=None,
               watch=None) -> None:
        """The ⚙ dialog: rename, params (``{name: value}`` overrides), heading, doc,
        watch window."""
        e = self._need(pid)
        if name is not None and name.strip():
            e["name"] = self._unique_name(name.strip(), skip=pid)
        if params is not None:
            e["params"] = dict(params)
        if heading is not None:
            e["heading"] = str(heading).strip()
        if doc is not None:
            e["doc"] = str(doc).strip()
        if watch is not None:
            e["watch"] = normalise_watch(watch)
        self._save_entries()
        self._apply_ports()
        self._push_instances()
        self.instances_changed.emit()
        if self._project is not None:
            self._schedule_commit(self._project.path, f"procedure settings: {e['name']}")

    def library_update_files(self, pid: str) -> list:
        """The project files *Update from library* would overwrite (relative to the
        project), for the question the dock asks first."""
        e = self._need(pid)
        lib = loader.library_counterpart(self._abs(e))
        if lib is None:
            return []
        proj = self._require_project()
        dest = loader.project_procedures_dir(proj.path)
        out = []
        for _src, rel in [(lib.path, os.path.basename(lib.path)),
                          *loader.companion_files(lib.path)]:
            path = os.path.join(dest, *rel.split("/"))
            if os.path.isfile(path):
                out.append(os.path.relpath(path, proj.path).replace(os.sep, "/"))
        return out

    def update_from_library(self, pid: str) -> list:
        """Copy the library's version of this procedure over the project's copy. Every
        project file it overwrites is kept first as ``<name>.bak`` beside it (and so
        lands in the boundary commit); returns those backups (project-relative)."""
        e = self._need(pid)
        lib = loader.library_counterpart(self._abs(e))
        if lib is None:
            raise ProcedureError("no library copy of this procedure")
        proj = self._require_project()
        backups = []
        for rel in self.library_update_files(pid):
            src = os.path.join(proj.path, *rel.split("/"))
            with open(src, "rb") as fh:
                atomic_write(src + ".bak", fh.read())
            backups.append(rel + ".bak")
        path = loader.copy_into_project(lib, proj.path)
        e["file"] = os.path.relpath(path, proj.path).replace(os.sep, "/")
        self._save_entries()
        self._reload(pid)
        self._schedule_commit(proj.path, f"procedure updated: {e['name']}")
        return backups

    def _reload(self, pid: str) -> None:
        """Re-read an instance's file (new sinks/params): the runner re-creates it
        (its enabled flag comes back from the run log; a run in flight finishes)."""
        e = self._need(pid)
        self._metas[pid] = contract.load_metadata(self._abs(e))
        self.runner.set_instances([self._spec(x) for x in self._entries
                                   if x["id"] != pid])
        self._apply_ports()
        self._push_instances()
        self._refresh_library_state()
        self.instances_changed.emit()

    # -------------------------------------------------------------- trust --
    def ask_trust(self, path: str) -> bool:
        """The trust question (once per file and content): the path, the companion
        templates the trust covers, and the bundle's sha256 (contract.bundle_sha)."""
        try:
            sha = contract.bundle_sha(path)
        except OSError:
            sha = "(unreadable)"
        companions = [rel for _src, rel in loader.companion_files(path)]
        also = ("\nwith " + ", ".join(companions)) if companions else ""
        ans = QMessageBox.question(
            self.app, "Trust and run this procedure?",
            "This procedure is Python code that runs with the full rights of "
            f"ferroDAC (no sandbox).\n\n{path}{also}\nsha256 {sha[:16]}…\n\n"
            "Trust and run it on this machine? You are asked again if the file or "
            "its report templates change.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return ans == QMessageBox.StandardButton.Yes

    def _decide_trust(self, path: str, trust) -> bool:
        if contract.is_trusted(path):
            return True
        if trust is None:
            trust = self.ask_trust(path)
        if trust:
            try:
                contract.trust(path)
            except OSError:
                log.warning("procedures: could not record trust for %s", path,
                            exc_info=True)
                return False
            return True
        return False

    def ensure_trusted(self, pid: str, trust=None) -> bool:
        return self._decide_trust(self.path(pid), trust)

    def trust(self, pid: str, trust=None) -> bool:
        """The card's *Trust…* (shown while the light says "not trusted"): ask the
        trust question for the file as it is now and, on yes, re-arm the instance so
        its automatic triggers run again without switching it off and on."""
        if not self.ensure_trusted(pid, trust):
            return False
        self._rearm_if_trusted(pid)
        return True

    def _rearm_if_trusted(self, pid: str) -> None:
        """The runner armed ``pid`` while its file was not trusted; now it is: arm it
        again (a bindings push re-arms without moving the "live" window's start)."""
        st = self.state(pid)
        if st is None or not st.enabled or st.status != Status.UNTRUSTED:
            return
        if contract.is_trusted(self.path(pid)):
            self.runner.set_bindings(pid, dict(self._need(pid).get("bindings") or {}))

    # ---------------------------------------------------------- enable/run --
    def set_enabled(self, pid: str, on: bool, *, trust=None) -> bool:
        """The card's active switch ("runs on this machine"). Enabling asks the trust
        question first; a refused trust leaves it off and returns False."""
        self._need(pid)
        if on and not self.ensure_trusted(pid, trust):
            return False
        self.runner.set_enabled(pid, bool(on))
        return True

    def unrouted_reason(self, pid: str) -> str:
        """Why ``pid`` cannot run yet for want of routing ("" when every required
        sink is routed) — the one routing check every run path and view uses."""
        e = self.entry(pid)
        meta = self._metas.get(pid)
        if e is None or meta is None or getattr(meta, "error", ""):
            return ""                         # a load error says so when it runs
        bound = e.get("bindings") or {}       # the host's own copy: current at once,
        missing = [n for n, s in meta.sinks.items()     # unlike the runner's state
                   if (s or {}).get("required") and not bound.get(n)]
        if not missing:
            return ""
        return (f"route its {len(missing)} required sink(s) first "
                "(Procedures dock)")

    def _check_runnable(self, pid: str, trust) -> None:
        """Every way to run an instance (▶ Run at…, Run over window…, Run again, the
        chart menu, ``procedure.run``) checks here: not paused, every required sink
        routed, the file trusted (asked last, so an unroutable run never asks)."""
        self._need(pid)
        if self.paused:
            raise ProcedureError(PAUSED_TEXT)
        why = self.unrouted_reason(pid)
        if why:
            raise ProcedureError(why)
        if not self.ensure_trusted(pid, trust):
            raise ProcedureError("not trusted on this machine")
        self._rearm_if_trusted(pid)

    def run_at(self, pid: str, t: float, *, trust=None) -> str:
        """▶ Run at… / the chart menu / ``procedure.run {t}``: place a trigger tag aimed
        at this instance at data time ``t`` (the core files it) and queue the run."""
        self._check_runnable(pid, trust)
        return self.runner.run_now(pid, t=float(t))

    def run_window(self, pid: str, t0: float, t1: float, *, trust=None) -> str:
        """Run over window…: replay [t0, t1] through the triggers, then on_span."""
        self._check_runnable(pid, trust)
        t0, t1 = float(t0), float(t1)
        if not (math.isfinite(t0) and math.isfinite(t1)) or t1 <= t0:
            raise ProcedureError("the window must have t0 < t1")
        return self.runner.run_now(pid, span=(t0, t1))

    def run_again(self, pid: str, event_id: "str | None" = None, *, trust=None) -> str:
        """Run again: the last (or the given, e.g. a skipped) event, bypassing dedupe."""
        self._check_runnable(pid, trust)
        if not event_id:
            st = self.state(pid)
            last = getattr(st, "last_result", None) or {}
            event_id = last.get("event_id")
        if not event_id:
            raise ProcedureError("nothing has run yet")
        return self.runner.rerun(pid, event_id)

    def resolve_edited(self, pid: str, block_id: str, replace_block: bool):
        self._need(pid)
        return self.runner.resolve_edited(pid, block_id, replace_block)

    def build_report(self, span: tuple, on_done, on_error=None):
        """**Build report** over ``span`` for every enabled instance, off the GUI
        thread; ``on_done([RunOutcome])`` on the GUI thread, or ``on_done(None)`` when
        the user cancelled it. Returns the Task (``cancel()`` stops waiting; None when
        it ran synchronously). The wait is cancellable and polls the shutdown flag, so
        neither a Cancel nor closing the app leaves a pool worker blocked."""
        if self.paused:
            raise ProcedureError(PAUSED_TEXT)
        span = (float(span[0]), float(span[1]))
        n = sum(1 for e in self._entries
                if getattr(self.state(e["id"]), "enabled", False))
        stop = threading.Event()              # a Cancel or a shutdown reaches the runner,
        box: dict = {}                        # which drops its queued scans (§18.4)

        def progress(k: int, total: int) -> None:
            ctx = box.get("ctx")
            if ctx is not None:
                ctx.progress(k / total if total else None,
                             f"{k} of {total} procedure(s) done")
        return self._run_waiting(
            lambda: self.runner.build_report(span, timeout=RUN_WAIT_S,
                                             cancelled=stop.is_set, progress=progress),
            on_done, on_error, title="Building the report",
            why="Procedures replay the campaign window",
            detail=f"waiting for {n} enabled procedure(s)",
            on_cancel=stop.set, ctx_box=box)

    def run_window_async(self, pid: str, t0: float, t1: float, on_done,
                         on_error=None, *, trust=None):
        """*Run over window…* from the card: queue the run (``run_window``, which may
        ask the trust question), then wait for its outcomes off the GUI thread.
        ``on_done([RunOutcome])``; ``on_done(None)`` when the wait was cancelled or
        timed out (the run itself goes on; the card shows its result)."""
        run_id = self.run_window(pid, t0, t1, trust=trust)
        return self._run_waiting(
            lambda: self.runner.wait_run(run_id, timeout=RUN_WAIT_S),
            on_done, on_error, title="Running over the window",
            why=f"{self._need(pid)['name']} replays the window", detail="")

    def _run_waiting(self, blocking, on_done, on_error, *, title: str, why: str,
                     detail: str, on_cancel=None, ctx_box: "dict | None" = None):
        """Run ``blocking()`` (a runner wait) on a DAEMON thread and wait for it from
        a cancellable task in short slices: a cancel (the task's ✕, or ``cancel()``
        on the returned Task) or a host shutdown ends the wait within a slice, and
        the daemon thread never keeps the process alive at exit. ``on_cancel()`` is
        called on a cancel or shutdown so the blocking call itself can stop (Build
        report drops its queued scans); ``ctx_box`` receives the task context under
        "ctx" so the blocking call can report progress."""
        from .tasks import TaskCancelled, run_task

        def work(ctx):
            if ctx_box is not None:
                ctx_box["ctx"] = ctx
            box: dict = {}
            done = threading.Event()

            def target() -> None:
                try:
                    box["value"] = blocking()
                except BaseException as exc:  # noqa: BLE001 — handed to the waiter
                    box["error"] = exc
                finally:
                    done.set()
            threading.Thread(target=target, name="procedure-wait", daemon=True).start()
            if detail:
                ctx.progress(None, detail)
            while not done.wait(WAIT_SLICE_S):
                if self._closed or ctx.cancelled:
                    if on_cancel is not None:
                        on_cancel()
                    if self._closed:
                        raise TaskCancelled()
                    return None
            if "error" in box:
                raise box["error"]
            return box.get("value")

        return run_task(work, on_done=on_done, on_error=on_error, title=title,
                        why=why, cancellable=True)

    def campaign_span(self) -> "tuple | None":
        p = self._project
        if p is None:
            return None
        t0, t1 = p.span
        if not t0:
            return None
        return (float(t0), float(t1) if t1 else time.time())

    # ------------------------------------------------------ chart menu --
    def menu_entries(self, t: float) -> list:
        """The chart's *Procedures ▸* entries for a right-click at data time ``t``:
        every instance with a manual trigger — enabled and routed ones place their
        trigger there, unrouted ones are greyed with the reason, disabled ones offer
        "Enable and run"."""
        out = []
        stamp = time.strftime("%H:%M:%S", time.localtime(t))
        for e in self._entries:
            pid = e["id"]
            if not self.manual_kinds(pid):
                continue
            st = self.state(pid)
            name = e["name"]
            why = self.unrouted_reason(pid)
            if self.paused:
                out.append((f"{name} — {PAUSED_TEXT}", False, PAUSED_TEXT, None))
            elif why:                            # before "Enable and run": an off AND
                out.append((f"{name} — unrouted", False, why, None))   # unrouted one
            elif st is None or not st.enabled:   # no state yet (just added): off, as
                # everywhere else — enabling one that is on changes nothing
                out.append((f"Enable and run: {name}", True,
                            f"Switch {name} on on this machine and place its trigger "
                            f"at {stamp}", lambda t, pid=pid: self._enable_and_run(pid, t)))
            else:
                out.append((name, True, f"Place {name}'s trigger here ({stamp})",
                            lambda t, pid=pid: self._menu_run(pid, t)))
        return out

    def _menu_run(self, pid: str, t: float) -> None:
        try:
            self.run_at(pid, t)
        except ProcedureError as exc:
            self.app.statusBar().showMessage(f"Procedure not run: {exc}", 8000)

    def _enable_and_run(self, pid: str, t: float) -> None:
        if not self.set_enabled(pid, True):
            self.app.statusBar().showMessage("Procedure not enabled (not trusted)", 6000)
            return
        self._menu_run(pid, t)

    # --------------------------------------------------- navigator rows --
    def navigator_rows(self) -> list:
        rows = []
        for e in self._entries:
            path = self._abs(e)
            rows.append((f"{e['name']}  ·  {self.status_line(e['id'])}",
                         {"t": "procedure", "id": e["id"], "path": path},
                         f"{e.get('template') or ''} — {path}"))
        return rows

    # ------------------------------------------------------------- ports --
    def _apply_ports(self) -> None:
        """Project every instance's sinks onto the dashboard and make the dashboard's
        routes into them equal the instances' bindings."""
        dash = self.app.dashboard
        for e in self._entries:
            meta = self._metas.get(e["id"])
            dash.add_procedure_ports(e["id"], e["name"],
                                     meta.sinks if meta is not None else {})
        self._reapply_bindings()

    def _reapply_bindings(self) -> None:
        dash = self.app.dashboard
        want = {}
        for e in self._entries:
            for sink, key in (e.get("bindings") or {}).items():
                if key:
                    want[dash.procedure_sink_key(e["id"], sink)] = key
        have = dash.procedure_bindings()
        self._applying = True
        try:
            for sk, src in have.items():
                if want.get(sk) != src and sk in dash._sinks:
                    dash.set_route(src, sk, False)
            for sk, src in want.items():
                if have.get(sk) != src and sk in dash._sinks:
                    dash.set_route(src, sk, True, push=False)
        finally:
            self._applying = False

    def _on_route(self, pid: str, sink: str, source_key) -> None:
        """A route on one of our sinks (the Sources panel, ``layout.route``, a layout
        import): persist it in the instance and hand the runner the new bindings."""
        if self._applying:
            return
        e = self.entry(pid)
        if e is None:
            return
        b = dict(e.get("bindings") or {})
        if source_key:
            b[sink] = source_key
        else:
            b.pop(sink, None)
        if b == e.get("bindings"):
            return
        e["bindings"] = b
        self._save_entries()
        self.runner.set_bindings(pid, b)
        self._update_routed()
        self.state_changed.emit(pid)

    def _on_ports_changed(self) -> None:
        if self._closed:                      # a teardown never rewrites instances.json
            return
        self._refresh_units()
        self.runner.refresh_units()           # the live unit cache asks again too
        changed = [] if self._applying else self._adopt_routes()
        if changed:
            self._save_entries()
            for pid in changed:
                self.runner.set_bindings(pid, self._need(pid)["bindings"])
            self._update_routed()
        for e in self._entries:                 # a source renamed / came and went:
            badge = self.badge(e["id"])         # repaint only cards whose badge moved
            if self._badges.get(e["id"]) != badge or e["id"] in changed:
                self._badges[e["id"]] = badge
                self.state_changed.emit(e["id"])

    def _adopt_routes(self) -> list:
        """Fold the dashboard's routes into the instances' bindings; returns the ids
        whose bindings changed. The stored bindings are MERGED, never replaced: only
        a sink with a projected port takes the dashboard's state, and a binding of a
        sink without a port is kept — its file may not parse right now (a syntax
        error, a missing file) and the binding must survive until it does. A binding
        is dropped only when the file loaded cleanly and no longer declares the sink.
        """
        dash = self.app.dashboard
        snap = dash.procedure_bindings()
        changed = []
        for e in self._entries:
            meta = self._metas.get(e["id"])
            if meta is None or getattr(meta, "error", ""):
                continue                      # unreadable file: leave its bindings be
            old = dict(e.get("bindings") or {})
            b = dict(old)
            for sink in list(b):
                if sink not in meta.sinks:
                    b.pop(sink)               # the file dropped that sink
            for sink in meta.sinks:
                sk = dash.procedure_sink_key(e["id"], sink)
                if sk not in dash._sinks:
                    continue                  # no port (yet): keep what is stored
                key = snap.get(sk)
                if key:
                    b[sink] = key
                else:
                    b.pop(sink, None)
            if b != old:
                e["bindings"] = b
                changed.append(e["id"])
        return changed

    def _refresh_units(self) -> None:
        self._units = {p.key: p.unit or "" for p in self.app.dashboard.source_ports()}

    # ------------------------------------------------------------- feeds --
    # Campaign events (core.reserved) never reach the runner: no procedure sees,
    # fires on or replays one (the model's all() leaves them out of the seed too).
    def _on_tag_changed(self, mid: str) -> None:
        m = self.app.dashboard.markers.raw(mid)
        if m is None or self._closed or is_reserved_tag(m):
            return
        self._seen[mid] = (m.version, m.deleted)
        self.runner.feed_tag(marker_copy(m), local=True, removed=bool(m.deleted))

    def _on_tag_removed(self, mid: str) -> None:
        m = self.app.dashboard.markers.raw(mid)
        if m is None or self._closed or is_reserved_tag(m):
            return
        self._seen[mid] = (m.version, m.deleted)
        self.runner.feed_tag(marker_copy(m), local=True, removed=True)

    def _diff_tags(self) -> None:
        """Hub arrivals (``upsert`` emits only ``changed``): feed what changed since
        the last look as NON-local copies — they index and orphan, never fire."""
        if self._closed:
            return
        for m in self.app.dashboard.markers.snapshot():
            v = (m.version, m.deleted)
            if self._seen.get(m.id) != v:
                self._seen[m.id] = v
                if is_reserved_tag(m):
                    continue
                self.runner.feed_tag(marker_copy(m), local=False, removed=bool(m.deleted))

    def _on_readings(self, batch) -> None:
        """Engine worker lane (lossless): the routed keys' readings → the runner."""
        keys = self._routed
        if not keys or self._closed:
            return
        out = [(r.key, r.t, r.value, r.status == 0 and not r.partial)
               for r in batch if r.key in keys]
        if out:
            self.runner.feed_readings(out)

    def _mark_local_error_tags(self) -> None:
        """Procedure error tags are local-only; the mark is per session, so re-mark
        the ones already in the catalog."""
        markers = self.app.dashboard.markers
        for m in markers.snapshot():
            if m.kind == ERROR_KIND and m.origin_kind == ORIGIN_PROCEDURE:
                markers.mark_local_only(m.id)

    # ---------------------------------------------------------- services --
    # Called by the runner from ITS threads (DESIGN §18.4 "Execution").
    def now(self) -> float:
        return time.time()

    def read_raw(self, key: str, t0: float, t1: float, problems: list) -> tuple:
        r = self.app.resolver
        if r is None:
            raise ProcedureError(PAUSED_TEXT)
        return r.read_raw(key, t0, t1, strict=True, problems=problems)

    def coverage(self, key: str) -> list:
        r = self.app.resolver
        if r is None:
            return []
        return list(r.coverage(key))

    def source_unit(self, key: str) -> str:
        return self._units.get(key, "")

    def upsert_tag(self, spec: dict) -> str:
        return self._gui(lambda: self._upsert_tag(dict(spec)))

    def list_tags(self, kind, t0, t1) -> list:
        def pick():
            return [marker_copy(m) for m in self.app.dashboard.markers.all()
                    if (kind is None or m.kind == kind)
                    and (t0 is None or m.t >= t0) and (t1 is None or m.t <= t1)]
        return self._gui(pick)

    def render_plot(self, job) -> str:
        return str(self._wait_gui(lambda box, ev: self._start_plot(job, box, ev),
                                  PLOT_TIMEOUT_S, job.cancel, "the plot"))

    def write_doc(self, path: str, mutate, what: str = "the report"):
        """Apply ``mutate(text) -> (new_text, outcome)`` to the doc at ``path`` through
        the GUI-thread doc service (inside an open editor, or the file); ``what``
        names the wait in its errors (``WaitTimeout`` past ``DOC_TIMEOUT_S``)."""
        return self._wait_gui(lambda box, ev: self._start_doc(path, mutate, box, ev),
                              DOC_TIMEOUT_S, None, what)

    def schedule_commit(self, project_path: str, message: str) -> None:
        if self._closed:
            return
        if threading.current_thread() is self._gui_thread:
            self._schedule_commit(project_path, message)
        else:
            self._bridge.post(lambda: self._schedule_commit(project_path, message))

    def notify(self, pid: str, state) -> None:
        if self._closed:
            return
        if threading.current_thread() is self._gui_thread:
            self._on_state(pid, state)
        else:
            self._bridge.post(lambda: self._on_state(pid, state))

    def log(self, level, msg: str) -> None:
        lvl = level if isinstance(level, int) else \
            logging.getLevelName(str(level).upper())
        log.log(lvl if isinstance(lvl, int) else logging.INFO, "%s", msg)

    # -- the bridge ------------------------------------------------------------
    def _gui(self, fn, timeout: float = GUI_TIMEOUT_S):
        """Run ``fn`` on the GUI thread and return its result; ``Cancelled`` once the
        host is shut down (DESIGN §18.4: bridge calls after shutdown raise)."""
        if self._closed:
            raise Cancelled()
        if threading.current_thread() is self._gui_thread:
            return fn()

        def guarded():
            return _CLOSED if self._closed else fn()
        try:
            out = self._bridge.post_and_wait(guarded, timeout=timeout, reraise=True)
        except GuiTimeout as exc:
            if self._closed:
                raise Cancelled() from exc
            raise ProcedureError(f"the app did not answer: {exc}") from exc
        if out is _CLOSED:
            raise Cancelled()
        return out

    def _wait_gui(self, start, timeout: float, cancel, what: str):
        """Post ``start(box, ev)`` to the GUI thread and wait (cancellable) until it
        sets ``ev``; ``box`` carries ``value`` or ``error``."""
        if self._closed:
            raise Cancelled()
        box: dict = {}
        ev = threading.Event()
        self._waits.add(ev)
        try:
            if threading.current_thread() is self._gui_thread:
                raise ProcedureError(f"{what} cannot be waited for on the GUI thread")
            self._bridge.post(lambda: start(box, ev))
            deadline = time.monotonic() + timeout
            while not ev.wait(0.1):
                if self._closed:
                    box["cancelled"] = True
                    raise Cancelled()
                if cancel is not None and cancel.is_set():
                    box["cancelled"] = True
                    self._bridge.post(lambda: self._abandon(box))
                    raise Cancelled()
                if time.monotonic() > deadline:
                    box["cancelled"] = True
                    self._bridge.post(lambda: self._abandon(box))
                    raise WaitTimeout(f"{what} was not done within {timeout:g} s")
            if self._closed and "value" not in box:
                raise Cancelled()
            if "error" in box:
                err = box["error"]
                if isinstance(err, BaseException):
                    raise err
                raise ProcedureError(str(err))
            return box.get("value")
        finally:
            self._waits.discard(ev)

    @staticmethod
    def _abandon(box: dict) -> None:
        job = box.get("job")
        if job is not None:
            job["cancelled"] = True          # still queued → dropped; running → ignored

    def _on_state(self, pid: str, state) -> None:
        if self._closed:
            return
        self._states[pid] = state
        self.state_changed.emit(pid)

    # -- GUI-side service bodies -------------------------------------------------
    def _upsert_tag(self, spec: dict) -> str:
        """A procedure's tag write (``ctx.tag``, a trigger tag, an error tag). A
        ProcedureError for the campaign-event kind, a campaign event's id or a
        filing under the Lab (``core.reserved``): procedures never write those."""
        markers = self.app.dashboard.markers
        projs, refs = split_refs(list(spec.get("refs") or []))
        for p in spec.get("projects") or []:
            if p and p not in projs:
                projs.append(p)
        kind = str(spec.get("kind") or "result")
        if is_reserved_tag_kind(kind):
            raise ProcedureError(RESERVED_KIND)
        if markers.is_read_only(str(spec["id"])):
            raise ProcedureError(READ_ONLY_TAG)
        if any(is_reserved_project_id(p) for p in projs):
            raise ProcedureError(lab_refusal("curated"))
        sev = str(spec.get("severity") or "info")
        sev = sev if sev in SEVERITIES else "info"
        origin = str(spec.get("origin_kind") or ORIGIN_PROCEDURE)
        cur = markers.raw(spec["id"])
        t_end = spec.get("t_end")
        m = Marker(id=str(spec["id"]), t=float(spec["t"]), kind=kind,
                   label=str(spec.get("label") or ""),
                   comment=str(spec.get("comment") or ""), color=color_for(kind, sev),
                   t_end=None if t_end is None else float(t_end),
                   origin_kind=origin, origin_id=str(spec.get("origin_id") or ""),
                   severity=sev,
                   payload={str(k): str(v) for k, v in (spec.get("payload") or {}).items()},
                   projects=projs, refs=refs)
        m.immutable = not is_movable(m)
        m.version = (cur.version + 1) if cur is not None else 1
        if spec.get("local"):
            markers.mark_local_only(m.id)     # before the publish tag_changed triggers
        markers.upsert_local(m)
        return m.id

    def _start_plot(self, job, box: dict, ev: threading.Event) -> None:
        def done(files) -> None:
            if box.get("cancelled"):
                ev.set()
                return
            if not files:
                why = (box.get("job") or {}).get("error")   # §22 I-16: hub data missing
                box["error"] = (f"the plot could not be rendered: {why}" if why
                                else "the plot could not be rendered (see the log)")
            else:
                src = files[0]["abspath"]
                try:
                    if os.path.abspath(src) != os.path.abspath(job.dest_path):
                        replace_retrying(src, job.dest_path)   # Windows: held open
                    box["value"] = job.dest_path
                except OSError as exc:
                    box["error"] = f"the plot could not be saved: {exc}"
            ev.set()

        if box.get("cancelled") or self._closed:
            ev.set()
            return
        try:
            dest_dir = os.path.dirname(job.dest_path)
            if job.panel:
                panel = self._find_panel(job.panel)
                # §22 I-16: a plot that could be incomplete fails ctx.plot (no
                # report embeds it silently), also past the deadline
                box["job"] = self.app._render_offscreen(
                    [panel], job.t0, job.t1, dest_dir, None, done,
                    label="Procedure plot", partial_ok=False)
            else:
                panel = self._build_plot_panel(job)
                keys = list(job.keys)
                box["job"] = self.app._render_offscreen(
                    [panel], job.t0, job.t1, dest_dir, None, done, prebuilt=True,
                    sources=lambda: keys, label="Procedure plot", partial_ok=False)
        except Exception as exc:  # noqa: BLE001 — handed to the run, which reports it
            box["error"] = exc if isinstance(exc, ProcedureError) else \
                ProcedureError(f"{type(exc).__name__}: {exc}")
            ev.set()

    def _find_panel(self, ref: str):
        dash = self.app.dashboard
        panel = dash.panel(ref)
        if panel is None:
            panel = next((p for p in dash.panels()
                          if getattr(p, "title", "") == ref), None)
        if panel is None or getattr(panel, "export_item", None) is None \
                or panel.export_item() is None:
            raise ProcedureError(f"no chart {ref!r} on the dashboard")
        return panel

    def _build_plot_panel(self, job):
        """A bare chart for ``ctx.plot`` (GUI thread): one curve per captured source
        key (named by the sinks, in the SOURCE's unit — the chart converts within one
        dimension), the threshold lines and the event marks."""
        import pyqtgraph as pg
        from qtpy.QtCore import Qt

        from .panels import PANEL_TYPES
        from .workspace import SourcePort
        dash = self.app.dashboard
        panel = PANEL_TYPES["chart"][1]()
        panel.panel_id = os.path.splitext(os.path.basename(job.dest_path))[0]
        panel.set_display_name(job.title or "")
        panel.set_gap_provider(getattr(dash, "_gap_provider", None))
        panel.attach_session(dash.clock, dash.markers)
        if job.log_y is not None:
            panel.apply_config({"logy": bool(job.log_y)})
        try:
            for i, key in enumerate(job.keys):
                name = job.names[i] if i < len(job.names) else key
                sink_unit = job.units[i] if i < len(job.units) else ""
                src = dash._sources.get(key)
                unit = (src.unit if src is not None else "") or self._units.get(key) \
                    or sink_unit
                sp = SourcePort(key, name, "float", unit, "", "procedure")
                if not panel.add_source(key, sp):
                    raise ProcedureError(
                        f"one chart owns one dimension: {name} ({unit}) does not fit "
                        f"{panel.display_unit}")
            sink_unit = next((u for u in job.units if u), "")
            disp = panel.display_unit
            logy = bool(getattr(panel, "_logy", False))
            dash_pen = pg.mkPen("#ffa94d", width=1, style=Qt.PenStyle.DashLine)
            for h in job.hlines:
                v = float(h)
                if sink_unit and disp and units.dimensionality(sink_unit) is not None:
                    cv = units.convert(v, sink_unit, disp)
                    v = float(cv) if cv is not None else v
                if logy:
                    if v <= 0:
                        continue
                    v = math.log10(v)
                panel.plot.addItem(pg.InfiniteLine(pos=v, angle=0, pen=dash_pen))
            mark_pen = pg.mkPen("#9aa4b2", width=1, style=Qt.PenStyle.DotLine)
            for t in job.marks:
                panel.plot.addItem(pg.InfiniteLine(pos=float(t), angle=90, pen=mark_pen))
        except BaseException:
            panel.deleteLater()
            raise
        return panel

    def _start_doc(self, path: str, mutate, box: dict, ev: threading.Event) -> None:
        if box.get("cancelled") or self._closed:
            ev.set()
            return

        def done(outcome) -> None:
            box["value"] = outcome
            ev.set()

        def failed(exc) -> None:
            box["error"] = exc
            ev.set()

        if self.docs is None:
            from .docwrite import write_doc_file
            try:
                done(write_doc_file(path, mutate))
            except Exception as exc:  # noqa: BLE001 — handed to the run
                failed(exc)
            return
        self.docs.write(path, mutate, done, failed,
                        cancelled=lambda: bool(box.get("cancelled")) or self._closed)

    def _schedule_commit(self, project_path: str, message: str) -> None:
        """A boundary commit of THAT project (never "the active one"), debounced per
        project so a run's tags, plot and block land in one commit."""
        if self._closed or not project_path:
            return
        slot = self._commit_timers.get(project_path)
        if slot is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(COMMIT_DEBOUNCE_MS)
            slot = (timer, [])
            self._commit_timers[project_path] = slot
            timer.timeout.connect(lambda path=project_path: self._commit_now(path))
        slot[1].append(message)
        slot[0].start()

    def _commit_now(self, project_path: str) -> None:
        slot = self._commit_timers.get(project_path)
        msgs = list(slot[1]) if slot is not None else []
        if slot is not None:
            slot[1].clear()
        ops = getattr(self.app, "_git_ops", None)
        if ops is None or not msgs:
            return
        msg = msgs[0] if len(msgs) == 1 else f"{msgs[0]} (+{len(msgs) - 1} more)"
        ident = getattr(self.app, "_git_identity", None)
        sync = getattr(self.app, "_project_sync", None)   # a hub project publishes the

        def done(sha, _err, path=project_path):           # run's plot + block + tags
            if sha and sync is not None:
                sync.after_commit_path(path)
        ops.commit(project_path, msg, author=ident() if ident is not None else None,
                   on_done=done)

    # ----------------------------------------------------------- lifecycle --
    def _require_project(self):
        if self._project is None:
            raise ProcedureError("no active project")
        return self._project

    def shutdown(self, timeout: float = 2.0) -> None:
        """Stop the runner (cancels every run, joins about ``timeout`` s, marks
        stragglers interrupted), release every waiting run thread and drop the feeds.
        Later bridged calls raise ``Cancelled``. Idempotent."""
        if self._closed:
            return
        self._closed = True
        for ev in list(self._waits):
            ev.set()
        try:
            self._sub()                       # unsubscribe the engine lane
        except (RuntimeError, ValueError):
            log.debug("procedures: engine subscription already gone", exc_info=True)
        dash = self.app.dashboard
        dash.on_procedure_route = None
        dash.on_layout_imported = None
        for timer, _msgs in self._commit_timers.values():
            timer.stop()
        self.runner.shutdown(timeout=timeout)
