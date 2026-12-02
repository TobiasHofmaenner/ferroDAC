"""The procedure contract: decorators, metadata read with ``ast``, the exec model
and the per-machine trust record (DESIGN §18.4 "The kind").

A procedure is a Python file. Its module-level constants (``ID``, ``TITLE``,
``HEADING``, ``DOC``, ``SINKS``, ``PARAMS``) say what it needs, and decorated
functions say when it runs. Two very different readers consume a file:

* **Metadata** (the add dialog, the cards, the menus) is read with ``ast`` only:
  the docstring, the constants through a literal evaluator, and the trigger
  decorators whose arguments are literals. Nothing in the file runs, so listing a
  folder of procedures never executes project code (§18.4 "Loading never runs
  project code by itself").
* **Execution** (``load_module``) mirrors the Python device (devices/python_device.py):
  ``compile()`` on the real path, so tracebacks name ``file:line``, then ``exec`` in
  a fresh namespace with full builtins. There is no sandbox; the trust record below
  is the only gate, and it is a consent record, not a security boundary.

The literal evaluator is ``ast.literal_eval`` plus arithmetic between numeric
constants, because the canonical example writes ``"timeout_s": 3 * 3600`` and a
lab will write ``2 * 60`` far more often than ``120``.
"""

from __future__ import annotations

import ast
import builtins
import json
import logging
import operator
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.connectors import default_config_dir
from ..core.wirecheck import is_safe_id
from ._files import atomic_write, bundle_shas, sha256_bytes, sha256_file

log = logging.getLogger("ferrodac.procedures")

#: Built-in procedures ship as data files here (no ``__init__.py``; packaged like
#: the guidance playbooks). Files under it are always trusted.
LIBRARY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library")

DEFAULT_DOC = "README.md"
_TRIGGERS_ATTR = "__ferrodac_triggers__"


# --------------------------------------------------------------------------- #
#  Exceptions
# --------------------------------------------------------------------------- #
class ProcedureError(Exception):
    """A procedure could not do what it was asked: an unrouted sink, a load error,
    incompatible units, a doc outside the project. Shown on the card."""


class Timeout(ProcedureError):
    """``wait_until`` / ``wait_for_tag`` passed its data-time deadline. Uncaught, it
    is a RESULT, not an alarm (§18.4 "Results are tags"): the runner files a
    ``warn`` result tag and renders the template with ``ok=False``."""

    def __init__(self, message: str, *, what: str = "", after: "float | None" = None,
                 deadline: "float | None" = None, timeout: "float | None" = None):
        super().__init__(message)
        self.what = what
        self.after = after
        self.deadline = deadline
        self.timeout = timeout


class Cancelled(BaseException):
    """The run was cancelled (instance disabled or removed, app closing). Derived
    from BaseException, like asyncio's CancelledError, so a handler's broad
    ``except Exception`` around a wait cannot swallow it and keep running."""


class ProcedureLoadError(ProcedureError):
    """The file failed to compile or exec; ``details`` holds the traceback."""

    def __init__(self, message: str, details: str = ""):
        super().__init__(message)
        self.details = details


# --------------------------------------------------------------------------- #
#  Triggers + decorators
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TagTrigger:
    """A local tag of ``kind`` (and ``label``, when given). The manual trigger too."""
    kind: str
    label: "str | None" = None


@dataclass(frozen=True)
class ThresholdTrigger:
    """``sink`` crossing ``below`` or ``above`` and holding for ``hold_s`` of data
    time (the state machine in triggers.ThresholdDetector)."""
    sink: str
    below: "float | None" = None
    above: "float | None" = None
    hold_s: float = 0.0


@dataclass(frozen=True)
class RecordingTrigger:
    """A recording closed (a ``recording`` tag gained its end)."""


@dataclass(frozen=True)
class EventTrigger:
    """The general case: ``fn(view, event) -> bool | key``, edge-triggered. ``fn`` is
    None in statically read metadata (the predicate exists only after exec)."""
    fn: "Callable | None" = None


@dataclass(frozen=True)
class SpanTrigger:
    """A window run (*Run over window…*, Build report)."""


def _attach(fn, trig) -> None:
    lst = getattr(fn, _TRIGGERS_ATTR, None)
    if lst is None:
        lst = []
        setattr(fn, _TRIGGERS_ATTR, lst)
    lst.append(trig)


def on_tag(kind: str, label: "str | None" = None):
    """Run the decorated ``handler(ctx, event)`` for a tag of ``kind``. A tag with
    ``refs: ["procedure:<id>"]`` fires only that instance; an untargeted one fires
    every enabled instance that declares the kind."""
    if not isinstance(kind, str) or not kind:
        raise ProcedureError("on_tag(kind=...) needs a non-empty kind")
    trig = TagTrigger(kind=kind, label=label)

    def deco(fn):
        _attach(fn, trig)
        return fn
    return deco


