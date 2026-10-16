"""Silent broad-exception-handler check: R1 of the exception policy
(ferrodac/core/errors.py), as a ratchet.

    python tools/check_excepts.py [--json] [--update [--allow-increase]]

Parses (``ast``, nothing is imported or run) every ``.py`` file in the R1 scope:
``ferrodac/core``, ``ferrodac/store``, ``ferrodac/net``, ``ferrodac/devices`` and
``server/hub`` whole, and in ``ferrodac/ui`` only the handlers inside a function
whose name, leading underscores ignored, matches ``save*``, ``load*``,
``write*``, ``export*``, ``restore*``, ``*autosave*`` or ``flush*`` (the handler's
own function or any function enclosing it).

A broad handler (``except Exception``, ``except BaseException``, a bare
``except:``, or a tuple naming one of them) is SILENT unless one of these holds:

* its body has a ``raise`` (a re-raise or a new exception);
* it calls ``report(...)`` or ``errors.report(...)``;
* it calls a log method at WARNING or above: ``.warning``, ``.warn`` (not
  ``warnings.warn``), ``.error``, ``.exception``, ``.critical``, ``.fatal``, or
  ``.log(level, ...)`` with ``logging.WARNING``/``ERROR``/``CRITICAL``/``FATAL``
  or a number >= 30 as the level. DEBUG and INFO do not count;
* it calls a helper defined in the same file whose own body does one of the
  two above (``name(...)`` for a function, ``self.name(...)`` /
  ``cls.name(...)`` for a method; one level deep, matched by name);
* its ``except`` line carries ``# silent-ok: <reason>``.

Calls nested inside a ``def`` or ``lambda`` within the handler do not count.
The check is a floor, not the whole rule: it cannot tell whether a WARNING
carries ``exc_info`` or names the failing object (R1, R2), or whether a helper
logs on every path.

Each silent handler is keyed ``(path, qualname, ordinal)``: the repo-relative
path with forward slashes, the enclosing class/function chain (``<module>`` at
top level), and the handler's index among that qualname's silent handlers in
source order. The baseline ``tools/baselines/silent_excepts.json`` holds the
grandfathered keys, ``{path: ["qualname#ordinal", ...]}``.

* A silent handler whose key is not in the baseline FAILS (exit 1): no function
  may gain a silent handler. Give it a record, or ``# silent-ok: <reason>``.
* A baseline key with no silent handler any more passes, with a hint to
  re-record the baseline (``--update``) so the fix is locked in.

``--update`` writes the current keys as the baseline; it refuses to add a key
unless ``--allow-increase`` is given. ``--json`` prints the current silent
handlers (with their line numbers) instead of comparing.

Exit status: 0 pass, 1 new silent handler (or a refused --update), 2 a file in
scope could not be read or parsed.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(ROOT, "tools", "baselines", "silent_excepts.json")

#: Checked whole.
SCOPE_DIRS = ("ferrodac/core", "ferrodac/store", "ferrodac/net", "ferrodac/devices",
              "server/hub")
#: Checked only inside persistence/control functions (UI_FUNCS).
UI_DIR = "ferrodac/ui"
UI_FUNCS = ("save*", "load*", "write*", "export*", "restore*", "*autosave*", "flush*")
_SKIP_DIRS = {"__pycache__", "node_modules", "web"}

_BROAD = {"Exception", "BaseException"}
_LOG_METHODS = {"warning", "warn", "error", "exception", "critical", "fatal"}
_LOG_LEVELS = {"WARNING", "WARN", "ERROR", "CRITICAL", "FATAL"}
_SILENT_OK = re.compile(r"#\s*silent-ok:\s*\S")


@dataclass(frozen=True)
class Finding:
    path: str
    qualname: str
    ordinal: int
    line: int

    @property
    def key(self) -> tuple[str, str]:
        """(path, "qualname#ordinal") — the baseline's key."""
        return self.path, f"{self.qualname}#{self.ordinal}"


# --- the analysis (pure; unit-tested in tests/test_check_excepts.py) -----------

