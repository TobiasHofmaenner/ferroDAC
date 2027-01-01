"""build_control_surface(app) — register the app's functions as control-surface verbs.

The app-side adapter that turns MainWindow / model methods into the self-describing
command/query surface an external connector drives. GUI-mutating verbs are wrapped in
`GuiBridge.post_and_wait` so they run on the GUI thread and return a result to the
(threadpool) caller — or a `ControlTimeout` when the GUI is stalled past the timeout
(never a silent null; a call that hadn't started is cancelled, not run late);
`device.set_sink` deliberately runs OFF the GUI thread (it uses
`manager.write_sync`, which may block on device I/O). This is the cheap-tier spike set —
devices, layout, projects, replay, tags, hub — reusing methods that already exist.
"""

from __future__ import annotations

import base64
import binascii
import math
import os
import time
import uuid

from ..core.control import ControlError, ControlSurface, ControlTimeout
from ..core.interaction import AnswerRefused
from ..core.media import MediaError
from ..core.reading import status_text
from ..core.reserved import (READ_ONLY_TAG, RESERVED_KIND, ReservedProjectError,
                             is_reserved_project_id, is_reserved_tag_kind, lab_refusal)
from ..core.sinkvalue import SinkValueError
from ..core.tag import (RECORDING, REF_DIMS, REF_PROJECT, SAMPLE_KIND, SEVERITIES,
                        marker_to_dict)
from .arrangement_actions import Refused as ArrangementRefused
from .arrangement_chip import API_RESET_REACH, API_SAVE_AS_REACH, API_SHARE_REACH
from .decideverbs import register_decide_verbs
from .tasks import GuiTimeout


# The photo categories a companion (phone) upload can be filed under — a fixed,
# closed set ('generic' is the catch-all). Shared with the companion server.
MEDIA_CATEGORIES = ("setup", "sample", "result", "generic")

RUNS_CAP = 1000              # procedure.runs answers at most this many records


# -- serializers (verbs must return JSON-able results) ----------------------
def _dev_dict(d) -> dict:
    status = getattr(d.status, "value", None) or str(getattr(d, "status", ""))
    return {
        "instance_id": d.instance_id, "uuid": getattr(d, "uuid", None),
        "name": d.name, "driver": d.driver, "status": status,
        "sources": [{"id": s.id, "name": s.name, "unit": s.unit} for s in d.sources],
        "sinks": [{"id": s.id, "name": s.name,
                   "kind": getattr(s.kind, "value", str(s.kind))} for s in d.sinks],
    }


def _source_port_dict(sp) -> dict:
    """Serialize a SourcePort (workspace.py) for the source catalog."""
    return {"key": sp.key, "name": sp.name, "dtype": sp.dtype, "unit": sp.unit,
            "origin": sp.origin, "kind": sp.kind, "online": bool(sp.online)}


def _sink_dict(sp) -> dict:
    """Serialize a device CONTROL SinkPort (workspace.py) for the unified sink catalog. A local
    and a remote sink look identical — 'location' is the only tell, and you set them the SAME
    way (sink.set {key, value}); the dashboard routes a remote write over the hub."""
    return {"key": sp.key, "name": sp.name, "dtype": sp.dtype, "unit": sp.unit,
            "device": sp.origin, "location": "remote" if sp.remote else "local",
            "online": bool(sp.online), "min": sp.smin, "max": sp.smax}


def _reading_value(dtype: str, reading):
    """JSON-safe current value for a source, keyed off its declared dtype: a scalar
    (float/bool) is coerced to a plain number/bool (a numpy scalar isn't JSON-able);
    a trace/image payload isn't JSON-able so we return a {'type': dtype} descriptor,
    never the raw Reading.value. A missing reading yields None."""
    if reading is None:
        return None
    val = reading.value
    if dtype == "bool":
        try:
            return bool(val)
        except Exception:                        # noqa: BLE001
            return {"type": "bool"}
    if dtype == "float":
        try:
            v = float(val)
        except (TypeError, ValueError):
            return {"type": "float"}
        # JSON has no NaN/Infinity, and Starlette's JSONResponse uses allow_nan=False
        # (a raw NaN would 500 the whole response) — a non-finite reading reads as null.
        return v if math.isfinite(v) else None
    return {"type": dtype or "unknown"}          # trace / image / action / unknown


def _reading_status(reading):
    """A reading's status as a JSON int (a numpy int isn't JSON-able); None before
    the first reading, or for a status a driver returned that is not an integer."""
    try:
        return int(reading.status) if reading is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _active_project(app):
    """The active Project, or a ControlError if there's none."""
    pm = getattr(app, "_project_mgr", None)
    project = getattr(pm, "active", None) if pm is not None else None
    if project is None:
        raise ControlError("no active project")
    return project


def _doc_path(project, name: str) -> str:
    """Resolve a doc name/relpath to an absolute path INSIDE the project folder,
    raising a ControlError on any '..' / absolute / symlink escape (realpath-based)."""
    base = os.path.realpath(project.path)
    target = os.path.realpath(os.path.join(base, name))
    if target != base and not target.startswith(base + os.sep):
        raise ControlError(f"path escapes project: {name!r}")
    return target


def _json_scalar(v):
    """Coerce an option/choice value to a strictly JSON-able scalar — a driver could
    stash a non-str/number/bool (or numpy scalar) as an option value; never leak it raw."""
    return v if isinstance(v, (str, int, float, bool)) or v is None else str(v)


def _option_dict(o) -> dict:
    """Serialize a device configuration Option — schema + current value (choice/text/
    secret). A SECRET's value is masked ('***'): keys/passwords never cross the control
    surface in the clear (config_set can still WRITE a secret — it is write-only)."""
    kind = getattr(o, "kind", "choice")
    val = "***" if kind == "secret" and o.value else o.value
    return {"key": o.key, "name": o.name, "kind": kind,
            "value": _json_scalar(val),
            "choices": [[_json_scalar(c[0]), c[1]] for c in (o.choices or ())]}


def _project_dict(project) -> dict:
    """Serialize a Project — meta + on-disk location, all primitives (no Enum/Path/QObject)."""
    return {"id": project.id, "name": project.name, "path": project.path,
            "description": project.description, "is_hub": bool(project.is_hub),
            "git_remote": project.git_remote, "version": int(project.version),
            "created": project.meta.get("created", ""),
            "modified": project.meta.get("modified", ""),
            # the campaign span (DESIGN §8.3): unix seconds, span_t1 null while the
            # campaign is still running, both null when never set; span = for humans
            "span_t0": project.span[0], "span_t1": project.span[1],
            "span": project.span_text}


def _project_by_id(app, pid: str):
    """The tracked project with id `pid`, or a ControlError (also the None-manager
    guard). The Lab (``core.reserved``) is refused by name: this version never opens
    or changes it."""
    if is_reserved_project_id(str(pid)):
        raise ControlError(lab_refusal("opened or changed"))
    pm = getattr(app, "_project_mgr", None)
    proj = pm.get(str(pid)) if pm is not None else None
    if proj is None:
        raise ControlError(f"no such project: {pid!r}")
    return proj


def _target_project(app, p: dict):
    """The project named by payload['id'], or the active one when 'id' is omitted."""
    pid = p.get("id")
    return _project_by_id(app, pid) if pid else _active_project(app)


def _tag_add_fields(p: dict) -> dict:
    """tag.add's optional fields (kind, severity, t_end, payload, refs), validated."""
    kw: dict = {}
    if p.get("kind"):
        kw["kind"] = str(p["kind"])
        if is_reserved_tag_kind(kw["kind"]):
            raise ControlError(f"tag.add: {RESERVED_KIND}")
    if "severity" in p:
        sev = str(p["severity"])
        if sev not in SEVERITIES:
            raise ControlError(f"tag.add: bad severity {sev!r} (one of {list(SEVERITIES)})")
        kw["severity"] = sev
    if p.get("t_end") is not None:
        try:
            kw["t_end"] = float(p["t_end"])
        except (TypeError, ValueError) as exc:
            raise ControlError(f"tag.add: 't_end' is not a time: {exc}") from exc
    elif kw.get("kind") == RECORDING:
        # an open recording (no end) is what a crash leaves: the next start would
        # close it at the last stored sample. A recording added here has an end.
        raise ControlError("tag.add: a recording needs 't_end' (or use record.add, "
                           "which also exports it like ■ Stop)")
    if p.get("payload") is not None:
        if not isinstance(p["payload"], dict):
            raise ControlError("tag.add: 'payload' must be an object")
        kw["payload"] = {str(k): str(v) for k, v in p["payload"].items()}
    if p.get("refs") is not None:
        refs = p["refs"]
        if not isinstance(refs, list):
            raise ControlError("tag.add: 'refs' must be a list of '<dim>:<id>' strings")
        for r in refs:
            dim, _, rid = str(r).partition(":")
            if dim not in REF_DIMS or not rid:
                raise ControlError(f"tag.add: bad ref {r!r} (dims: {list(REF_DIMS)})")
            if dim == REF_PROJECT and is_reserved_project_id(rid):
                raise ControlError(f"tag.add: {lab_refusal('curated')}")
        kw["refs"] = [str(r) for r in refs]
    return kw


def _json_safe(v):
    """``v`` with every non-finite float as None and tuples/sets as lists, all the
    way down — JSON has no NaN/Infinity and Starlette's JSONResponse refuses one."""
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {str(k): _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_json_safe(x) for x in v]
    return v


def _opt_number(verb: str, p: dict, key: str) -> "float | None":
    """``p[key]`` as a finite float, None when absent/null; a ControlError naming the
    verb otherwise (a bool is not a number here)."""
    v = p.get(key)
    if v is None:
        return None
    if isinstance(v, bool):
        raise ControlError(f"{verb}: {key!r} must be a number, not {v!r}")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ControlError(f"{verb}: {key!r} must be a number, not {v!r}") from None
    if not math.isfinite(f):
        raise ControlError(f"{verb}: {key!r} must be a finite number")
    return f


def _opt_bool(verb: str, p: dict, key: str, default: "bool | None" = None):
    """``p[key]`` as a boolean (``default`` when absent/null): a JSON bool, or the
    strings a ``GET /query/<verb>?key=false`` hands over ("true"/"false", "1"/"0",
    "yes"/"no", any case) — anything else is refused (a connector's ``"nope"`` must
    not read as true)."""
    v = p.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        low = v.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise ControlError(f"{verb}: {key!r} must be true or false, not {v!r}")


def _wait_seconds(verb: str, p: dict, default: float, cap: float) -> float:
    """The ``timeout`` param of a waiting verb: seconds >= 0, ``default`` when
    omitted, clamped to ``cap``."""
    t = _opt_number(verb, p, "timeout")
    if t is None:
        return default
    if t < 0:
        raise ControlError(f"{verb}: 'timeout' must be >= 0 seconds")
    return min(t, cap)


def _param_value(pname: str, value, default):
    """A ``procedure.configure`` param value typed like the ⚙ dialog types it: a
    string goes through the dialog's own parser (``"3 * 3600"`` for an int, ``"no"``
    for a bool); a JSON value must already have the declared type (the default's;
    an int is fine for a float, a whole float for an int)."""
    verb = "procedure.configure"
    if isinstance(value, str) and not isinstance(default, str):
        from .procedures_dock import parse_param
        try:
            return parse_param(value, default)
        except ValueError as exc:
            raise ControlError(f"{verb}: param {pname!r} {exc}") from None
    num = (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
           else None)
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        raise ControlError(f"{verb}: param {pname!r} expects true or false")
    if isinstance(default, int):
        if isinstance(value, int) and not isinstance(value, bool):
            return value                      # exact, however large
        if num is not None and math.isfinite(num) and num.is_integer():
            return int(num)
        raise ControlError(f"{verb}: param {pname!r} expects a whole number")
    if isinstance(default, float):
        if num is not None and math.isfinite(num):
            return num
        raise ControlError(f"{verb}: param {pname!r} expects a finite number")
    if isinstance(default, str):
        return value                         # a str (the branch above took the rest)
    if default is None:
        return value
    if isinstance(default, tuple) and isinstance(value, list):
        value = tuple(value)
    if not isinstance(value, type(default)):
        raise ControlError(
            f"{verb}: param {pname!r} expects a {type(default).__name__}")
    return value


def _watch_value(w):
    """``procedure.configure``'s ``watch``, validated (``normalise_watch`` would turn
    anything it cannot read into "campaign" without a word)."""
    verb = "procedure.configure"
    if isinstance(w, str) and w in ("campaign", "live"):
        return w
    if isinstance(w, dict):
        extra = sorted(set(w) - {"t0", "t1"})
        if extra:
            raise ControlError(f"{verb}: watch takes only 't0' and 't1', not {extra}")
        t0 = _opt_number(verb, w, "t0")
        t1 = _opt_number(verb, w, "t1")
        if t0 is None:
            raise ControlError(f"{verb}: a watch window needs 't0' (unix seconds)")
        if t1 is not None and t1 <= t0:
            raise ControlError(f"{verb}: the watch window needs t0 < t1")
        return {"t0": t0, "t1": t1}
    raise ControlError(f'{verb}: watch must be "campaign", "live" or '
                       f'{{"t0": T, "t1": T|null}}, not {w!r}')


def _template_dict(i) -> dict:
    """procedure.templates' entry for a TemplateInfo."""
    return {"id": i.id, "title": i.title, "source": i.source, "path": i.path,
            "doc": i.doc, "error": i.error}


def _tag_list_filter(p: dict):
    """tag.list's optional filters, validated, as a predicate over marker dicts; None
    when no filter is given (tag.list then answers exactly what it always did).

    ``kind``: equal; ``t0``/``t1``: the tag's [t, t_end] (a point tag's t; an OPEN
    ``sample`` span runs on) overlaps [t0, t1]; ``ref``: ``"<dim>:<id>"`` is in its
    full refs (``project:`` refs included); ``project``: in its projects;
    ``include_deleted`` false drops tombstones."""
    verb = "tag.list"
    kind = p.get("kind")
    if kind is not None and not isinstance(kind, str):
        raise ControlError(f"{verb}: 'kind' must be a string")
    t0 = _opt_number(verb, p, "t0")
    t1 = _opt_number(verb, p, "t1")
    if t0 is not None and t1 is not None and t1 < t0:
        raise ControlError(f"{verb}: needs t0 <= t1")
    ref = p.get("ref")
    if ref is not None:
        dim, _, rid = str(ref).partition(":")
        if dim not in REF_DIMS or not rid:
            raise ControlError(f"{verb}: bad ref {ref!r} — '<dim>:<id>' with dim one "
                               f"of {list(REF_DIMS)}")
        ref = str(ref)
    project = p.get("project")
    if project is not None:
        project = str(project)
    deleted = _opt_bool(verb, p, "include_deleted", True)
    if (kind is None and t0 is None and t1 is None and ref is None
            and project is None and deleted):
        return None

    def keep(d: dict) -> bool:
        if not deleted and d.get("deleted"):
            return False
        if kind is not None and d.get("kind") != kind:
            return False
        if ref is not None and ref not in (d.get("refs") or ()):
            return False
        if project is not None and project not in (d.get("projects") or ()):
            return False
        if t0 is not None or t1 is not None:
            start = float(d.get("t") or 0.0)
            end = d.get("t_end")
            if end is None:
                end = math.inf if d.get("kind") == SAMPLE_KIND else start
            if t1 is not None and start > t1:
                return False
            if t0 is not None and float(end) < t0:
                return False
        return True
    return keep