def on_threshold(sink: str, below: "float | None" = None, above: "float | None" = None,
                 hold_s: float = 0.0):
    """Run when ``sink`` goes below ``below`` (or above ``above``) and stays there
    for ``hold_s`` seconds of data time. Exactly one of ``below``/``above``."""
    if (below is None) == (above is None):
        raise ProcedureError("on_threshold needs exactly one of below= or above=")
    trig = ThresholdTrigger(sink=str(sink), below=None if below is None else float(below),
                            above=None if above is None else float(above),
                            hold_s=max(0.0, float(hold_s or 0.0)))

    def deco(fn):
        _attach(fn, trig)
        return fn
    return deco


def on_recording():
    """Run when a recording closes; the event is its tag."""
    def deco(fn):
        _attach(fn, RecordingTrigger())
        return fn
    return deco


def on_event(predicate: Callable):
    """Run when ``predicate(view, event)`` turns true (False→True fires once) or
    returns a new key (each distinct key fires once). ``view`` is restricted: the
    event, the params and the last value per sink; no reads, no waits."""
    if not callable(predicate):
        raise ProcedureError("on_event(fn) needs a callable predicate")
    trig = EventTrigger(fn=predicate)

    def deco(fn):
        _attach(fn, trig)
        return fn
    return deco


def on_span():
    """Run over a window (*Run over window…*, Build report); the handler scans
    history itself with ``ctx.read`` / ``ctx.tags``."""
    def deco(fn):
        _attach(fn, SpanTrigger())
        return fn
    return deco


# --------------------------------------------------------------------------- #
#  Metadata (ast only — nothing runs)
# --------------------------------------------------------------------------- #
@dataclass
class StaticHandler:
    """A handler as seen by ``ast``: its name and the triggers whose arguments were
    literals (an ``on_event`` predicate shows as ``EventTrigger(fn=None)``)."""
    name: str
    triggers: list = field(default_factory=list)


@dataclass
class ProcedureMeta:
    id: str
    title: str
    heading: str
    doc: str
    sinks: dict
    params: dict
    docstring: str
    path: str
    handlers: list = field(default_factory=list)        # [StaticHandler]
    error: str = ""                                      # why the file is unusable
    warnings: list = field(default_factory=list)

    @property
    def triggers(self) -> list:
        return [t for h in self.handlers for t in h.triggers]

    @property
    def manual_kinds(self) -> list:
        """The tag kinds that start this procedure by hand (chart menu, ▶ Run at…)."""
        out: list = []
        for t in self.triggers:
            if isinstance(t, TagTrigger) and t.kind not in out:
                out.append(t.kind)
        return out

    @property
    def title_line(self) -> str:
        return (self.docstring.strip().splitlines() or [""])[0]


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
           ast.Mod: operator.mod, ast.Pow: operator.pow}
_UNOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def literal(node: ast.AST) -> Any:
    """``ast.literal_eval`` plus arithmetic between numeric constants (``3 * 3600``,
    ``1e-3 / 2``). Raises ValueError for anything else, so a computed constant is
    reported instead of run."""
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        a, b = literal(node.left), literal(node.right)
        if not (_is_num(a) and _is_num(b)):
            raise ValueError("arithmetic on non-numbers")
        if isinstance(node.op, ast.Pow) and abs(b) > 64:
            raise ValueError("exponent too large")
        return _BINOPS[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNOPS:
        v = literal(node.operand)
        if not _is_num(v):
            raise ValueError("sign on a non-number")
        return _UNOPS[type(node.op)](v)
    if isinstance(node, ast.Dict):
        out = {}
        for k, v in zip(node.keys, node.values, strict=True):
            if k is None:
                raise ValueError("dict unpacking")
            out[literal(k)] = literal(v)
        return out
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items = [literal(e) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(items)
        return set(items) if isinstance(node, ast.Set) else items
    return ast.literal_eval(node)


def normalise_params(raw) -> dict:
    """``PARAMS`` as ``{name: {"value", "unit", "label"}}``: a bare value becomes
    ``{"value": v, "unit": "", "label": name}``; a dict keeps its value and fills
    the rest."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for name, spec in raw.items():
        name = str(name)
        if isinstance(spec, dict) and "value" in spec:
            out[name] = {"value": spec.get("value"), "unit": str(spec.get("unit") or ""),
                         "label": str(spec.get("label") or name)}
        else:
            out[name] = {"value": spec, "unit": "", "label": name}
    return out


def normalise_sinks(raw) -> dict:
    """``SINKS`` as ``{name: {"dtype", "unit", "required", "label"}}`` (a list of
    names is accepted too). Defaults: float, no unit, required, label = name."""
    out: dict = {}
    if isinstance(raw, (list, tuple)):
        raw = {str(n): {} for n in raw}
    if not isinstance(raw, dict):
        return out
    for name, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {}
        out[str(name)] = {"dtype": str(spec.get("dtype") or "float"),
                          "unit": str(spec.get("unit") or ""),
                          "required": bool(spec.get("required", True)),
                          "label": str(spec.get("label") or name)}
    return out


_DECORATORS = ("on_tag", "on_threshold", "on_recording", "on_event", "on_span")


def _deco_name(node: ast.AST) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ""


def _static_trigger(call: ast.AST, warnings: list):
    """One decorator as a trigger, from literal arguments only; None (with a
    warning) when an argument is computed — that trigger then exists only once the
    file is exec'd."""
    name = _deco_name(call)
    if name == "on_event":
        return EventTrigger(fn=None)
    if name == "on_recording":
        return RecordingTrigger()
    if name == "on_span":
        return SpanTrigger()
    if not isinstance(call, ast.Call):
        warnings.append(f"@{name} needs arguments")
        return None
    names = {"on_tag": ("kind", "label"),
             "on_threshold": ("sink", "below", "above", "hold_s")}[name]
    try:
        kw = dict(zip(names, (literal(a) for a in call.args), strict=False))
        for k in call.keywords:
            if k.arg is None:
                raise ValueError("**kwargs")
            kw[k.arg] = literal(k.value)
        if name == "on_tag":
            return TagTrigger(kind=str(kw["kind"]), label=kw.get("label"))
        return ThresholdTrigger(sink=str(kw["sink"]), below=kw.get("below"),
                                above=kw.get("above"), hold_s=float(kw.get("hold_s") or 0))
    except (ValueError, KeyError, TypeError, SyntaxError) as e:
        warnings.append(f"@{name} at line {getattr(call, 'lineno', '?')}: "
                        f"arguments are not literals ({e})")
        return None


def parse_metadata(source: str, path: str) -> ProcedureMeta:
    """Metadata from ``source`` (the text of ``path``) without running it. Never
    raises: a broken file comes back with ``error`` set and defaults elsewhere."""
    stem = os.path.splitext(os.path.basename(path))[0]
    consts: dict = {}
    warnings: list = []
    handlers: list = []
    docstring = ""
    error = ""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as e:
        tree = None
        error = f"syntax error at line {e.lineno}: {e.msg}"
    if tree is not None:
        docstring = ast.get_docstring(tree) or ""
        for node in tree.body:
            targets: list = []
            value = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            for tgt in targets:
                if isinstance(tgt, ast.Name) and tgt.id in ("ID", "TITLE", "HEADING",
                                                             "DOC", "SINKS", "PARAMS"):
                    try:
                        consts[tgt.id] = literal(value) if value is not None else None
                    except (ValueError, TypeError, SyntaxError, ZeroDivisionError) as e:
                        warnings.append(f"{tgt.id} at line {node.lineno} is not a "
                                        f"literal ({e}); ignored")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                trigs = []
                for d in node.decorator_list:
                    if _deco_name(d) in _DECORATORS:
                        trig = _static_trigger(d, warnings)
                        if trig is not None:
                            trigs.append(trig)
                if trigs or node.name == "run":
                    handlers.append(StaticHandler(name=node.name, triggers=trigs))
    pid = consts.get("ID")
    pid = stem if pid is None else pid
    if not error and not is_safe_id(pid):
        error = (f"ID {pid!r} is not a safe id (a letter or digit, then letters, "
                 "digits, '_' or '-')")
    pid = str(pid)
    title = str(consts.get("TITLE") or pid)
    sinks = normalise_sinks(consts.get("SINKS"))
    for s in sinks:
        if not is_safe_id(s) and not error:
            error = f"sink name {s!r} is not a safe id"
    meta = ProcedureMeta(id=pid, title=title,
                         heading=str(consts.get("HEADING") or title),
                         doc=str(consts.get("DOC") or DEFAULT_DOC),
                         sinks=sinks, params=normalise_params(consts.get("PARAMS")),
                         docstring=docstring, path=path, error=error, warnings=warnings)
    # handlers with no triggers survive only as the implicit-manual candidate `run`
    has_tag = any(isinstance(t, TagTrigger) for h in handlers for t in h.triggers)
    for h in handlers:
        if h.name == "run" and not has_tag:
            h.triggers.insert(0, TagTrigger(kind=meta.id))
    meta.handlers = [h for h in handlers if h.triggers]
    return meta


def load_metadata(path: str) -> ProcedureMeta:
    """``parse_metadata`` of the file at ``path`` (an unreadable file comes back
    with ``error`` set)."""
    try:
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
    except (OSError, UnicodeDecodeError) as e:
        stem = os.path.splitext(os.path.basename(path))[0]
        return ProcedureMeta(id=stem, title=stem, heading=stem, doc=DEFAULT_DOC,
                             sinks={}, params={}, docstring="", path=path,
                             error=f"cannot read the file: {e}")
    return parse_metadata(source, path)


# --------------------------------------------------------------------------- #
#  Execution
# --------------------------------------------------------------------------- #
@dataclass
class Handler:
    name: str
    fn: Callable
    triggers: tuple


@dataclass
class LoadedProcedure:
    meta: ProcedureMeta
    namespace: dict
    handlers: list                       # [Handler]
    sha: str = ""

    def handlers_for(self, trig_type) -> list:
        return [h for h in self.handlers if any(isinstance(t, trig_type) for t in h.triggers)]


def load_module(path: str) -> LoadedProcedure:
    """Compile ``path`` on its real path and exec it in a fresh namespace (full
    builtins, no sandbox), then collect the decorated handlers. A ``run`` function
    in a file that declares no ``on_tag`` gets the implicit manual trigger
    ``on_tag(kind=ID)``. Raises ProcedureLoadError with the traceback text."""
    import traceback
    meta = load_metadata(path)
    if meta.error:
        raise ProcedureLoadError(meta.error)
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        sha = sha256_file(path)
        code = compile(raw, path, "exec")
    except (OSError, SyntaxError, ValueError) as e:
        raise ProcedureLoadError(f"{os.path.basename(path)}: {e}",
                                 traceback.format_exc()) from e
    ns: dict = {"__name__": f"ferrodac_procedure_{meta.id}", "__file__": path,
                "__builtins__": builtins}
    try:
        exec(code, ns)   # noqa: S102 — by design: a procedure is the user's own code
    except Exception as e:
        log.warning("procedure %s failed to load", path, exc_info=True)
        raise ProcedureLoadError(f"{os.path.basename(path)}: {type(e).__name__}: {e}",
                                 traceback.format_exc()) from e
    handlers: list = []
    for name, obj in ns.items():
        trigs = getattr(obj, _TRIGGERS_ATTR, None) if callable(obj) else None
        if trigs and not name.startswith("__"):
            handlers.append(Handler(name=name, fn=obj, triggers=tuple(trigs)))
    run = ns.get("run")
    if callable(run) and not any(isinstance(t, TagTrigger)
                                 for h in handlers for t in h.triggers):
        manual = TagTrigger(kind=meta.id)
        for h in handlers:
            if h.fn is run:
                h.triggers = (manual, *h.triggers)
                break
        else:
            handlers.insert(0, Handler(name="run", fn=run, triggers=(manual,)))
    return LoadedProcedure(meta=meta, namespace=ns, handlers=handlers, sha=sha)


# --------------------------------------------------------------------------- #
#  Trust (per machine: default_config_dir()/procedures/trusted.json)
# --------------------------------------------------------------------------- #
_TRUST_LOCK = threading.Lock()


def trust_file() -> str:
    return os.path.join(default_config_dir(), "procedures", "trusted.json")


def is_builtin(path: str) -> bool:
    try:
        real = os.path.realpath(path)
        root = os.path.realpath(LIBRARY_DIR)
        return os.path.commonpath([root, real]) == root
    except ValueError:                          # different drives on Windows
        return False


def _read_trust() -> dict:
    try:
        with open(trust_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning("procedures: unreadable trust record %s; nothing is trusted",
                    trust_file(), exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def bundle_sha(path: str) -> str:
    """The trust fingerprint of the procedure at ``path``: sha256 over its ``.py``
    and its companion templates (``<stem>.md``, ``templates/<stem>.*``), so an
    edited, added or removed template asks the trust question again like edited
    code does. Raises OSError when the ``.py`` cannot be read."""
    shas = bundle_shas(path)
    if not shas.get("@py"):
        sha256_file(path)                  # raises the real OSError
        raise OSError(f"cannot read {path}")
    return sha256_bytes(json.dumps(sorted(shas.items())).encode("utf-8"))


def is_trusted(path: str) -> bool:
    """Whether ``path`` may be exec'd without asking: a built-in, or a procedure
    whose current bundle fingerprint (``bundle_sha``: the code plus its companion
    templates) is the one recorded for its real path. An edit to either asks
    again."""
    if is_builtin(path):
        return True
    try:
        sha = bundle_sha(path)
    except OSError:
        return False
    with _TRUST_LOCK:
        return _read_trust().get(os.path.realpath(path)) == sha


def trust(path: str) -> str:
    """Record the current content of ``path`` (and its companion templates) as
    trusted on this machine; returns the fingerprint recorded. Raises OSError when
    the file cannot be read."""
    sha = bundle_sha(path)
    with _TRUST_LOCK:
        data = _read_trust()
        data[os.path.realpath(path)] = sha
        atomic_write(trust_file(), json.dumps(data, indent=1, sort_keys=True) + "\n")
    return sha