def scope_of(path: str) -> str | None:
    """'all' (every handler), 'ui' (persistence/control functions only) or None
    (out of scope) for a repo-relative, forward-slash ``path``."""
    if any(path == d or path.startswith(d + "/") for d in SCOPE_DIRS):
        return "all"
    if path.startswith(UI_DIR + "/"):
        return "ui"
    return None


def _is_broad(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    for e in (t.elts if isinstance(t, ast.Tuple) else [t]):
        name = e.id if isinstance(e, ast.Name) else getattr(e, "attr", None)
        if name in _BROAD:
            return True
    return False


def _walk_local(nodes):
    """Every node under ``nodes`` without descending into a nested def,
    lambda or class (code there does not run as part of the handler)."""
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
    stack = [n for n in nodes if not isinstance(n, nested)]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(c for c in ast.iter_child_nodes(n) if not isinstance(c, nested))


def _is_record_call(call: ast.Call) -> bool:
    """A report() call or a log call at WARNING or above."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id == "report"
    if not isinstance(f, ast.Attribute):
        return False
    if f.attr == "report":
        return isinstance(f.value, ast.Name) and f.value.id == "errors"
    if f.attr in _LOG_METHODS:
        return not (f.attr == "warn" and isinstance(f.value, ast.Name)
                    and f.value.id == "warnings")
    if f.attr == "log" and call.args:
        lvl = call.args[0]
        if isinstance(lvl, ast.Attribute):
            return lvl.attr in _LOG_LEVELS
        if isinstance(lvl, ast.Name):
            return lvl.id in _LOG_LEVELS
        if isinstance(lvl, ast.Constant) and isinstance(lvl.value, int):
            return lvl.value >= 30
    return False


def _records(nodes) -> bool:
    return any(isinstance(n, ast.Call) and _is_record_call(n) for n in _walk_local(nodes))


def _reporting_helpers(tree: ast.AST) -> tuple[set, set]:
    """(function names, method names) defined in this file whose own body makes
    a record call (report / WARNING+ log)."""
    funcs: set = set()
    methods: set = set()

    def visit(node, in_class: bool):
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _records(c.body):
                    (methods if in_class else funcs).add(c.name)
                visit(c, False)
            elif isinstance(c, ast.ClassDef):
                visit(c, True)
            else:
                visit(c, in_class)

    visit(tree, False)
    return funcs, methods


def _calls_helper(nodes, funcs: set, methods: set) -> bool:
    for n in _walk_local(nodes):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Name) and f.id in funcs:
            return True
        if (isinstance(f, ast.Attribute) and f.attr in methods
                and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls")):
            return True
    return False


def _ui_func(name: str) -> bool:
    bare = name.lstrip("_")
    return any(fnmatch.fnmatchcase(bare, pat) for pat in UI_FUNCS)


def check_source(source: str, path: str) -> list[Finding]:
    """The silent broad handlers in ``source``, read as the repo file ``path``
    (which sets the scope). Raises SyntaxError for source that does not parse."""
    scope = scope_of(path)
    if scope is None:
        return []
    tree = ast.parse(source, filename=path)
    lines = source.splitlines()
    funcs, methods = _reporting_helpers(tree)
    found: list[tuple[str, int]] = []          # (qualname, line), source order

    def visit(node, chain: list, funcs_chain: list):
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(c, chain + [c.name], funcs_chain + [c.name])
                continue
            if isinstance(c, ast.ClassDef):
                visit(c, chain + [c.name], funcs_chain)
                continue
            if (isinstance(c, ast.ExceptHandler) and _is_broad(c)
                    and (scope == "all" or any(_ui_func(f) for f in funcs_chain))):
                line = lines[c.lineno - 1] if c.lineno <= len(lines) else ""
                silent = not (_SILENT_OK.search(line)
                              or any(isinstance(n, ast.Raise) for n in _walk_local(c.body))
                              or _records(c.body)
                              or _calls_helper(c.body, funcs, methods))
                if silent:
                    found.append((".".join(chain) or "<module>", c.lineno))
            visit(c, chain, funcs_chain)

    visit(tree, [], [])
    found.sort(key=lambda f: f[1])
    out: list[Finding] = []
    seen: dict[str, int] = {}
    for qual, line in found:
        n = seen.get(qual, 0)
        seen[qual] = n + 1
        out.append(Finding(path, qual, n, line))
    return out


def scope_files(root: str = ROOT) -> list[str]:
    """Repo-relative, forward-slash paths of every .py file in the R1 scope."""
    out = []
    for top in SCOPE_DIRS + (UI_DIR,):
        for dp, dns, fns in os.walk(os.path.join(root, top)):
            dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS)
            for fn in sorted(fns):
                if fn.endswith(".py"):
                    rel = os.path.relpath(os.path.join(dp, fn), root)
                    out.append(rel.replace(os.sep, "/"))
    return out


def check_tree(root: str = ROOT) -> list[Finding]:
    """Every silent handler in scope under ``root``. Raises OSError / SyntaxError
    for a file that cannot be read or parsed."""
    out: list[Finding] = []
    for rel in scope_files(root):
        with open(os.path.join(root, rel), encoding="utf-8") as fh:
            out.extend(check_source(fh.read(), rel))
    return out


def to_json(findings) -> dict[str, list[str]]:
    """Baseline file shape: {path: ["qualname#ordinal", ...]}, sorted."""
    out: dict[str, list[str]] = {}
    for path, k in sorted(f.key for f in findings):
        out.setdefault(path, []).append(k)
    return out


def from_json(data: dict) -> set[tuple[str, str]]:
    return {(path, k) for path, keys in data.items() for k in keys}


def compare(findings, baseline: set) -> tuple[list[Finding], list[tuple[str, str]]]:
    """(findings not in the baseline — failures, baseline keys no longer found —
    hints)."""
    current = {f.key for f in findings}
    new = [f for f in findings if f.key not in baseline]
    gone = sorted(baseline - current)
    return new, gone


# --- CLI ------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true",
                    help="print the current silent handlers as JSON, no comparison")
    ap.add_argument("--update", action="store_true",
                    help="re-record tools/baselines/silent_excepts.json")
    ap.add_argument("--allow-increase", action="store_true",
                    help="with --update: accept new keys")
    args = ap.parse_args(argv)
    if args.allow_increase and not args.update:
        ap.error("--allow-increase only applies with --update")

    try:
        findings = check_tree()
    except (OSError, SyntaxError, UnicodeDecodeError) as e:
        print(f"check_excepts: {e}", file=sys.stderr)
        return 2
    if args.json:
        json.dump([{"path": f.path, "qualname": f.qualname, "ordinal": f.ordinal,
                    "line": f.line} for f in findings], sys.stdout, indent=1)
        print()
        return 0
    try:
        with open(BASELINE, encoding="utf-8") as fh:
            baseline = from_json(json.load(fh))
    except FileNotFoundError:
        baseline = set()
    new, gone = compare(findings, baseline)
    rel = os.path.relpath(BASELINE, ROOT).replace("\\", "/")

    if args.update:
        if new and not args.allow_increase:
            for f in new:
                print(f"  {f.path}:{f.line} {f.qualname}#{f.ordinal}")
            print(f"silent excepts: NOT updating {rel}: {len(new)} new key(s); pass "
                  "--allow-increase if that is intended")
            return 1
        with open(BASELINE, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(to_json(findings), fh, indent=1, sort_keys=True)
            fh.write("\n")
        print(f"silent excepts: wrote {rel} ({len(findings)} handlers)")
        return 0

    for f in new:
        print(f"FAIL {f.path}:{f.line} {f.qualname}#{f.ordinal} -- silent broad "
              "except (re-raise, report(), log at WARNING+, or '# silent-ok: <why>')")
    if gone:
        print(f"silent excepts: {len(gone)} grandfathered handler(s) fixed -- run "
              f"`python tools/check_excepts.py --update` and commit {rel}:")
        for path, k in gone:
            print(f"  {path} {k}")
    verdict = "OK" if not new else f"FAILED ({len(new)} new)"
    print(f"silent excepts: {len(findings)} in scope (baseline {len(baseline)}) -- {verdict}")
    return 0 if not new else 1


if __name__ == "__main__":
    sys.exit(main())