def _procedure_dict(host, e: dict) -> dict:
    """procedure.list's entry: the instance, its sinks (key, label, unit, bound
    source) and its state."""
    st = host.state(e["id"])
    return {"id": e["id"], "name": e["name"], "template": e.get("template", ""),
            "file": e.get("file", ""), "params": dict(e.get("params") or {}),
            "watch": e.get("watch"), "heading": e.get("heading", ""),
            "doc": e.get("doc", ""),
            "sinks": [{"name": x["name"],
                       "key": host.app.dashboard.procedure_sink_key(e["id"], x["name"]),
                       "label": x["label"], "unit": x["unit"], "required": x["required"],
                       "source": x["key"] or None, "derived": x["derived"]}
                      for x in host.sinks_info(e["id"])],
            "state": _procedure_state(st)}


def _procedure_state(st) -> "dict | None":
    if st is None:
        return None
    d = st.as_dict()
    d["window"] = [None if (v is None or not math.isfinite(v)) else v
                   for v in d.get("window") or ()]
    return d


def _register_procedure_verbs(s, app, gui, on_gui) -> None:
    """procedure.* (DESIGN §18.4): scope ``admin`` for everything that adds, enables
    or runs code. A file this machine has not trusted is only run with
    ``trust: true`` (the verb then records the trust, as the GUI's question does).
    ``procedure.wait`` and ``procedure.build_report`` block the CALLER's thread
    (never the GUI's); every other verb runs on the GUI thread."""
    from ..procedures import Cancelled, ProcedureError
    from .procedures_host import PAUSED_TEXT

    def host():
        h = getattr(app, "procedures", None)
        if h is None:
            raise ControlError("procedures are not available")
        return h

    def need(p):
        pid = str(p.get("id") or "")
        if host().entry(pid) is None:
            raise ControlError(f"no procedure instance {pid!r}")
        return pid

    def wrap(fn):
        def run(p):
            try:
                return fn(p)
            except (ProcedureError, OSError) as exc:
                raise ControlError(str(exc)) from exc
            except Cancelled as exc:             # a BaseException: never let it out
                raise ControlError("procedures are shutting down") from exc
        return gui(run)

    def _templates(_):
        return [_template_dict(i) for i in host().templates()]
    s.query("procedure.templates", wrap(_templates),
            description="The procedure templates this project can add (project, your "
                        "library, built in; one per ID), with their docstrings.",
            returns="[{id, title, source, path, doc, error}]")

    def _list(_):
        h = host()
        return [_procedure_dict(h, e) for e in h.entries()]
    s.query("procedure.list", wrap(_list),
            description="The active project's procedure instances: each sink's port key, "
                        "label, unit and bound source, and the instance's state.",
            returns="[{id, name, template, file, params, watch, heading, doc, "
                    "sinks: [{name, key, label, unit, required, source, derived}], state}]")

    def _add(p):
        if not p.get("template"):
            raise ControlError("procedure.add needs 'template' (an id from "
                               "procedure.templates)")
        h = host()
        pid = h.add(str(p["template"]), name=p.get("name") or None,
                    trust=True if p.get("trust") else False)
        return _procedure_dict(h, h.entry(pid))
    s.register("procedure.add", wrap(_add), scope="admin",
               description="Add a procedure instance to the active project (copies the "
                           "template into its procedures/ folder). It starts OFF on this "
                           "machine; 'trust': true records the file as trusted here.",
               params={"template": {"type": "string", "required": True},
                       "name": {"type": "string"}, "trust": {"type": "boolean"}},
               returns="the new instance (as procedure.list)")

    def _remove(p):
        pid = need(p)
        host().remove(pid)
        return {"ok": True, "id": pid}
    s.register("procedure.remove", wrap(_remove), scope="admin", destructive=True,
               description="Remove a procedure instance (cancels its run; its file, "
                           "report blocks and result tags stay).",
               params={"id": {"type": "string", "required": True}}, returns="{ok, id}")

    def _enable(p):
        pid = need(p)
        on = bool(p.get("on", True))
        ok = host().set_enabled(pid, on, trust=True if p.get("trust") else False)
        if not ok:
            raise ControlError("procedure.enable: the file is not trusted on this "
                               "machine — pass 'trust': true to trust it")
        return {"ok": True, "id": pid, "on": on}
    s.register("procedure.enable", wrap(_enable), scope="admin",
               description="Switch an instance on (or off) on THIS machine — automatic "
                           "triggers fire only where it is on. An untrusted file needs "
                           "'trust': true.",
               params={"id": {"type": "string", "required": True},
                       "on": {"type": "boolean"}, "trust": {"type": "boolean"}},
               returns="{ok, id, on}")

    def _run(p):
        pid = need(p)
        h = host()
        trust = True if p.get("trust") else False
        if p.get("t0") is not None or p.get("t1") is not None:
            if p.get("t0") is None or p.get("t1") is None:
                raise ControlError("procedure.run needs both 't0' and 't1' for a window")
            run_id = h.run_window(pid, float(p["t0"]), float(p["t1"]), trust=trust)
        else:
            t = float(p["t"]) if p.get("t") is not None else time.time()
            run_id = h.run_at(pid, t, trust=trust)
        return {"run_id": run_id}
    s.register("procedure.run", wrap(_run), scope="admin",
               description="Run an instance now and return {run_id} at once (it queues): "
                           "'t' places its trigger tag (aimed at this instance) at that "
                           "data time (default now); 't0','t1' replay that window through "
                           "its triggers, then on_span. procedure.wait {run_id} "
                           "gives its outcomes; procedure.status the card's state.",
               params={"id": {"type": "string", "required": True},
                       "t": {"type": "number"}, "t0": {"type": "number"},
                       "t1": {"type": "number"}, "trust": {"type": "boolean"}},
               returns="{run_id}")

    def _status(p):
        h = host()
        if p.get("id"):
            return _procedure_state(h.state(need(p)))
        return {e["id"]: _procedure_state(h.state(e["id"])) for e in h.entries()}
    s.query("procedure.status", wrap(_status),
            description="An instance's state (or every instance's, keyed by id): status, "
                        "status text, enabled, routed/required, last result, queued, "
                        "skipped events (procedure.run_again {event_id}), orphaned "
                        "runs, hand-edited blocks (procedure.resolve_block), error. "
                        "A run's outcomes: procedure.wait; the history: procedure.runs.",
            params={"id": {"type": "string"}},
            returns="{id, name, status, status_text, enabled, routed, required, sinks, "
                    "last_result, running, queued, skipped, …} (or {id: …})")

    # -- the card's other actions (⚙, Run again, Replace/Keep, Trust…, Import,
    #    Update from library) and the waits (outcomes, Build report) -----------
    def _configure(p):
        pid = need(p)
        h = host()
        kw: dict = {}
        if p.get("name") is not None:
            name = p["name"]
            if not isinstance(name, str) or not name.strip():
                raise ControlError("procedure.configure: 'name' must be a non-empty string")
            kw["name"] = name
        if p.get("params") is not None:
            given = p["params"]
            if not isinstance(given, dict):
                raise ControlError("procedure.configure: 'params' must be an object "
                                   "{param: value}")
            meta = h.meta(pid)
            declared = dict(getattr(meta, "params", None) or {})
            unknown = sorted(str(k) for k in given if k not in declared)
            if unknown:
                raise ControlError(f"procedure.configure: {unknown} not declared by the "
                                   f"template (its params: {sorted(declared)})")
            cur = dict(h.entry(pid).get("params") or {})
            for k, v in given.items():
                default = (declared[k] or {}).get("value")
                if v is None:                         # back to the template's default
                    cur.pop(k, None)
                    continue
                v = _param_value(k, v, default)
                if v == default:
                    cur.pop(k, None)
                else:
                    cur[k] = v
            kw["params"] = cur
        for k in ("heading", "doc"):
            if p.get(k) is not None:
                if not isinstance(p[k], str):
                    raise ControlError(f"procedure.configure: {k!r} must be a string")
                kw[k] = p[k]
        if kw.get("doc", "").strip():
            doc = kw["doc"].strip()
            if os.path.isabs(doc) or h.project is None:
                raise ControlError("procedure.configure: 'doc' is a path relative to "
                                   "the project folder (e.g. README.md)")
            _doc_path(h.project, doc)                 # ControlError on an escape
        if p.get("watch") is not None:
            kw["watch"] = _watch_value(p["watch"])
        if not kw:
            raise ControlError("procedure.configure: nothing to change (give name, "
                               "params, heading, doc or watch)")
        h.update(pid, **kw)
        return _procedure_dict(h, h.entry(pid))
    s.register("procedure.configure", wrap(_configure), scope="admin",
               description="The card's ⚙ settings: rename, set params (only those the "
                           "template declares; a value is typed like the dialog types "
                           "it — a JSON value of the declared type, or a string such as "
                           "\"3 * 3600\"; null resets one to the template's default; "
                           "params not named keep their value), the report heading and "
                           "doc (project-relative), and the watch window: \"campaign\", "
                           "\"live\" or {\"t0\": T, \"t1\": T|null}.",
               params={"id": {"type": "string", "required": True},
                       "name": {"type": "string"}, "params": {"type": "object"},
                       "heading": {"type": "string"}, "doc": {"type": "string"},
                       "watch": {"type": ["string", "object"],
                                 "description": "\"campaign\" | \"live\" | "
                                                "{\"t0\": T, \"t1\": T|null}"}},
               returns="the instance (as procedure.list)")

    def _run_again(p):
        pid = need(p)
        ev = p.get("event_id")
        if ev is not None and (not isinstance(ev, str) or not ev):
            raise ControlError("procedure.run_again: 'event_id' must be a non-empty "
                               "string (an id from procedure.status' skipped_events)")
        try:
            run_id = host().run_again(pid, ev or None,
                                      trust=_opt_bool("procedure.run_again", p, "trust",
                                                      False))
        except ProcedureError as exc:
            raise ControlError(f"procedure.run_again: {exc}") from exc
        return {"run_id": run_id}
    s.register("procedure.run_again", wrap(_run_again), scope="admin",
               description="Run again: re-run the instance's last event, or 'event_id' "
                           "(e.g. one of procedure.status' skipped_events[].id), "
                           "bypassing the dedupe. Returns {run_id} at once; "
                           "procedure.wait gives the outcomes. An untrusted file needs "
                           "'trust': true.",
               params={"id": {"type": "string", "required": True},
                       "event_id": {"type": "string"}, "trust": {"type": "boolean"}},
               returns="{run_id}")

    def _resolve_block(p):
        pid = need(p)
        bid = p.get("block_id")
        if not isinstance(bid, str) or not bid:
            raise ControlError("procedure.resolve_block: 'block_id' must be a string")
        replace = p.get("replace")
        if not isinstance(replace, bool):
            raise ControlError("procedure.resolve_block: 'replace' must be true "
                               "(rewrite the block) or false (keep the hand edit)")
        h = host()
        st = h.state(pid)
        edited = list(getattr(st, "edited_blocks", None) or [])
        if bid not in edited:
            raise ControlError(f"procedure.resolve_block: {bid!r} is not a hand-edited "
                               f"block of {pid!r} (hand-edited: {edited or 'none'})")
        run_id = h.resolve_edited(pid, bid, replace)
        return {"ok": True, "block_id": bid, "replace": replace, "run_id": run_id}
    s.register("procedure.resolve_block", wrap(_resolve_block), scope="admin",
               description="The card's Replace / Keep for a report block a person "
                           "edited (procedure.status' edited_blocks): 'replace': true "
                           "queues a forced rewrite (its run_id; see procedure.wait), "
                           "false keeps the edit and forgets the warning (run_id null).",
               params={"id": {"type": "string", "required": True},
                       "block_id": {"type": "string", "required": True},
                       "replace": {"type": "boolean", "required": True}},
               returns="{ok, block_id, replace, run_id|null}")

    def _trust(p):
        pid = need(p)
        if not host().trust(pid, trust=True):
            raise ControlError("procedure.trust: the trust could not be recorded on "
                               "this machine (see the app log)")
        return {"ok": True, "id": pid, "trusted": True}
    s.register("procedure.trust", wrap(_trust), scope="admin",
               description="Trust the instance's file (and its report templates) as "
                           "they are now on THIS machine — the card's Trust… — and "
                           "re-arm an enabled instance that waits as 'untrusted' (a "
                           "changed file, e.g. after a git pull). The file is Python "
                           "that runs with the app's full rights.",
               params={"id": {"type": "string", "required": True}},
               returns="{ok, id, trusted: true}")

    def _import(p):
        path = p.get("path")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ControlError("procedure.import: 'path' must be an absolute path to a "
                               ".py file on this machine")
        if not path.endswith(".py") or not os.path.isfile(path):
            raise ControlError(f"procedure.import: no procedure file {path!r} (a .py "
                               "file on this machine)")
        from .procedures_host import ImportConflict
        try:
            info = host().import_file(
                path, replace=_opt_bool("procedure.import", p, "replace", False))
        except ImportConflict as exc:
            raise ControlError(f"procedure.import: {exc} — pass 'replace': true to "
                               "replace it") from exc
        return _template_dict(info)
    s.register("procedure.import", wrap(_import), scope="admin",
               description="Copy a procedure file (and its report templates) from "
                           "anywhere on this machine into the project's procedures/ "
                           "folder; returns the copy as a template ready for "
                           "procedure.add. A different file of that name already there "
                           "is refused unless 'replace': true (it is kept as "
                           "<name>.bak); a file whose ID another project file has is "
                           "refused. Nothing is run.",
               params={"path": {"type": "string", "required": True},
                       "replace": {"type": "boolean"}},
               returns="{id, title, source, path, doc, error} (as procedure.templates)")

    def _library_diff(p):
        pid = need(p)
        h = host()
        has = h.has_library(pid)
        return {"has_library": has, "differs": h.library_differs(pid),
                "files": h.library_update_files(pid) if has else []}
    s.query("procedure.library_diff", wrap(_library_diff),
            description="Whether the user library (or the built-in set) has this "
                        "instance's procedure, whether it differs from the project's "
                        "copy, and the project files procedure.update_from_library "
                        "would overwrite (each kept as <name>.bak).",
            params={"id": {"type": "string", "required": True}},
            returns="{has_library, differs, files: [project-relative path]}")

    def _update_from_library(p):
        pid = need(p)
        backups = host().update_from_library(pid)
        return {"ok": True, "id": pid, "backups": list(backups)}
    s.register("procedure.update_from_library", wrap(_update_from_library),
               scope="admin", destructive=True,
               description="Replace the project's copy of the procedure with the "
                           "library version (edits to the project copy are replaced; "
                           "each overwritten file is kept beside it as <name>.bak). "
                           "See procedure.library_diff first.",
               params={"id": {"type": "string", "required": True}},
               returns="{ok, id, backups: [project-relative path]}")

    def _runs(p):
        h = host()
        limit = p.get("limit")
        if limit is None:
            limit = 50
        elif isinstance(limit, str) and limit.strip().isdigit():   # GET /query string
            limit = int(limit)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ControlError("procedure.runs: 'limit' must be a whole number >= 1")
        pid = p.get("id")
        rows = h.run_history(str(pid) if pid else None)
        return [_json_safe({**rec, "run_key": k})
                for k, rec in rows[-min(limit, RUNS_CAP):]]
    s.query("procedure.runs", wrap(_runs),
            description="This machine's run history of the active project's "
                        "procedures (procedures/local.json): one instance's runs "
                        "('id'; also one that was removed) or every instance's, the "
                        f"newest 'limit' (default 50, at most {RUNS_CAP}), oldest first.",
            params={"id": {"type": "string"}, "limit": {"type": "integer"}},
            returns="[{run_key, instance, status, started, ended, event, result, "
                    "error, outputs, …}]")

    # -- the waits: NOT gui()-wrapped. They block the caller's thread (like
    #    project.backup); their GUI-confined reads hop over with on_gui.
    def _wait(p):
        verb = "procedure.wait"
        run_id = p.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ControlError(f"{verb}: 'run_id' must be a string (from "
                               "procedure.run / run_again / resolve_block)")
        timeout = _wait_seconds(verb, p, 30.0, 300.0)
        runner = host().runner
        if not runner.has_run(run_id):
            raise ControlError(f"{verb}: no run {run_id!r} in this session (a run_id "
                               "from procedure.run / run_again / resolve_block)")
        end = time.monotonic() + timeout
        out = runner.wait_run(run_id, 0)
        while out is None and not runner.closing:
            left = end - time.monotonic()
            if left <= 0:
                break
            if not runner.has_run(run_id):      # evicted unfinished (500 newer runs):
                raise ControlError(             # wait_run would answer None at once
                    f"{verb}: the runner no longer remembers run {run_id!r} (only the "
                    "newest 500 runs are kept) — procedure.runs has its record")
            out = runner.wait_run(run_id, min(left, 0.25))
        return {"run_id": run_id, "done": out is not None,
                "outcomes": (None if out is None
                             else [_json_safe(o.as_dict()) for o in out])}
    s.query("procedure.wait", _wait,
            description="Wait up to 'timeout' seconds (default 30, at most 300) for a "
                        "run to finish and return its outcomes (status done | failed | "
                        "cancelled | interrupted | skipped, result, report blocks, "
                        "tags, files, problems). done false = still running (call "
                        "again); the run itself goes on either way.",
            params={"run_id": {"type": "string", "required": True},
                    "timeout": {"type": "number"}},
            returns="{run_id, done, outcomes: [{instance_id, name, run_id, run_key, "
                    "event_id, event_t, status, result, block, blocks, tags, files, "
                    "error, problems}] | null}")

    def _build_report(p):
        verb = "procedure.build_report"
        t0 = _opt_number(verb, p, "t0")
        t1 = _opt_number(verb, p, "t1")
        timeout = _wait_seconds(verb, p, 120.0, 600.0)
        h = host()

        def prepare():
            if h.paused:
                raise ControlError(f"{verb}: {PAUSED_TEXT}")
            if t0 is None:
                if t1 is not None:
                    raise ControlError(f"{verb}: 't1' needs 't0'")
                span = h.campaign_span()
                if span is None:
                    raise ControlError(f"{verb}: the active project has no campaign "
                                       "span — pass 't0' (and 't1') for the window, or "
                                       "set the span with project.set_span")
            else:                          # an open end runs to now, as the span's does
                span = (t0, t1 if t1 is not None else time.time())
            n = sum(1 for e in h.entries()
                    if getattr(h.state(e["id"]), "enabled", False))
            return span, n
        span, n = on_gui(prepare, effect=False)
        if not span[1] > span[0]:
            raise ControlError(f"{verb}: the window needs t0 < t1")
        runner = h.runner
        try:
            outs = runner.build_report(span, timeout=timeout,
                                       cancelled=lambda: runner.closing)
        except Cancelled as exc:
            raise ControlError(f"{verb}: the app is closing") from exc
        except ProcedureError as exc:
            raise ControlError(f"{verb}: {exc}") from exc
        return {"t0": span[0], "t1": span[1], "instances": n,
                "outcomes": [_json_safe(o.as_dict()) for o in outs]}
    s.register("procedure.build_report", _build_report, scope="admin",
               description="Build report: replay a window (default the active "
                           "project's campaign span, an open span ending now; or "
                           "'t0'..'t1', t1 default now) through EVERY enabled "
                           "instance's triggers, then on_span, and wait for all of it "
                           "(one deadline: 'timeout', default 120 s, at most 600). An "
                           "instance busy with a live run gets a 'busy' outcome "
                           "instead of queueing behind it; a job still queued at the "
                           "deadline is dropped and listed as 'timeout' (a running one "
                           "finishes on its card). Blocks the caller, not the GUI.",
               params={"t0": {"type": "number"}, "t1": {"type": "number"},
                       "timeout": {"type": "number"}},
               returns="{t0, t1, instances (enabled), outcomes: [as procedure.wait]}")


def build_control_surface(app) -> ControlSurface:
    s = ControlSurface()
    gb = app._gui_bridge

    def on_gui(fn, *, effect: bool = True):
        """Run fn() on the GUI thread and return its result to the (threadpool) caller.
        reraise=True (strict) so a handler's ControlError surfaces to the connector
        instead of being swallowed by the GUI marshal (which would return a silent null),
        and a GUI stall past the timeout raises instead of answering null and running
        late. That timeout becomes a ControlTimeout carrying the bridge's may_yet_apply;
        effect=False marks fn as a read-only step of its verb (nothing it does can still
        take effect once the verb has stopped), so the verb reports may_yet_apply=False."""
        try:
            return gb.post_and_wait(fn, reraise=True)
        except GuiTimeout as exc:
            msg = str(exc) if effect else (
                f"{exc} (a read-only step: the verb stopped there and did not take effect)")
            raise ControlTimeout(msg, may_yet_apply=effect and exc.may_yet_apply) from exc

    def gui(fn):
        """Wrap a verb handler to run on the GUI thread (see on_gui)."""
        return lambda payload: on_gui(lambda: fn(payload))

    # -- queries (read) ------------------------------------------------------
    def _device_list(_):
        active = [{**_dev_dict(d), "location": "local"}
                  for d in app.manager.active_descriptors()]
        available = [{**_dev_dict(d), "location": "local"}
                     for d in app.manager.available_descriptors()]
        hub = getattr(app, "hub", None)
        if hub is not None and getattr(hub, "connected", False):
            for aid, devs in hub.active_remote().items():         # onboarded from another client
                for (_u, d) in devs:
                    active.append({**_dev_dict(d), "location": "remote", "agent_id": aid})
            for aid, devs in hub.remote_available().items():      # addable (device.add_remote)
                for d in devs:
                    available.append({**_dev_dict(d), "location": "remote", "agent_id": aid})
        return {"active": active, "available": available}
    s.query("device.list", gui(_device_list),
            description="List ALL devices — local (this machine) AND remote (shared by another hub "
                        "client), unified. 'location' is 'local' or 'remote'; a remote device is "
                        "read and controlled EXACTLY like a local one (same source.list / "
                        "source.read / sink.list / sink.set). 'active' = streaming; 'available' = "
                        "addable (device.add for local, device.add_remote for remote).",
            returns="{active: [{...,location,agent_id?}], available: [{...,location}]}")

    def _project_list(_):
        pm = getattr(app, "_project_mgr", None)
        active = getattr(pm.active, "id", None) if pm is not None else None
        projs = pm.projects() if pm is not None else []
        return {"active": active,
                "projects": [{"id": p.id, "name": p.name} for p in projs]}
    s.query("project.list", gui(_project_list),
            description="List projects + the active one. The Lab (ferrodac-lab), "
                        "which needs a newer ferroDAC, is not listed.",
            returns="{active: id, projects: [{id, name}]}")

    s.query("layout.get", gui(lambda _: app.dashboard.export_layout()),
            description="The current layout (panels + routes) as a dict.")

    def _time_window(_):
        tc = app.time_context
        if tc is None:
            return {"available": False}
        t0, t1 = tc.window
        return {"t0": t0, "t1": t1, "mode": getattr(tc.mode, "value", str(tc.mode))}
    s.query("time.window", _time_window, description="The current replay time window + mode.")

    # MarkerModel is GUI-confined — the (threadpool) localapi caller must not read it
    # directly (same discipline as tag.add / tag.update / tag.remove): the filters are
    # validated here, the catalog is read (and filtered) on the GUI thread.
    def _tag_list(p):
        keep = _tag_list_filter(p)

        def read():
            # campaign events (core.reserved) are never listed: read-only here
            rows = app.dashboard.markers.to_list(include_unparsed=False,
                                                 include_reserved=False)
            return rows if keep is None else [d for d in rows if keep(d)]
        return on_gui(read, effect=False)
    s.query("tag.list", _tag_list,
            description="All tags/markers by time, tombstones included (deleted: true) "
                        "— or those matching every filter given: 'kind'; 't0'/'t1' "
                        "(unix s; a tag matches when its t, or its [t, t_end] region, "
                        "overlaps the window — an open 'sample' span runs on); 'ref' "
                        "('project:<id>', 'sample:<id>' or 'procedure:<instance>'); "
                        "'project' (a project id in its projects); "
                        "'include_deleted': false drops the tombstones. Campaign "
                        "events (kind 'campaign-event', written by a newer "
                        "ferroDAC) are not listed.",
            params={"kind": {"type": "string"}, "t0": {"type": "number"},
                    "t1": {"type": "number"}, "ref": {"type": "string"},
                    "project": {"type": "string"},
                    "include_deleted": {"type": "boolean"}},
            returns="[{id, t, kind, label, comment, color, t_end, run_dir, origin_kind, "
                    "origin_id, scope, severity, payload, projects, version, deleted, "
                    "immutable, refs}]")

    def _hub_status(_):
        hub = app.hub
        agent, viewer = hub.roles if hasattr(hub, "roles") else (False, False)
        return {"connected": bool(getattr(hub, "connected", False)),
                "addr": getattr(hub, "addr", ""), "agent": agent, "viewer": viewer}
    s.query("hub.status", lambda _: _hub_status(_), description="Hub connection state.")

    # -- commands (control) --------------------------------------------------
    def _hub_connect(p):
        addr = p.get("addr")
        if not addr:
            raise ControlError("hub.connect needs 'addr'")
        app.hub.connect_to_hub(str(addr), bool(p.get("as_agent", True)),
                               bool(p.get("as_viewer", True)))
        return {"ok": True, "addr": addr}
    s.register("hub.connect", gui(_hub_connect), description="Connect to a hub.",
               params={"addr": {"type": "string", "required": True},
                       "as_agent": {"type": "boolean"}, "as_viewer": {"type": "boolean"}},
               returns="{ok, addr}")

    s.register("hub.disconnect", gui(lambda p: (app.hub.disconnect(), {"ok": True})[1]),
               description="Disconnect from the hub.")

    def _device_add(p):
        iid = str(p.get("instance_id") or "")
        if not iid:
            raise ControlError("device.add needs 'instance_id'")
        if app.manager.is_active(iid):
            return {"ok": True, "instance_id": iid, "already_active": True}
        avail = {d.instance_id for d in app.manager.available_descriptors()}
        if iid not in avail:                 # don't ack a silent no-op (issue #6)
            raise ControlError(
                f"no available device with instance_id {iid!r} — it isn't discovered "
                f"(check the connection / cable), see device.list")
        app.manager.add(iid, user=True)      # async connect; watch device.list for active/error
        return {"ok": True, "instance_id": iid}
    s.register("device.add", gui(_device_add),
               description="Onboard an available (discovered) device. Errors if the "
                           "instance_id isn't in the available set (not a silent no-op). The "
                           "connect is async — poll device.list for active / error + last_error.",
               params={"instance_id": {"type": "string", "required": True}})

    # -- unified sink control: local + remote look identical; the dashboard routes -------
    def _find_sink(key=None, device_id=None, sink_id=None):
        """Resolve a device CONTROL SinkPort from the dashboard's UNIFIED catalog (local OR
        remote) by key, or by (device_id, sink_id). Runs on the GUI thread (reads _sinks)."""
        sinks = app.dashboard._sinks
        if key:
            sp = sinks.get(str(key))
            return sp if (sp is not None and sp.kind == "device") else None
        for sp in list(sinks.values()):
            if sp.kind == "device" and sp.sink_id == sink_id and sp.device_id == device_id:
                return sp
        return None

    def _set_sink_unified(*, key=None, device_id=None, sink_id=None, value=None):
        """Write a sink through the dashboard's UNIFIED path: LOCAL via the manager
        (synchronous, real result; the device rejects a value its sink does not accept),
        REMOTE over the hub (fire-and-forget — the sink's readback source is the real success
        signal). A remote value is validated and canonicalized HERE (dashboard.send_remote)
        before the wire, and the reply echoes the canonical value that was sent. Resolves +
        issues a remote command on the GUI thread; the manager write blocks so it stays off it."""
        sink = on_gui(lambda: _find_sink(key=key, device_id=device_id, sink_id=sink_id),
                      effect=False)              # a timed-out lookup has written nothing
        if sink is None:
            if device_id and sink_id:            # a local device the dashboard hasn't caught up to
                ok, detail = app.manager.write_sync(device_id, sink_id, value)
                if not ok:
                    raise ControlError(detail or "write failed")
                return {"ok": True, "location": "local"}
            raise ControlError(f"no controllable sink {key!r} — see sink.list")
        if sink.remote:
            def _send():
                try:
                    return app.dashboard.send_remote(sink, value)
                except SinkValueError as exc:    # rejected before the wire: nothing sent
                    raise ControlError(str(exc)) from exc
                except RuntimeError as exc:      # not connected to a hub
                    raise ControlError(str(exc)) from exc
            sent = on_gui(_send)           # remote command on the GUI thread (non-blocking)
            return {"ok": True, "key": sink.key, "value": sent, "location": "remote",
                    "note": "sent over the hub to the owning client (async — confirm with "
                            "source.read on the sink's readback source)"}
        ok, detail = app.manager.write_sync(sink.device_id, sink.sink_id, value)
        if not ok:
            raise ControlError(detail or "write failed")
        return {"ok": True, "key": sink.key, "value": value, "location": "local"}

    def _device_set_sink(p):     # OFF the GUI thread — write_sync may block on I/O
        for k in ("instance_id", "sink_id"):
            if k not in p:
                raise ControlError(f"device.set_sink needs '{k}'")
        return _set_sink_unified(device_id=str(p["instance_id"]), sink_id=str(p["sink_id"]),
                                 value=p.get("value"))
    s.register("device.set_sink", _device_set_sink,
               description="Set a device control sink (setpoint/toggle/enum/action) by instance_id "
                           "+ sink_id — works for LOCAL and REMOTE (hub) devices alike. value by "
                           "kind — toggle: true/false, 1/0, or the string true/false, on/off, "
                           "yes/no, 1/0; setpoint: a finite number or numeric string (true/false "
                           "= 1/0), clamped to the sink's min/max; enum: exactly one of its "
                           "options; action: omit value. Anything else (null, NaN/inf, 2, "
                           "'maybe', an unlisted option) is REJECTED and never reaches the device "
                           "— an error either way: a remote value is checked here before it goes "
                           "over the hub. (sink.set {key,value} is the port-keyed equivalent — "
                           "same effect.)",
               params={"instance_id": {"type": "string", "required": True},
                       "sink_id": {"type": "string", "required": True},
                       "value": {"type": "any"}})

    def _sink_list(_):
        return [_sink_dict(sp) for sp in app.dashboard._sinks.values() if sp.kind == "device"]
    s.query("sink.list", gui(_sink_list),
            description="List every device CONTROL sink — setpoint/toggle/enum/action — LOCAL and "
                        "REMOTE unified (the write side; source.list / source.read are the read "
                        "side). Set one with sink.set {key, value}. 'location' is local/remote but "
                        "you set them the SAME way.",
            returns="[{key, name, dtype, unit, device, location, online, min, max}]")

    def _sink_set(p):
        key = str(p.get("key") or "")
        if not key:
            raise ControlError("sink.set needs 'key' (see sink.list)")
        return _set_sink_unified(key=key, value=p.get("value"))
    s.register("sink.set", _sink_set,
               description="Set ANY device control sink by its port key (see sink.list) — the ONE "
                           "control verb: a local sink writes to the device here, a remote (hub) "
                           "sink routes the command to the owning client. value by kind — toggle: "
                           "true/false, 1/0, or the string true/false, on/off, yes/no, 1/0; "
                           "setpoint: a finite number or numeric string (true/false = 1/0), "
                           "clamped to the sink's min/max; enum: exactly one of its options; "
                           "ACTION: omit value (or pass true). Anything else (null, NaN/inf, 2, "
                           "'maybe', an unlisted option) is REJECTED and never reaches the device "
                           "— an error either way: a remote value is checked here before it goes "
                           "over the hub, and the reply echoes the canonical value sent (a remote "
                           "'off' echoes as false). Remote writes are async — confirm via the "
                           "sink's readback source (source.read).",
               params={"key": {"type": "string", "required": True},
                       "value": {"type": "any"}},
               returns="{ok, key, value, location, note?}")

    s.register("layout.add_panel",
               gui(lambda p: {"panel_id": app.dashboard.add_panel(str(p.get("kind", "chart")))}),
               description="Add a dashboard panel (kind: chart/numeric/waterfall/…).",
               params={"kind": {"type": "string"}}, returns="{panel_id}")

    def _park_window(p):
        tc = app.time_context
        if tc is None:
            raise ControlError("no replay time context")
        tc.park_window(float(p["t0"]), float(p["t1"]))
        return {"ok": True}
    s.register("time.park_window", gui(_park_window),
               description="Scrub the timeline to a window [t0,t1] (unix seconds).",
               params={"t0": {"type": "number", "required": True},
                       "t1": {"type": "number", "required": True}})

    def _tag_add(p):
        if "label" not in p:
            raise ControlError("tag.add needs 'label'")
        kw = _tag_add_fields(p)             # refuses the campaign-event kind, the Lab
        mid = app.dashboard.markers.add(float(p.get("t") or time.time()),
                                        str(p["label"]), comment=str(p.get("comment", "")),
                                        **kw)
        return {"id": mid}
    s.register("tag.add", gui(_tag_add),
               description="Add a tag/marker at a time (default now). 'kind' is an open "
                           "type (a procedure's trigger kind starts it); 'refs' are typed "
                           "refs 'project:<id>', 'sample:<id>', 'procedure:<instance>' "
                           "(a procedure ref aims the tag at that instance only); "
                           "'payload' values are stored as strings; 't_end' makes it a "
                           "region.",
               params={"label": {"type": "string", "required": True},
                       "comment": {"type": "string"}, "t": {"type": "number"},
                       "kind": {"type": "string"},
                       "severity": {"type": "string", "enum": list(SEVERITIES)},
                       "t_end": {"type": "number"}, "payload": {"type": "object"},
                       "refs": {"type": "array"}})

    def _project_switch(p):
        if "id" not in p:
            raise ControlError("project.switch needs 'id'")
        if is_reserved_project_id(str(p["id"])):
            raise ControlError(f"project.switch: {lab_refusal('opened')}")
        app._switch_project(str(p["id"]))
        return {"ok": True, "active": str(p["id"])}
    s.register("project.switch", gui(_project_switch),
               description="Switch the active project.",
               params={"id": {"type": "string", "required": True}})

    # -- sources (read) ------------------------------------------------------
    def _source_list(_):
        return [_source_port_dict(sp) for sp in app.dashboard.source_ports()]
    s.query("source.list", gui(_source_list),
            description="List every source port (channel) — scalar/trace/image, "
                        "routed or not, local/historic/remote.",
            returns="[{key, name, dtype, unit, origin, kind, online}]")

    def _latest_readings():
        # engine.latest() is a thread-safe COPY key->Reading; DERIVED/processor
        # outputs ride the (possibly distinct) data_bus, which the engine misses.
        readings = app.dashboard.engine.latest()
        bus = app.dashboard.data_bus
        if bus is not app.dashboard.engine:
            readings.update(bus.latest())
        return readings

    def _source_entry(key, sp, latest):
        r = latest.get(key)
        status = _reading_status(r)
        return {"key": key, "name": sp.name, "unit": sp.unit, "dtype": sp.dtype,
                "value": _reading_value(sp.dtype, r),
                "t": (r.t if r is not None else None),
                "status": status, "status_text": status_text(status)}

    def _source_read(p):
        latest = _latest_readings()
        key = p.get("key")
        if key is not None:
            sp = app.dashboard._sources.get(str(key))
            if sp is None:
                raise ControlError(f"unknown source: {key!r}")
            return _source_entry(str(key), sp, latest)
        # omit key => every SCALAR source's value (trace/image are bulk — read by key)
        return [_source_entry(k, sp, latest)
                for k, sp in app.dashboard._sources.items()
                if sp.dtype in ("float", "bool")]
    s.query("source.read", gui(_source_read),
            description="A source's current value joined with its {name,unit,dtype}. "
                        "Omit 'key' for every scalar source's value; a trace/image "
                        "source returns a {'type': dtype} descriptor, not the raw payload.",
            params={"key": {"type": "string"}},
            returns="{key,name,unit,dtype,value,t,status,status_text} — or a list when "
                    "'key' is omitted. status: the reading's int status (0 = a "
                    "measurement; anything else means no value; null before the first "
                    "reading); status_text: the condition the instrument reports "
                    "('Underrange', 'Overrange', 'Sensor off', 'Sensor error', "
                    "'No sensor', 'Ident error'), '' otherwise")

    # -- layout routing ------------------------------------------------------
    def _set_route(p, on):
        for k in ("source_key", "sink_key"):
            if k not in p:
                raise ControlError(f"layout.{'route' if on else 'unroute'} needs '{k}'")
        src, sink = str(p["source_key"]), str(p["sink_key"])
        app.dashboard.set_route(src, sink, on)          # returns None
        routed = sorted(app.dashboard.routed(src))      # set -> JSON-able sorted list
        # a chart may REFUSE a dimensionally-incompatible source; after a refusal (or
        # an unroute) sink_key won't be in routed() — so 'attached' is the true effect.
        return {"ok": True, "source_key": src, "routed": routed,
                "attached": sink in routed}
    s.register("layout.route", gui(lambda p: _set_route(p, True)),
               description="Route a source into a sink (chart/processor/device). A chart "
                           "may REFUSE a dimensionally-incompatible source: then 'attached' "
                           "is false and 'routed' won't contain sink_key.",
               params={"source_key": {"type": "string", "required": True},
                       "sink_key": {"type": "string", "required": True}},
               returns="{ok, source_key, routed, attached}")
    s.register("layout.unroute", gui(lambda p: _set_route(p, False)),
               description="Remove a source->sink route.",
               params={"source_key": {"type": "string", "required": True},
                       "sink_key": {"type": "string", "required": True}},
               returns="{ok, source_key, routed, attached}")

    s.query("layout.routes",
            gui(lambda _: app.dashboard.export_layout().get("routes", {})),
            description="The desired source->sink route map {source_key: [sink_key,...]}.",
            returns="{source_key: [sink_key,...]}")

    def _remove_panel(p):
        pid = p.get("panel_id") or p.get("id")          # accept either key
        if not pid:
            raise ControlError("layout.remove_panel needs 'panel_id'")
        pid = str(pid)
        if app.dashboard.panel(pid) is None:            # remove_panel no-ops on unknown
            raise ControlError(f"unknown panel: {pid}")
        app.dashboard.remove_panel(pid)                 # drops the panel + routes to it
        return {"ok": True, "removed": pid}
    s.register("layout.remove_panel", gui(_remove_panel),
               description="Remove a dashboard panel and any routes attached to it.",
               params={"panel_id": {"type": "string"}, "id": {"type": "string"}},
               returns="{ok, removed}", destructive=True)

    def _rename_panel(p):
        pid = p.get("panel_id") or p.get("id")
        if not pid:
            raise ControlError("layout.rename_panel needs 'panel_id'")
        if "title" not in p:
            raise ControlError("layout.rename_panel needs 'title'")
        pid, title = str(pid), str(p["title"])
        panel = app.dashboard.panel(pid)
        if panel is None:
            raise ControlError(f"unknown panel: {pid}")
        # title, dock / tab title and port label, then ports_changed: the autosave
        # saves it (and shares it in a hub project), as the panel's ⚙ dialog does
        app.dashboard.retitle_panel(panel, title)
        return {"ok": True, "panel_id": pid, "title": title}
    s.register("layout.rename_panel", gui(_rename_panel),
               description="Rename a panel's display title (the chart/dock/tab name shown "
                           "in layout.get). Persists in the layout.",
               params={"panel_id": {"type": "string"}, "id": {"type": "string"},
                       "title": {"type": "string", "required": True}},
               returns="{ok, panel_id, title}")

    # -- the panel arrangement (DESIGN §8.5.6, §8.5.10) ------------------------
    # The same refusals and texts as the menus; each description says whom the verb
    # reaches, so an assistant driving the API knows which verbs reach other benches.
    def _arrangement(fn):
        def run(p):
            try:
                return fn(p)
            except ArrangementRefused as exc:
                raise ControlError(str(exc)) from exc
        return run

    s.query("layout.arrangement", gui(lambda _: app._arr_actions.describe()),
            description="The open layout's panel arrangement on this bench: 'shared' (the "
                        "arrangement every bench of the project shows at its next open of "
                        "the layout, as this bench knows it) and 'shown' (the one on "
                        "screen), as trees of fractions; 'differs' (this bench's differs "
                        "from the shared one); who shared the shared one and when "
                        "('shared_by', 'shared_at'); 'state' (the status-bar chip: '' "
                        "hidden, 'changed', 'changed, newer shared', 'updated'); 'newer' "
                        "({shared_by, shared_at} of a newer shared arrangement that "
                        "arrived while the layout is open: it shows at the next open); "
                        "'before' (why an arrangement is kept to bring back: 'reset', "
                        "'replaced', …); 'colleagues' (false: a project only this computer "
                        "uses, whose layouts hold their arrangement directly).",
            returns="{layout, colleagues, shared, shown, differs, shared_by, shared_at, "
                    "state, newer, before}")

    def _share_arrangement(p):
        replace = p.get("replace")
        if replace is not None and not isinstance(replace, bool):
            raise ControlError("layout.share_arrangement: 'replace' must be true or false")
        text = app._arr_actions.share(replace=replace, ask=False)
        st = app._arr_actions.describe()
        return {"ok": True, "layout": st["layout"], "message": text,
                "shared_by": st["shared_by"], "shared_at": st["shared_at"]}
    s.register("layout.share_arrangement", gui(_arrangement(_share_arrangement)),
               description="Share this bench's panel arrangement of the open layout as "
                           "the layout's shared arrangement. " + API_SHARE_REACH + " "
                           "Changes no panel, chart or route. Refused, with the reason, "
                           "in a project only this computer uses, when the layout file "
                           "cannot be read, when the dashboard is not the one in the "
                           "file, when there is nothing of this bench's to share (the "
                           "screen shows the shared arrangement, or a newer one is "
                           "waiting: see layout.arrangement's 'state'), and while the "
                           "project sync runs. When the file holds a newer shared "
                           "arrangement (or one this version cannot read) it is refused "
                           "with the question the menu asks, unless 'replace' is true.",
               params={"replace": {"type": "boolean"}},
               returns="{ok, layout, message, shared_by, shared_at}")

    def _save_arrangement_as(p):
        name = p.get("name")
        if name is not None and not isinstance(name, str):
            raise ControlError("layout.save_arrangement_as: 'name' must be a string")
        text = app._arr_actions.save_as(name, ask=False)
        return {"ok": True, "layout": app._active_layout_stem(), "message": text}
    s.register("layout.save_arrangement_as", gui(_arrangement(_save_arrangement_as)),
               description="Save the panel arrangement on screen as a new layout 'name' "
                           "(default: '<layout>_<this bench>', made unique; a layout's "
                           "name is its file name, so characters other than letters, "
                           "digits, '.' and '-' become '_'; the reply's 'layout' is the "
                           "name it got), a copy of the open layout's panels and "
                           "settings. " + API_SAVE_AS_REACH + " Panels and settings "
                           "changed afterwards go into the new layout. A name that "
                           "exists, also in another upper/lower case, is refused: it "
                           "never replaces a layout. Refused in a project only this "
                           "computer uses (its layout already saves its arrangement) "
                           "and while the project sync runs.",
               params={"name": {"type": "string"}},
               returns="{ok, layout, message}")

    def _reset_arrangement(_p):
        text = app._arr_actions.reset()
        return {"ok": True, "layout": app._active_layout_stem(), "message": text}
    s.register("layout.reset_arrangement", gui(_arrangement(_reset_arrangement)),
               description="Put the open layout back on its shared panel arrangement "
                           "(the newest one in the layout file, also one that arrived "
                           "while it is open); this bench's own is kept to bring back "
                           "(View ▸ Arrangement ▸ Undo reset). " + API_RESET_REACH,
               returns="{ok, layout, message}")

    # -- tags: edit + delete (delete is destructive) -------------------------
    def _tag_update(p):
        mid = str(p["id"])
        markers = app.dashboard.markers
        if markers.is_read_only(mid):                   # a campaign event (core.reserved)
            raise ControlError(f"tag.update: {READ_ONLY_TAG}")
        if markers.get(mid) is None:                    # get() hides tombstones
            raise ControlError(f"tag.update: no tag {mid!r}")
        # whitelist the editable fields (update() blindly setattr()s anything given)
        # and include a key ONLY if the caller sent it (an omitted param must not
        # overwrite the stored value with None).
        fields = {}
        for k in ("label", "comment", "color"):
            if k in p:
                fields[k] = str(p[k])
        if "severity" in p:
            sev = str(p["severity"])
            if sev not in SEVERITIES:
                raise ControlError(
                    f"tag.update: bad severity {sev!r} (one of {list(SEVERITIES)})")
            fields["severity"] = sev
        if not fields:
            raise ControlError(
                "tag.update: nothing to change (give label/comment/severity/color)")
        markers.update(mid, **fields)
        return marker_to_dict(markers.get(mid))
    s.register("tag.update", gui(_tag_update),
               description="Edit a tag's metadata (label/comment/severity/color). The "
                           "tag's TIME is unchanged; immutable tags stay metadata-editable.",
               params={"id": {"type": "string", "required": True},
                       "label": {"type": "string"}, "comment": {"type": "string"},
                       "severity": {"type": "string", "enum": list(SEVERITIES)},
                       "color": {"type": "string"}},
               returns="the updated tag as a dict")

    def _tag_remove(p):
        mid = str(p["id"])
        markers = app.dashboard.markers
        if markers.is_read_only(mid):                   # a campaign event (core.reserved)
            raise ControlError(f"tag.remove: {READ_ONLY_TAG}")
        if markers.get(mid) is None:                    # already gone / tombstoned
            raise ControlError(f"tag.remove: no tag {mid!r}")
        markers.remove(mid)                             # tombstone (deleted=True, ver+1)
        return {"ok": True, "id": mid}
    s.register("tag.remove", gui(_tag_remove),
               description="Delete a tag. Tombstoned (not hard-dropped) so the delete "
                           "propagates to peers over hub sync.",
               params={"id": {"type": "string", "required": True}},
               returns="{ok, id}", destructive=True)

    _register_procedure_verbs(s, app, gui, on_gui)
    # -- samples (DESIGN §18.2): the lab-wide catalog + the mounted one ------
    _register_sample_verbs(s, app, gui, on_gui)
    register_decide_verbs(s, app, on_gui)

    # -- docs (project lab-journal + docs/ references; file-as-truth) --------
    # NOT gui()-wrapped: no Qt objects, just (possibly-blocking) disk I/O — like
    # device.set_sink, run off the GUI thread. Active project via _project_mgr.active.
    def _doc_list(_):
        project = _active_project(app)
        out = []
        readme = project.readme_path
        if os.path.isfile(readme):
            out.append({"name": "README.md", "path": readme,
                        "ext": "md", "kind": "readme"})
        for d in project.docs():
            out.append({"name": d["name"], "path": d["path"],
                        "ext": d.get("ext", ""), "kind": "doc"})
        return out
    s.query("doc.list", _doc_list,
            description="List the active project's documents (the README lab-journal "
                        "+ docs/ reference files).",
            returns="[{name, path, ext, kind}]")

    def _doc_get(p):
        name = p.get("name") or p.get("path")
        if not name:
            raise ControlError("doc.get needs 'name'")
        project = _active_project(app)
        path = _doc_path(project, str(name))
        if not os.path.isfile(path):
            raise ControlError(f"no such doc: {name!r}")
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except UnicodeDecodeError as exc:               # a binary attachment isn't text
            raise ControlError(f"{name!r} is not a text document") from exc
        return {"name": str(name), "text": text}
    s.query("doc.get", _doc_get,
            description="Read a project document's text by name/relpath "
                        "(README.md, or a docs/ file).",
            params={"name": {"type": "string"}, "path": {"type": "string"}},
            returns="{name, text}")

    def _doc_append(p):
        if "text" not in p:
            raise ControlError("doc.append needs 'text'")
        project = _active_project(app)
        name = p.get("name")
        if name:
            path = _doc_path(project, str(name))
        else:
            path = project.ensure_readme() or project.readme_path   # lab-journal default
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(str(p["text"]))
        except OSError as exc:
            raise ControlError(f"doc.append failed: {exc}") from exc
        return {"ok": True,
                "name": str(name) if name else os.path.relpath(path, project.path)}
    s.register("doc.append", _doc_append,
               description="Append text to a project document (defaults to the README "
                           "lab-journal; creates it if missing).",
               params={"text": {"type": "string", "required": True},
                       "name": {"type": "string"}},
               returns="{ok, name}")

    # NOT gui()-wrapped: host.write_doc waits for the GUI-thread doc service (it
    # applies inside an open editor, or writes the file), so it must be called from
    # the caller's thread; waiting on the GUI thread would deadlock.
    def _doc_upsert_block(p):
        from ..procedures import NOT_PLACED, Cancelled, ProcedureError, docsection
        from .procedures_host import WaitTimeout
        verb = "doc.upsert_block"
        for k in ("heading", "block_id", "body"):
            if not isinstance(p.get(k), str):
                raise ControlError(f"{verb}: {k!r} must be a string")
        heading, block_id, body = p["heading"], p["block_id"], p["body"]
        if not heading.strip():
            raise ControlError(f"{verb}: 'heading' must not be empty")
        if not block_id:
            raise ControlError(f"{verb}: 'block_id' must not be empty")
        try:
            docsection.check_block_id(block_id)
        except ValueError as exc:
            raise ControlError(f"{verb}: {exc} (no quote, line break or '--')") from None
        anchor = p.get("anchor")
        if anchor is not None and not isinstance(anchor, str):
            raise ControlError(f"{verb}: 'anchor' must be a string")
        force = bool(_opt_bool(verb, p, "force", False))
        host = getattr(app, "procedures", None)
        if host is None:
            raise ControlError(f"{verb}: procedures are not available")
        project = _active_project(app)
        name = p.get("name")
        if name:
            path = _doc_path(project, str(name))
            if not path.lower().endswith((".md", ".markdown")):
                raise ControlError(f"{verb}: {name!r} is not a markdown (.md) document")
        else:
            path = project.ensure_readme() or project.readme_path   # lab-journal default
        # _doc_path answers a realpath: name the file relative to the REAL project
        # folder (behind a symlink the plain relpath would read "../../…"), and write
        # through the plain project path, the form a procedure's own report uses (the
        # doc service queues per path).
        rel = os.path.relpath(os.path.realpath(path),
                              os.path.realpath(project.path)).replace(os.sep, "/")
        path = os.path.join(project.path, *rel.split("/"))

        def mutate(text):
            return docsection.upsert_block(text, heading, block_id, body,
                                           anchor=anchor, force=force)
        try:
            outcome = host.write_doc(path, mutate, what="the block")
        except Cancelled as exc:
            raise ControlError(f"{verb}: the app is closing") from exc
        except WaitTimeout as exc:              # the open editor may still apply it
            raise ControlTimeout(f"{verb}: {exc}", may_yet_apply=True) from exc
        except ProcedureError as exc:
            raise ControlError(f"{verb}: {exc}") from exc
        if not isinstance(outcome, docsection.Outcome):     # the bare NOT_PLACED
            raise ControlError(f"{verb}: the block was not placed in {rel} (the file "
                               "could not be written, or its open editor did not take "
                               "the change)")
        if outcome.action == NOT_PLACED:
            raise ControlError(f"{verb}: not placed in {rel}: {outcome.reason}")
        return {**outcome.as_dict(), "name": rel}
    s.register("doc.upsert_block", _doc_upsert_block,
               description="Write a MANAGED block (the same block a procedure report "
                           "uses) under a heading of a project markdown doc (default "
                           "the README, created if missing): created at the end of the "
                           "heading's section (the heading is appended when missing; "
                           "'anchor' places it below <!-- ferrodac:anchor id=... -->), or "
                           "replaced in place on a later call with the same block_id. "
                           "A block a person edited is kept (action 'kept_edited', not "
                           "an error) unless 'force': true. Goes through the doc "
                           "service, so an editor open on the doc gets the change. A "
                           "doc ending inside an open code fence is refused.",
               params={"heading": {"type": "string", "required": True},
                       "block_id": {"type": "string", "required": True},
                       "body": {"type": "string", "required": True},
                       "name": {"type": "string"}, "force": {"type": "boolean"},
                       "anchor": {"type": "string"}},
               returns="{action: inserted|replaced|heading_created|kept_edited, "
                       "block_id, heading, multiple, line, sha, changed, anchor_found, "
                       "reason, name}")

    # -- devices: get / remove / config / rename / rate ----------------------
    def _device_get(p):
        iid = str(p["instance_id"])
        desc = app.manager.descriptor(iid)          # active OR available; None if unknown
        if desc is None:                            # not local → maybe a remote (hub) device
            hub = getattr(app, "hub", None)
            if hub is not None and getattr(hub, "connected", False):
                for aid, devs in hub.active_remote().items():
                    for (u, d) in devs:
                        if iid in (u, d.instance_id):
                            return {**_dev_dict(d), "location": "remote", "agent_id": aid,
                                    "active": True}
                for aid, devs in hub.remote_available().items():
                    for d in devs:
                        if iid in (getattr(d, "uuid", None), d.instance_id):
                            return {**_dev_dict(d), "location": "remote", "agent_id": aid,
                                    "active": False}
            raise ControlError(f"unknown device: {iid}")
        out = _dev_dict(desc)
        out.update({
            "location": "local",
            "active": app.manager.is_active(iid),
            "model": desc.model, "firmware": desc.firmware,
            "hardware_id": desc.hardware_id, "manufacturer": desc.manufacturer,
            "rate_hz": desc.rate_hz, "primary_source": desc.primary_source,
            "last_error": desc.last_error,
        })
        return out
    s.query("device.get", gui(_device_get),
            description="Full descriptor for ONE device (active or available) — "
                        "identity, sources, sinks + lab-journal metadata.",
            params={"instance_id": {"type": "string", "required": True}},
            returns="a device.list-style dict + {active, model, firmware, "
                    "hardware_id, manufacturer, rate_hz, primary_source, last_error}")

    def _device_remove(p):     # gui-wrapped: manager.remove touches Qt (spawns a worker)
        iid = str(p["instance_id"])
        if not app.manager.is_active(iid):
            raise ControlError(f"device not active: {iid}")
        app.manager.remove(iid)          # pops _active now; stop+disconnect run off-thread
        return {"ok": True, "instance_id": iid, "removed": iid}
    s.register("device.remove", gui(_device_remove),
               description="Retire an ACTIVE device: drop it from the active set, then "
                           "stop streaming + disconnect (asynchronously, like device.add).",
               params={"instance_id": {"type": "string", "required": True}},
               returns="{ok, instance_id, removed}", destructive=True)

    def _device_remove_remote(p):
        uuid = str(p["uuid"])
        hub = getattr(app, "hub", None)
        if hub is None or not getattr(hub, "connected", False):
            raise ControlError("not connected to a hub")
        known = {u for devs in hub.active_remote().values() for (u, _d) in devs}
        if uuid not in known:
            raise ControlError(f"no active remote device with uuid: {uuid}")
        hub.request_remove_remote(uuid)
        return {"ok": True, "requested": uuid,
                "note": "the owning client retires it over the hub; it then drops from "
                        "the catalog on every viewer"}
    s.register("device.remove_remote", gui(_device_remove_remote),
               description="Retire a device we onboarded from ANOTHER client over the hub — "
                           "the reverse of adding a remote device. Routed by uuid to the "
                           "owning client, which runs the local remove; the device then drops "
                           "from the catalog on every viewer. Async: returns once requested.",
               params={"uuid": {"type": "string", "required": True}},
               returns="{ok, requested, note}", destructive=True)

    def _device_remote_list(_):
        hub = getattr(app, "hub", None)
        if hub is None or not getattr(hub, "connected", False):
            raise ControlError("not connected to a hub (see hub.connect) — remote devices are "
                               "instruments shared by OTHER clients on the same hub")
        available = [{**_dev_dict(d), "agent_id": aid}
                     for aid, devs in hub.remote_available().items() for d in devs]
        active = [{**_dev_dict(d), "agent_id": aid, "uuid": u}
                  for aid, devs in hub.active_remote().items() for (u, d) in devs]
        return {"available": available, "active": active}
    s.query("device.remote_list", gui(_device_remote_list),
            description="List the hub's REMOTE devices — instruments shared by OTHER clients on "
                        "the same hub. 'available' are addable (onboard with device.add_remote "
                        "{agent_id, instance_id}); 'active' are ones we already onboarded (remove "
                        "with device.remove_remote {uuid}). Once added, a remote device's channels "
                        "appear in source.list as remote-origin ports — NOT in device.list, which "
                        "is LOCAL devices only.",
            returns="{available:[{agent_id, instance_id, name, driver, sources, sinks}], "
                    "active:[{agent_id, uuid, name, driver, sources, sinks}]}")

    def _device_add_remote(p):
        agent_id = str(p.get("agent_id") or "")
        iid = str(p.get("instance_id") or "")
        if not agent_id or not iid:
            raise ControlError("device.add_remote needs 'agent_id' and 'instance_id' "
                               "(see device.remote_list)")
        hub = getattr(app, "hub", None)
        if hub is None or not getattr(hub, "connected", False):
            raise ControlError("not connected to a hub (see hub.connect)")
        offered = {(aid, d.instance_id)
                   for aid, devs in hub.remote_available().items() for d in devs}
        if (agent_id, iid) not in offered:          # don't ack a silent no-op (issue #6)
            raise ControlError(
                f"no available remote device {iid!r} on agent {agent_id!r} — see "
                f"device.remote_list")
        hub.request_add_remote(agent_id, iid)
        return {"ok": True, "requested": {"agent_id": agent_id, "instance_id": iid},
                "note": "the owning client onboards it over the hub; it then appears in "
                        "device.remote_list 'active' and its channels in source.list (async)"}
    s.register("device.add_remote", gui(_device_add_remote),
               description="Onboard a device shared by ANOTHER client over the hub — add it as if "
                           "it were local (the reverse of device.remove_remote). Pick an "
                           "'available' entry from device.remote_list and pass its agent_id + "
                           "instance_id. Async: the owning client onboards it; then it shows in "
                           "device.remote_list 'active' and its channels in source.list.",
               params={"agent_id": {"type": "string", "required": True},
                       "instance_id": {"type": "string", "required": True}},
               returns="{ok, requested, note}")

    def _device_config_get(p):
        iid = str(p["instance_id"])
        desc = app.manager.descriptor(iid)
        if desc is None:
            raise ControlError(f"unknown device: {iid}")
        rate = None
        if desc.rate is not None:
            r = desc.rate
            mode = getattr(r.mode, "value", str(r.mode))
            rate = {"mode": mode, "settable": mode == "settable", "hz": desc.rate_hz,
                    "min_hz": r.min_hz, "max_hz": r.max_hz,
                    "native_hz": r.native_hz, "default_hz": r.default_hz}
        return {"instance_id": iid, "name": desc.name,
                "options": [_option_dict(o) for o in desc.options], "rate": rate}
    s.query("device.config_get", gui(_device_config_get),
            description="A device's SETTABLE configuration: its options (choice/text/"
                        "secret) with current values + the sample-rate control. Secret "
                        "values are masked ('***') — never returned in the clear.",
            params={"instance_id": {"type": "string", "required": True}},
            returns="{instance_id, name, options:[{key,name,kind,value,choices}], rate}")

    def _device_config_set(p):   # OFF the GUI thread — set_option may block (cloud enum)
        iid, key = str(p["instance_id"]), str(p["option"])
        desc = app.manager.descriptor(iid)
        if desc is None:
            raise ControlError(f"unknown device: {iid}")
        keys = {o.key for o in desc.options}
        if key not in keys:                          # manager would silently no-op → guard
            raise ControlError(f"unknown option {key!r} for {iid} (one of {sorted(keys)})")
        ok, detail = app.manager.set_option_sync(iid, key, p.get("value"))
        if not ok:
            raise ControlError(detail or "config_set failed")
        cur = next((o for o in app.manager.descriptor(iid).options if o.key == key), None)
        return {"ok": True, "instance_id": iid, "option": key,
                "value": _option_dict(cur)["value"] if cur is not None else None}
    s.register("device.config_set", _device_config_set,
               description="Set ONE configuration option to a value. Returns the option's "
                           "EFFECTIVE value read back after applying (an out-of-choices "
                           "value is a silent no-op; a secret reads back masked).",
               params={"instance_id": {"type": "string", "required": True},
                       "option": {"type": "string", "required": True},
                       "value": {"type": "any"}},
               returns="{ok, instance_id, option, value}")

    def _device_rename(p):       # OFF the GUI thread (manager's sync path, like set_sink)
        iid, name = str(p["instance_id"]), str(p["name"])
        ok, detail = app.manager.rename_sync(iid, name)
        if not ok:
            raise ControlError(detail or "rename failed")
        return {"ok": True, "instance_id": iid, "name": name}
    s.register("device.rename", _device_rename,
               description="Set a device's friendly (display) name.",
               params={"instance_id": {"type": "string", "required": True},
                       "name": {"type": "string", "required": True}},
               returns="{ok, instance_id, name}")

    def _device_set_rate(p):     # OFF the GUI thread (manager's sync path)
        iid = str(p["instance_id"])
        try:
            hz = float(p["hz"])
        except (TypeError, ValueError) as exc:
            raise ControlError(f"set_rate: bad hz {p.get('hz')!r}") from exc
        desc = app.manager.descriptor(iid)
        if desc is None:
            raise ControlError(f"unknown device: {iid}")
        if not app.manager.is_active(iid):           # set_rate_sync only touches _active
            raise ControlError(f"device not active: {iid}")
        mode = getattr(getattr(desc.rate, "mode", None), "value", None)
        if mode != "settable":                       # BaseDevice.set_rate_hz no-ops otherwise
            raise ControlError(f"{iid} has a fixed sample rate (not settable)")
        ok, detail = app.manager.set_rate_sync(iid, hz)
        if not ok:
            raise ControlError(detail or "set_rate failed")
        return {"ok": True, "instance_id": iid, "hz": app.manager.descriptor(iid).rate_hz}
    s.register("device.set_rate", _device_set_rate,
               description="Set an active device's sample rate in Hz (clamped to the "
                           "driver's min/max). Errors if the driver is fixed-rate. "
                           "Returns the EFFECTIVE (clamped) rate.",
               params={"instance_id": {"type": "string", "required": True},
                       "hz": {"type": "number", "required": True}},
               returns="{ok, instance_id, hz}")

    def _device_create(p):
        kind = str(p.get("kind") or "python_device")
        if kind != "python_device":
            raise ControlError(
                f"device.create: unsupported kind {kind!r} (only 'python_device' in v1)")
        from ..devices.python_device import PythonDevice, save_def
        dev = PythonDevice.new(code=p.get("code"),
                                     name=str(p.get("name") or "Python Device"))
        # the compile result, captured BEFORE activation — add_user_device runs connect()
        # on a worker thread, and connect() clears last_error (it's also the transport-
        # error slot), which would otherwise race away a code error.
        compile_error = dev.describe().last_error
        save_def(dev.instance_id, dev.code)          # persist so it survives restart
        app.manager.add_user_device(dev, user=True)  # activate (straight into _active)
        out = _dev_dict(dev.describe())
        out["last_error"] = compile_error            # non-null if the code didn't compile
        return out
    s.register("device.create", gui(_device_create),
               description="Create a NEW user-minted device and activate it (v1: a "
                           "'python_device' — a virtual device whose channels are produced "
                           "by Python you supply). Optionally pass initial 'code' (a "
                           "poll(ctx) script; default = the starter template) + a 'name'. "
                           "Edit later with device.config_set (option 'code'). Returns the "
                           "descriptor incl. 'last_error' if the code didn't compile; then "
                           "route its source(s) — key '<uuid>/<source_id>' — with layout.route.",
               params={"kind": {"type": "string", "enum": ["python_device"]},
                       "code": {"type": "string"}, "name": {"type": "string"}},
               returns="a device descriptor {instance_id, uuid, name, driver, status, "
                       "sources, sinks, last_error}")

    def _device_set_meta(p):
        iid = str(p["instance_id"])
        desc = app.manager.descriptor(iid)
        if desc is None:
            raise ControlError(f"unknown device: {iid}")
        from ..core.devicemeta import JOURNAL_FIELDS, device_key, merge_device_info
        fields = {k: str(p[k]) for k in JOURNAL_FIELDS if k in p}
        if not fields:
            raise ControlError(
                f"device.set_meta: give at least one of {list(JOURNAL_FIELDS)}")
        store = app._device_meta()
        key = device_key(desc)
        merged = store.get(key)
        merged.update(fields)                        # partial edit — don't wipe other fields
        store.set(key, merged)
        # as the dialog's Save: re-freeze provenance into the store, and tell same-named
        # devices apart by a new asset tag at once (DESIGN §6.2)
        saved = (getattr(app, "_on_device_meta_saved", None)
                 or getattr(app, "_push_device_records", None))
        if callable(saved):
            saved()
        return merge_device_info(desc, store.get(key))
    s.register("device.set_meta", gui(_device_set_meta),
               description="Set a device's lab-journal metadata — the same fields the "
                           "'Notes & journal' popup edits. This writes device_meta.json AND "
                           "re-freezes the merged provenance into the data store (change-"
                           "logged). Fields: notes, manufacturer, model, serial, firmware, "
                           "cal_date, cal_due, cal_cert, asset_tag (give any subset; an empty "
                           "string clears a field). Returns the merged journal.",
               params={"instance_id": {"type": "string", "required": True},
                       "notes": {"type": "string"}, "manufacturer": {"type": "string"},
                       "model": {"type": "string"}, "serial": {"type": "string"},
                       "firmware": {"type": "string"}, "cal_date": {"type": "string"},
                       "cal_due": {"type": "string"}, "cal_cert": {"type": "string"},
                       "asset_tag": {"type": "string"}},
               returns="the merged journal (user values over device-reported)")

    def _device_get_meta(p):
        iid = str(p["instance_id"])
        desc = app.manager.descriptor(iid)
        if desc is None:
            raise ControlError(f"unknown device: {iid}")
        from ..core.devicemeta import device_key, merge_device_info
        return merge_device_info(desc, app._device_meta().get(device_key(desc)))
    s.query("device.get_meta", gui(_device_get_meta),
            description="A device's merged lab-journal info (user metadata over the "
                        "device-reported fields): name, driver, manufacturer, model, serial, "
                        "firmware, cal_date/due/cert, asset_tag, notes.",
            params={"instance_id": {"type": "string", "required": True}},
            returns="{name, driver, manufacturer, model, serial, firmware, cal_*, asset_tag, notes}")

    # -- device requests (the device→app→device prompt channel, core.interaction) --
    # A device can ASK the operator something mid-workflow and needs a correlated
    # answer before it proceeds. These make prompts answerable by an agent too (and,
    # later, remote-answerable via the hub) — the SAME store the inbox/toast resolve
    # through, so it's first-responder-wins.
    def _device_prompts(_):
        return app.interactions.to_list()
    s.query("device.prompts", gui(_device_prompts),
            description="List OPEN device requests — questions a device raised that need an "
                        "operator answer before it proceeds. Answer one with device.respond. "
                        "'kind' says how to answer: confirm→bool, choice→one of 'options', "
                        "text→a non-blank string, acknowledge→true. 'severity' critical "
                        "means it is blocking + sticky (never auto-resolves).",
            returns="[{id, device_id, question, kind, title, options, severity, timeout, "
                    "on_timeout, created}]")

    def _device_respond(p):
        pid = str(p.get("id") or "")
        if not pid:
            raise ControlError("device.respond needs 'id'")
        if "answer" not in p:
            raise ControlError("device.respond needs 'answer' (per the prompt's kind — see "
                               "device.prompts)")
        if app.interactions.get(pid) is None:      # unknown / already answered — not a no-op
            raise ControlError(
                f"no open request {pid!r} (already answered? check device.prompts)")
        by = f"connector:{p['_caller']}" if p.get("_caller") else "connector"
        try:
            # the store checks the answer against the prompt's kind (one check for every
            # surface): a wrong-typed answer must not drive hardware
            answer = app.interactions.respond(pid, p.get("answer"), by=by)
        except AnswerRefused as exc:               # the request stays open
            raise ControlError(f"answer refused: {exc}") from None
        if answer is None:                         # lost the race to another responder
            raise ControlError(f"request {pid!r} was already answered (first-responder-wins)")
        return {"ok": True, "id": pid, "answer": answer}
    s.register("device.respond", gui(_device_respond),
               description="Answer an OPEN device request by id (see device.prompts). 'answer' "
                           "matches the prompt's kind: a bool for confirm, one of 'options' for "
                           "choice, a non-blank string for text, true for acknowledge; any "
                           "other answer is refused with an error and the request stays open. "
                           "First responder wins — resolving invokes the device's callback "
                           "once, the prompt closes, and a provenance tag records the outcome.",
               params={"id": {"type": "string", "required": True},
                       "answer": {"type": "any"}},
               returns="{ok, id, answer}")

    # -- projects: metadata + local lifecycle --------------------------------
    def _project_active(_):
        return _project_dict(_active_project(app))
    s.query("project.active", gui(_project_active),
            description="Full metadata for the active project.",
            returns="{id, name, path, description, is_hub, git_remote, version, "
                    "created, modified, span_t0, span_t1, span}")

    def _project_info(p):
        return _project_dict(_project_by_id(app, str(p["id"])))
    s.query("project.info", gui(_project_info),
            description="Full metadata for any tracked project by id.",
            params={"id": {"type": "string", "required": True}},
            returns="{id, name, path, description, is_hub, git_remote, version, "
                    "created, modified, span_t0, span_t1, span}")

    def _project_create(p):
        path = p.get("path")
        if not path:
            raise ControlError("project.create needs 'path'")
        pm = getattr(app, "_project_mgr", None)
        if pm is None:
            raise ControlError("no project manager")
        name = p.get("name")
        # track() ADOPTS an existing project folder or CREATES one, then registers it
        # (Project.create refuses a filesystem/home/system root -> ControlError). It
        # does NOT steal the active project when one is already active.
        try:
            proj = pm.track(str(path), str(name) if name else None)
        except ReservedProjectError as exc:     # a folder holding the Lab
            raise ControlError(f"project.create: {exc}") from exc
        return _project_dict(proj)
    s.register("project.create", gui(_project_create),
               description="Create (or adopt) a LOCAL project folder at 'path' and track "
                           "it so it shows up in project.list. 'name' sets the display "
                           "name (defaults to the folder name). Refuses a filesystem / "
                           "home / system root.",
               params={"path": {"type": "string", "required": True},
                       "name": {"type": "string"}},
               returns="{id, name, path, description, is_hub, git_remote, version, "
                       "created, modified, span_t0, span_t1, span}")

    def _project_rename(p):
        name = p.get("name")
        if not name or not str(name).strip():
            raise ControlError("project.rename needs a non-empty 'name'")
        proj = _target_project(app, p)
        if not proj.rename(str(name)):            # False only on an empty name (guarded above)
            raise ControlError("project.rename failed")
        app._republish_if_hub(proj)               # THIS project, active or not (§8.1 LWW)
        return _project_dict(proj)
    s.register("project.rename", gui(_project_rename),
               description="Rename a project's DISPLAY name (the folder is unchanged). "
                           "Defaults to the active project; 'id' targets another.",
               params={"id": {"type": "string"},
                       "name": {"type": "string", "required": True}},
               returns="the renamed project as a dict")

    def _project_set_description(p):
        if "description" not in p:
            raise ControlError("project.set_description needs 'description'")
        proj = _target_project(app, p)
        proj.set_meta(description=str(p["description"]))   # updates meta + saves to disk
        app._republish_if_hub(proj)
        return _project_dict(proj)
    s.register("project.set_description", gui(_project_set_description),
               description="Set a project's description / notes. Defaults to the active "
                           "project; 'id' targets another.",
               params={"id": {"type": "string"},
                       "description": {"type": "string", "required": True}},
               returns="the updated project as a dict")

    def _project_set_span(p):
        if "t0" not in p:
            raise ControlError("project.set_span needs 't0' (unix seconds)")
        from ..core.projects import SPAN_MAX, SPAN_MIN, span_time
        proj = _target_project(app, p)
        # validated BEFORE anything is saved: a value that is not an epoch time in
        # seconds (inf, 1e20, a millisecond timestamp) is refused, never stored
        rng = f"finite unix seconds between {SPAN_MIN:.0f} and {SPAN_MAX:.0f}"
        t0 = span_time(p["t0"])
        if t0 is None:
            raise ControlError(f"project.set_span: 't0' is not a time ({rng}): "
                               f"{p['t0']!r}")
        t1 = None
        if p.get("t1"):
            t1 = span_time(p["t1"])
            if t1 is None:
                raise ControlError(f"project.set_span: 't1' is not a time ({rng}): "
                                   f"{p['t1']!r}")
        if not proj.set_span(t0, t1):
            raise ControlError("project.set_span: not a time")
        app._update_project_title()               # title + navigator show the span
        app._republish_if_hub(proj)               # THIS project (not the active one)
        return _project_dict(proj)
    s.register("project.set_span", gui(_project_set_span),
               description="Set a project's campaign span — WHEN its measurements "
                           "happened (DESIGN §8.3). 't0' starts it; omit 't1' (or pass "
                           "null) for a campaign that is still running. Defaults to the "
                           "active project; 'id' targets another. Switching to a finished "
                           "campaign parks the timeline on its span.",
               params={"id": {"type": "string"},
                       "t0": {"type": "number", "required": True},
                       "t1": {"type": "number"}},
               returns="the updated project as a dict")

    def _project_backup(p):      # OFF the GUI thread — zip walk + git bundle may block
        proj = _target_project(app, p)
        dest = p.get("dest")
        if dest:
            dest = str(dest)
            if not dest.lower().endswith(".zip"):
                dest += ".zip"
        else:                    # default beside the project folder (Qt-free, no _app_dir)
            safe = (proj.name or "project").replace("/", "_").replace("\\", "_")
            dest = os.path.join(os.path.dirname(proj.path), f"{safe}.zip")
        from ..core.archive import archive_project
        written = archive_project(proj, dest)     # returns the zip's abspath
        return {"ok": True, "path": written}
    s.register("project.backup", _project_backup,
               description="Write a self-contained .zip backup of a project's METADATA "
                           "(docs/layouts/tags + an invisible git history bundle; NOT the "
                           "measurements). Defaults to the active project and a zip beside "
                           "its folder; 'dest' overrides the path. Runs off the GUI thread.",
               params={"id": {"type": "string"}, "dest": {"type": "string"}},
               returns="{ok, path}")

    # -- replay transport (TimeContext) --------------------------------------
    # Every COMMAND mutates the time model and TimeContext._notify() fans out to Qt
    # observers (PlayerBar) AND the ReplayController — so they MUST run on the GUI thread.
    def _require_tc():
        tc = app.time_context
        if tc is None:
            raise ControlError("no replay time context (durable store disabled)")
        return tc

    def _tc_snapshot(tc) -> dict:
        t0, t1 = tc.window                         # property -> (t0, t1) tuple
        return {"available": True, "mode": tc.mode.value,   # Mode enum -> str
                "head": tc.head, "now": time.time(), "window": [t0, t1],
                "width": tc.width, "grow": bool(tc.grow), "speed": tc.speed,
                "rate": tc.rate, "playing": bool(tc.playing),
                "following": bool(tc.following), "moving": bool(tc.moving)}

    def _time_state(_):
        tc = app.time_context
        if tc is None:
            return {"available": False}
        return _tc_snapshot(tc)
    s.query("time.state", gui(_time_state),
            description="Full replay-transport snapshot: mode (live|parked|playing), the "
                        "head + wall-clock now, window [t0,t1], width, grow, speed, and "
                        "playing/following/moving. {available:false} when replay is off.",
            returns="{available, mode, head, now, window:[t0,t1], width, grow, speed, "
                    "rate, playing, following, moving}")

    def _time_play(_):
        tc = _require_tc()
        tc.play()                          # resumes live at the edge, else replays forward
        return _tc_snapshot(tc)
    s.register("time.play", gui(_time_play),
               description="Resume motion: live if the head is at the live edge, else "
                           "replay forward from where it is parked.",
               returns="the transport snapshot")

    def _time_pause(_):
        tc = _require_tc()
        tc.pause()                         # freeze the head (stop live-follow AND replay)
        return _tc_snapshot(tc)
    s.register("time.pause", gui(_time_pause),
               description="Freeze the head where it is (stop live-follow and replay).",
               returns="the transport snapshot")

    def _time_go_live(_):
        tc = _require_tc()
        tc.follow_now()                    # jump to now + follow; also resets speed to 1x
        return _tc_snapshot(tc)
    s.register("time.go_live", gui(_time_go_live),
               description="Jump the head to now and follow the live edge (resets speed "
                           "to 1x).",
               returns="the transport snapshot")

    def _time_seek(p):
        tc = _require_tc()
        tc.shift_to(float(p["t"]))         # translate the window (keeps its width; moves
        #                                    the grow anchor too); stops motion; clamps
        #                                    to now; nav+
        return _tc_snapshot(tc)
    s.register("time.seek", gui(_time_seek),
               description="Jump the head to t (unix seconds), stopping live-follow. The "
                           "window moves with the head and keeps its current width (in "
                           "grow mode the start moves too). Clamped to now; the landed "
                           "window re-streams.",
               params={"t": {"type": "number", "required": True}},
               returns="the transport snapshot")

    def _time_set_speed(p):
        tc = _require_tc()
        spd = float(p["speed"])
        if spd <= 0:
            raise ControlError("time.set_speed: speed must be > 0")
        tc.speed = spd                     # no setter — a plain attribute (like PlayerBar)
        return _tc_snapshot(tc)
    s.register("time.set_speed", gui(_time_set_speed),
               description="Set the replay speed multiplier (e.g. 1, 4, 30, 120).",
               params={"speed": {"type": "number", "required": True}},
               returns="the transport snapshot")

    def _time_set_mode(p):
        tc = _require_tc()
        mode = str(p["mode"]).lower()
        if mode == "live":
            tc.follow_now()
        elif mode == "replay":
            tc.play()                      # snaps to live if already at the edge
        else:
            raise ControlError("time.set_mode: mode must be 'live' or 'replay'")
        return _tc_snapshot(tc)
    s.register("time.set_mode", gui(_time_set_mode),
               description="Set the transport mode: 'live' follows now, 'replay' plays "
                           "the head forward (snaps to live if already at the live edge).",
               params={"mode": {"type": "string", "required": True,
                                "enum": ["live", "replay"]}},
               returns="the transport snapshot")

    def _time_set_width(p):
        tc = _require_tc()
        secs = float(p["seconds"])
        if secs <= 0:
            raise ControlError("time.set_width: seconds must be > 0")
        tc.set_width(secs)                 # clamps to >= 1e-3 internally
        return _tc_snapshot(tc)
    s.register("time.set_width", gui(_time_set_width),
               description="Set the visible time-window width in seconds.",
               params={"seconds": {"type": "number", "required": True}},
               returns="the transport snapshot")

    def _time_set_grow(p):
        tc = _require_tc()
        if "on" not in p:
            raise ControlError("time.set_grow needs 'on'")
        tc.set_grow(bool(p["on"]))         # grow from a pinned anchor vs fixed-width slide
        return _tc_snapshot(tc)
    s.register("time.set_grow", gui(_time_set_grow),
               description="Toggle the window mode: grow from a pinned start (on) vs a "
                           "fixed width that slides (off).",
               params={"on": {"type": "boolean", "required": True}},
               returns="the transport snapshot")

    def _time_step(p):
        tc = _require_tc()
        if "forward" in p:
            forward = bool(p["forward"])
        else:
            d = str(p.get("dir", "forward")).lower()
            if d not in ("back", "forward"):
                raise ControlError("time.step: dir must be 'back' or 'forward'")
            forward = d == "forward"
        half = tc.width / 2.0              # half the width — matches the PlayerBar step
        tc.shift_to(tc.head + (half if forward else -half))   # translate; clamps to now
        return _tc_snapshot(tc)
    s.register("time.step", gui(_time_step),
               description="Nudge the head by half the window width setting backward/"
                           "forward; the window moves with it and keeps its current "
                           "width (in grow mode the start moves too). Give dir=back|"
                           "forward (or forward=true/false). Parks; clamps to now.",
               params={"dir": {"type": "string", "enum": ["back", "forward"]},
                       "forward": {"type": "boolean"}},
               returns="the transport snapshot")

    # -- export (CSV / bundle over a time window) ----------------------------
    # NOT gui()-wrapped: export_window reads via the resolver (RAM+store+hub) and can be
    # slow, so it runs OFF the GUI thread. But the source/marker/window SNAPSHOT is taken
    # ON the GUI thread first (they're GUI-owned), then handed to export_window off-thread —
    # exactly like the app's own _export_task. Tags go in as well-formed marker dicts only
    # (include_unparsed=False): entries tags.json kept verbatim but could not read would
    # break the export.
    def _export_inputs(p):
        def snap():
            tc = app.time_context
            if p.get("t0") is not None and p.get("t1") is not None:
                t0, t1 = float(p["t0"]), float(p["t1"])
            elif tc is not None:
                t0, t1 = tc.window
            else:
                t0, t1 = time.time() - 3600.0, time.time()
            sw = getattr(app, "store_writer", None)
            root = app._project_root() if hasattr(app, "_project_root") else None
            # §22 I-16: the sources a hub coverage never known stops the export for
            # — the channels from elsewhere the charts show, and those asked for
            want = p.get("sources")
            want = [want] if isinstance(want, str) else list(want or [])
            dash = app.dashboard
            watched = set(dash.export_watched_keys()) | set(dash.export_watched_keys(want))
            hub_on = app._hub_configured() if hasattr(app, "_hub_configured") else False
            return {"sources": app.dashboard.export_sources(),
                    "watched": watched, "hub_on": bool(hub_on),
                    # campaign events (core.reserved) never reach tags.csv
                    "tags": app.dashboard.markers.to_list(include_unparsed=False,
                                                          include_reserved=False),
                    "t0": float(t0), "t1": float(t1),
                    "resolver": getattr(app, "resolver", None),
                    "store": sw.store if sw is not None else None, "root": root}
        d = on_gui(snap, effect=False)               # a read-only snapshot
        if d["resolver"] is None:
            raise ControlError("export unavailable — the durable store/resolver isn't ready")
        if not d["sources"]:
            raise ControlError("nothing to export — no data sources")
        return d

    def _only(d, p):
        """``sources`` (a list of keys): export only those (an assistant exporting
        this PC's own channels while the hub is unreachable); an unknown key is an
        error naming it."""
        want = p.get("sources")
        if want is None:
            return d
        if isinstance(want, str):
            want = [want]
        unknown = [k for k in want if k not in d["sources"]]
        if unknown:
            raise ControlError("no such source to export: " + ", ".join(map(str, unknown)))
        d = dict(d)
        d["sources"] = {k: v for k, v in d["sources"].items() if k in set(want)}
        if not d["sources"]:
            raise ControlError("nothing to export — 'sources' is empty")
        return d

    def _export_csv(p):
        d = _only(_export_inputs(p), p)
        import shutil
        import tempfile

        # §22 I-16: a hub read that fails, or a hub coverage never known for a
        # watched source this PC does not hold, stops the export with the channel
        # and the span named instead of leaving them out silently
        from ..store.exportcheck import export_checked
        tmp = tempfile.mkdtemp()
        try:
            manifest = export_checked(tmp, d["sources"], d["resolver"], d["t0"], d["t1"],
                                      fill=bool(p.get("fill")), tags=d["tags"],
                                      store=d["store"], watched=d["watched"],
                                      hub_configured=d["hub_on"])
            path = os.path.join(tmp, "data.csv")
            text = ""
            if os.path.isfile(path):
                # data.csv is written utf-8-sig (UTF-8 + BOM); read it the same way
                # so the returned text does not start with a U+FEFF character
                with open(path, encoding="utf-8-sig") as fh:
                    text = fh.read()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if len(text) > 2_000_000:
            raise ControlError(
                f"CSV is {len(text)} bytes (>2 MB) — narrow t0/t1, or use export.window "
                "to write the bundle to disk")
        return {"t0": d["t0"], "t1": d["t1"], "bytes": len(text),
                "rows": max(0, text.count("\n") - 1), "csv": text,
                "warnings": list(manifest.get("warnings", []))}
    s.query("export.csv", _export_csv,
            description="Export the scalar data.csv for a time window and RETURN it as text "
                        "(time_iso + time_epoch_s + one column per scalar source, read via the "
                        "resolver = RAM+store+hub). Defaults to the current replay window + all "
                        "curated sources; pass t0/t1 (unix s) + fill=true for forward-fill. "
                        "Errors over ~2 MB — use export.window for large spans / traces. "
                        "Errors, naming the channel and the span, when hub data it should "
                        "hold could not be read (nothing is returned then); 'warnings' "
                        "lists what it could not check. 'sources' (a list of keys) "
                        "exports only those, e.g. this PC's own while the hub is down.",
            params={"t0": {"type": "number"}, "t1": {"type": "number"},
                    "fill": {"type": "boolean"},
                    "sources": {"type": "array", "items": {"type": "string"}}},
            returns="{t0, t1, bytes, rows, csv, warnings}")

    def _export_window_verb(p):
        d = _only(_export_inputs(p), p)
        import tempfile

        from ..store.exportcheck import export_checked
        dest = p.get("dest")
        if not dest:
            # one folder per call: two exports of one window (this PC's channels,
            # then the hub's — 'sources') must not overwrite each other
            stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(d["t1"]))
            dest = os.path.join(tempfile.gettempdir(),
                                f"ferrodac_export_{stamp}_{uuid.uuid4().hex[:8]}")
        dest = str(dest)
        manifest = export_checked(dest, d["sources"], d["resolver"], d["t0"], d["t1"],
                                  fill=bool(p.get("fill")), tags=d["tags"], store=d["store"],
                                  media_root=d["root"], watched=d["watched"],
                                  hub_configured=d["hub_on"])
        return {"dest": dest, "t0": d["t0"], "t1": d["t1"],
                "sources": len(manifest.get("sources", [])), "manifest": manifest}
    s.register("export.window", _export_window_verb,
               description="Export a full self-contained bundle for a time window to disk: "
                           "data.csv (scalars) + trace_<n>.csv (spectra) + tags.csv + media + "
                           "manifest.json (reimportable). Read via the resolver. Defaults to the "
                           "current replay window; 'dest' overrides the folder (default a new "
                           "temp dir per call); fill=true forward-fills. Returns the dest path "
                           "+ manifest. Errors, naming the channel and the span, when hub data "
                           "it should hold could not be read (the folder is left as it was). "
                           "'sources' (a list of keys) exports only those.",
               params={"t0": {"type": "number"}, "t1": {"type": "number"},
                       "fill": {"type": "boolean"}, "dest": {"type": "string"},
                       "sources": {"type": "array", "items": {"type": "string"}}},
               returns="{dest, t0, t1, sources, manifest}")

    # -- record (start/stop a recording span → auto-export a run bundle) -----
    def _rec_ctl():
        rc = getattr(app, "_recording", None)
        if rc is None:
            raise ControlError("recording unavailable — the durable store isn't ready")
        return rc

    def _record_start(p):
        rc = _rec_ctl()
        if rc.recording:
            raise ControlError("already recording")
        rc.toggle()                              # opens a REC marker + persists to the store
        mid = rc.open_mid
        fields = {}
        if p.get("label"):
            fields["label"] = str(p["label"])
        if p.get("comment"):
            fields["comment"] = str(p["comment"])
        if mid is not None and fields:
            app.dashboard.markers.update(mid, **fields)
        m = app.dashboard.markers.get(mid) if mid else None
        return {"ok": True, "recording": True, "mid": mid,
                "label": (m.label if m else "REC"), "t0": (m.t if m else None)}
    s.register("record.start", gui(_record_start),
               description="Start recording a span — opens a recording marker and persists to "
                           "the durable store. Optionally 'label'/'comment' it. Errors if "
                           "already recording; stop with record.stop (which auto-exports a run "
                           "bundle).",
               params={"label": {"type": "string"}, "comment": {"type": "string"}},
               returns="{ok, recording, mid, label, t0}")

    def _record_stop(p):
        rc = _rec_ctl()
        if not rc.recording:
            raise ControlError("not recording")
        mid = rc.open_mid
        rc.toggle()                              # close the span + finalize/export off-thread
        m = app.dashboard.markers.get(mid) if mid else None
        return {"ok": True, "recording": False, "mid": mid,
                "label": (m.label if m else None), "t0": (m.t if m else None),
                "t1": (getattr(m, "t_end", None) if m else None),
                "note": "the run bundle exports in the background; run_dir lands on the "
                        "recording tag when done"}
    s.register("record.stop", gui(_record_stop),
               description="Stop the current recording — closes the span and AUTO-EXPORTS a "
                           "run bundle (data.csv + traces + tags + manifest) to the project's "
                           "reports dir, stamping run_dir on the recording tag. Errors if not "
                           "recording.",
               returns="{ok, recording, mid, label, t0, t1}")

    def _record_add(p):
        _rec_ctl()
        try:
            t0, t1 = float(p["t0"]), float(p["t1"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ControlError(f"record.add needs numbers 't0' and 't1': {exc}") from exc
        try:
            mid = app._place_recording(t0, t1, label=str(p.get("label") or ""),
                                       comment=str(p.get("comment") or ""))
        except ValueError as exc:
            raise ControlError(f"record.add: {exc}") from exc
        m = app.dashboard.markers.get(mid)
        return {"ok": True, "mid": mid, "label": (m.label if m else "REC"),
                "t0": t0, "t1": t1,
                "note": "the run bundle exports in the background; run_dir lands on the "
                        "recording tag when done"}
    s.register("record.add", gui(_record_add),
               description="Add a recording AFTERWARDS over [t0, t1], time that has already "
                           "passed (unix seconds; 2000 <= t0 < t1 <= now) — the same closed "
                           "recording tag and auto-exported run bundle a record.start / "
                           "record.stop pair leaves. Optionally 'label'/'comment' it.",
               params={"t0": {"type": "number", "required": True},
                       "t1": {"type": "number", "required": True},
                       "label": {"type": "string"}, "comment": {"type": "string"}},
               returns="{ok, mid, label, t0, t1}")

    def _record_status(_):
        rc = getattr(app, "_recording", None)
        if rc is None:
            return {"available": False, "recording": False}
        mid = rc.open_mid
        out = {"available": True, "recording": rc.recording, "mid": mid}
        if mid is not None:
            m = app.dashboard.markers.get(mid)
            if m is not None:
                out["t0"], out["label"] = m.t, m.label
        return out
    s.query("record.status", gui(_record_status),
            description="Whether a recording is in progress + its marker id / start time / label.",
            returns="{available, recording, mid, t0, label}")

    # -- media (phone-companion uploads; rides the same file+tag substrate) ---
    # A photo is a FILE (written VERBATIM) + an immutable media tag. GUI-wrapped:
    # markers.add emits Qt signals; the byte write is small. Reuses the app's
    # _media_service() (built against the ACTIVE project, app.py:921). Accepts
    # raw 'data' bytes (the in-process companion path) OR base64 'data_b64' (HTTP).
    def _media_add_photo(p):
        data = p.get("data")
        if data is None:
            b64 = p.get("data_b64")
            if not b64:
                raise ControlError("media.add_photo needs 'data' (bytes) or 'data_b64'")
            try:
                data = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ControlError(f"media.add_photo: invalid base64 ({exc})") from exc
        if not isinstance(data, (bytes, bytearray)):
            raise ControlError("media.add_photo: 'data' must be raw bytes")
        category = str(p.get("category") or "generic")
        if category not in MEDIA_CATEGORIES:
            raise ControlError(
                f"media.add_photo: unknown category {category!r} "
                f"(one of {list(MEDIA_CATEGORIES)})")
        try:
            return app._media_service().add_photo(
                bytes(data), category=category, label=str(p.get("label", "")),
                comment=str(p.get("comment", "")), ext=str(p.get("ext", "jpg")))
        except MediaError as exc:                 # no active project / empty data
            raise ControlError(str(exc)) from exc
    s.register("media.add_photo", gui(_media_add_photo),
               description="Add a photo to the ACTIVE project (the phone companion's "
                           "upload path): store the image VERBATIM as a media file plus an "
                           "immutable media tag — bytes written as-is, NOT re-encoded. Give "
                           "'data_b64' (base64) or raw 'data' bytes. 'category' is one of "
                           "setup/sample/result/generic (default generic); 'label'/'comment' "
                           "annotate the tag; 'ext' is the image type (jpg/jpeg/png/webp).",
               params={"data_b64": {"type": "string"}, "data": {"type": "any"},
                       "category": {"type": "string", "enum": list(MEDIA_CATEGORIES)},
                       "label": {"type": "string"}, "comment": {"type": "string"},
                       "ext": {"type": "string"}},
               returns="{tag_id, path, relpath, t, category, file}")

    s.query("media.categories", lambda _: list(MEDIA_CATEGORIES),
            description="The photo categories a media upload can be filed under "
                        "(setup/sample/result/generic).",
            returns="[category, ...]")

    # -- guidance (procedural playbooks — the HOW, alongside /describe's WHAT) --
    # Qt-free plain text: like doc.*, register DIRECTLY (off the GUI thread).
    from ..guidance import GuidanceLibrary
    _guide = GuidanceLibrary()

    s.query("guidance.list", lambda _: _guide.list(),
            description="List the procedural PLAYBOOKS the app ships (the HOW to "
                        "/describe's WHAT): each is a step-by-step recipe over existing "
                        "verbs. Returns the index only — call guidance.get for a body. "
                        "CONSULT THIS before attempting any multi-step task.",
            returns="[{id, title, when_to_use, tags, source}]")

    def _guidance_get(p):
        pid = p.get("id")
        if not pid:
            raise ControlError("guidance.get needs 'id'")
        pb = _guide.get(str(pid))
        if pb is None:
            raise ControlError(f"no such playbook: {pid!r}")
        return pb
    s.query("guidance.get", _guidance_get,
            description="Get ONE playbook in full: its steps, verbs_used, and a "
                        "copy-pasteable skeleton. Get the id from guidance.list.",
            params={"id": {"type": "string", "required": True}},
            returns="{id, title, when_to_use, tags, verbs_used, body, source}")

    # Ambient context stamped onto every API response (issue #7): the active project a
    # scoped response is implicitly against + the time mode, so a stateless client can tell
    # "state changed" from "different project active". Best-effort attribute reads (simple
    # values → atomic), so no GUI hop per response.
    def _ambient_context():
        ctx: dict = {"project": None}
        try:
            pm = getattr(app, "_project_mgr", None)
            proj = getattr(pm, "active", None) if pm is not None else None
            if proj is not None:
                ctx["project"] = {"id": getattr(proj, "id", None),
                                  "name": getattr(proj, "name", None)}
            tc = getattr(app, "time_context", None)
            if tc is not None:
                ctx["time_mode"] = getattr(tc.mode, "value", str(tc.mode))
        except Exception:                   # noqa: BLE001 — context is best-effort
            pass
        return ctx
    s.set_context_provider(_ambient_context)

    return s


# -- samples (DESIGN §18.2) ----------------------------------------------------------
def _sample_store(app):
    store = getattr(app, "samples", None)
    if store is None:
        raise ControlError("no sample catalog")
    return store


def _live_sample(store, verb: str, sid):
    s = store.get(str(sid)) if sid else None
    if s is None:
        raise ControlError(f"{verb}: no sample {sid!r}")
    return s


def _sample_changes(verb: str, p: dict) -> dict:
    """The editable fields present in ``p``, type-checked (name/description
    strings, parents a list of ids, fields a string mapping)."""
    out: dict = {}
    for k in ("name", "description"):
        if k in p:
            out[k] = str(p[k])
    if "parents" in p:
        ps = p["parents"]
        if not isinstance(ps, list):
            raise ControlError(f"{verb}: 'parents' must be a list of sample ids")
        out["parents"] = [str(x) for x in ps]
    if "fields" in p:
        fs = p["fields"]
        if not isinstance(fs, dict):
            raise ControlError(f"{verb}: 'fields' must be an object of strings")
        out["fields"] = {str(k): str(v) for k, v in fs.items()}
    return out


def _register_sample_verbs(s: ControlSurface, app, gui, on_gui) -> None:
    """sample.list / get / add / update / remove / current / set_current. Every
    verb runs on the GUI thread (the store and the tag catalog live there)."""
    from ..core.samples import sample_to_dict

    def _list(_):
        return [sample_to_dict(x) for x in _sample_store(app).visible()]
    s.query("sample.list", gui(_list),
            description="Every live sample in the lab-wide catalog, by name.",
            returns="[{id, name, description, parents, fields, created, modified, "
                    "origin_id, version, deleted}]")

    def _get(p):
        return sample_to_dict(_live_sample(_sample_store(app), "sample.get", p["id"]))
    s.query("sample.get", gui(_get),
            description="One live sample by id.",
            params={"id": {"type": "string", "required": True}},
            returns="the sample as a dict")

    def _add(p):
        name = str(p.get("name") or "").strip()
        if not name:
            raise ControlError("sample.add needs a non-empty 'name'")
        ch = _sample_changes("sample.add", p)
        try:
            new = _sample_store(app).create(name, ch.get("description", ""),
                                            ch.get("parents", ()), ch.get("fields"))
        except ValueError as exc:
            raise ControlError(f"sample.add: {exc}") from exc
        return sample_to_dict(new)
    s.register("sample.add", gui(_add),
               description="Create a sample (name, optional description, parents = the "
                           "sample ids it came from, free string fields).",
               params={"name": {"type": "string", "required": True},
                       "description": {"type": "string"},
                       "parents": {"type": "array", "items": {"type": "string"}},
                       "fields": {"type": "object"}},
               returns="the new sample as a dict")

    def _update(p):
        store = _sample_store(app)
        sid = str(p["id"])
        _live_sample(store, "sample.update", sid)
        ch = _sample_changes("sample.update", p)
        if not ch:
            raise ControlError("sample.update: nothing to change "
                               "(give name/description/parents/fields)")
        try:
            new = store.update(sid, **ch)
        except ValueError as exc:                   # a lineage cycle, unknown parent
            raise ControlError(f"sample.update: {exc}") from exc
        if new is None:
            raise ControlError(f"sample.update: no sample {sid!r}")
        return sample_to_dict(new)
    s.register("sample.update", gui(_update),
               description="Edit a sample's name/description/parents/fields. Parents "
                           "that would make the lineage circular are refused.",
               params={"id": {"type": "string", "required": True},
                       "name": {"type": "string"}, "description": {"type": "string"},
                       "parents": {"type": "array", "items": {"type": "string"}},
                       "fields": {"type": "object"}},
               returns="the updated sample as a dict")

    def _remove(p):
        store = _sample_store(app)
        sid = str(p["id"])
        _live_sample(store, "sample.remove", sid)
        store.remove(sid)          # tombstone; the app unmounts it if it was current
        return {"ok": True, "id": sid}
    s.register("sample.remove", gui(_remove),
               description="Delete a sample. Tombstoned so the delete propagates; tags "
                           "that reference it keep the ref (shown as a deleted sample) "
                           "and a mounted sample is unmounted.",
               params={"id": {"type": "string", "required": True}},
               returns="{ok, id}", destructive=True)

    def _current(p):
        from ..core.samples import current_sample_at
        t = _opt_number("sample.current", p, "t")

        def read():
            store = _sample_store(app)
            if t is None:
                at, sid = time.time(), app.current_sample()
            else:                        # the same per-machine origin current_sample uses
                at = t
                sid = current_sample_at(app.dashboard.markers, t, store.origin_id)
            return {"id": sid, "name": store.name_of(sid) if sid else None, "t": at}
        return on_gui(read, effect=False)
    s.query("sample.current", _current,
            description="The sample mounted on THIS machine now — or at data time 't' "
                        "(unix s) — from its 'sample' span tags (each setup on a hub "
                        "mounts its own).",
            params={"t": {"type": "number"}},
            returns="{id|null, name|null, t (the time asked about; now when omitted)}")

    def _set_current(p):
        sid = p.get("id")
        sid = str(sid) if sid else None
        if sid is not None:
            _live_sample(_sample_store(app), "sample.set_current", sid)
        try:
            tag = app.set_current_sample(sid)
        except ValueError as exc:
            raise ControlError(f"sample.set_current: {exc}") from exc
        return {"id": app.current_sample(), "tag": tag}
    s.register("sample.set_current", gui(_set_current),
               description="Mount a sample now (id), or unmount the current one "
                           "(id null/omitted). Opens/closes a 'sample' span tag; "
                           "tags made from now on carry the sample.",
               params={"id": {"type": "string"}},
               returns="{id|null (mounted now), tag|null (the span tag opened)}")
