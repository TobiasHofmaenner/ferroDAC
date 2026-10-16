"""Lint ratchet: ruff, pyright and broad-except finding counts may only shrink.

    python tools/lint_ratchet.py {ruff|pyright|excepts} [--update [--allow-increase]]

Run it in the locked environment with the lint group installed (``uv sync --group
lint``; ``make lint`` / ``make lint-baseline`` do that). Each check runs its tool
over the repo as configured in pyproject.toml ([tool.ruff], [tool.pyright]),
reduces the tool's JSON report to a count per (path, code), and compares those
counts with the committed baseline tools/baselines/<check>.json. Paths are
repo-relative with forward slashes and there are no line numbers, so an edit that
merely moves a finding does not touch the baseline, and a Windows run keys the
same as a Linux one.

* A (path, code) key that the baseline does not have, or a count above the
  baseline's, FAILS (exit 1).
* A count below the baseline passes, with a hint to re-record the baseline
  (``make lint-baseline``) so the improvement is locked in.
* Zero-tolerance codes FAIL at any count, whatever the baseline says: undefined
  names (F821, pyright reportUndefinedVariable), redefinitions (F811), broken
  comparisons and statements (F63*, F7*), and syntax/IO errors (E9*, ruff's
  ``invalid-syntax``).

``--update`` writes the current counts as the new baseline. It refuses when a
count would grow or a key would be added unless ``--allow-increase`` is given,
and it always refuses while a zero-tolerance finding exists.

``ruff`` and ``excepts`` share one ruff run: ``excepts`` owns the broad and silent
exception-handler codes (BLE001, S110, S112) and ``ruff`` owns every other code,
so each has its own baseline. ``pyright`` counts error and warning diagnostics,
keyed by rule.

Exit status: 0 pass, 1 ratchet failure (or a refused --update), 2 the tool could
not run or its output could not be read.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE_DIR = os.path.join(ROOT, "tools", "baselines")
CHECKS = ("ruff", "pyright", "excepts")

#: Codes that fail at any count, baseline or not (fnmatch patterns).
ZERO_TOLERANCE = ("F821", "F811", "F63*", "F7*", "E9*", "invalid-syntax",
                  "reportUndefinedVariable")
#: The broad / silent exception-handler codes the ``excepts`` check owns.
EXCEPT_CODES = frozenset({"BLE001", "S110", "S112"})
#: The code a ruff syntax error is counted under (older ruff reports code null).
RUFF_SYNTAX = "invalid-syntax"

Counts = dict[tuple[str, str], int]


class ToolError(RuntimeError):
    """The linter could not run, or its output could not be read (exit 2)."""


# --- pure helpers (unit-tested in tests/test_lint_ratchet.py) -----------------

_DRIVE = re.compile(r"^[A-Za-z]:/")


def normalise_path(path: str, root: str) -> str:
    """``path`` relative to ``root`` with forward slashes.

    Works on POSIX and Windows spellings alike (backslashes, a drive letter in
    either case), so baselines recorded on one OS match runs on the other. A path
    outside ``root`` is returned with forward slashes, unchanged otherwise."""
    p = path.replace("\\", "/")
    r = root.replace("\\", "/").rstrip("/") + "/"
    if _DRIVE.match(r):     # Windows paths compare case-insensitively
        if p.lower().startswith(r.lower()):
            p = p[len(r):]
    elif p.startswith(r):
        p = p[len(r):]
    while p.startswith("./"):
        p = p[2:]
    return p


def is_zero_tolerance(code: str) -> bool:
    return any(fnmatch.fnmatchcase(code, pat) for pat in ZERO_TOLERANCE)


def reduce_ruff(findings: list[dict], root: str) -> Counts:
    """Count ruff's ``--output-format json`` findings per (path, code)."""
    counts: Counts = {}
    for f in findings:
        key = (normalise_path(f["filename"], root), f.get("code") or RUFF_SYNTAX)
        counts[key] = counts.get(key, 0) + 1
    return counts


def reduce_pyright(report: dict, root: str) -> Counts:
    """Count pyright's ``--outputjson`` error and warning diagnostics per (path,
    rule). A diagnostic without a rule is counted as ``unruled-<severity>``."""
    counts: Counts = {}
    for d in report.get("generalDiagnostics", []):
        sev = d.get("severity")
        if sev not in ("error", "warning"):
            continue
        key = (normalise_path(d["file"], root), d.get("rule") or f"unruled-{sev}")
        counts[key] = counts.get(key, 0) + 1
    return counts


def split_excepts(counts: Counts) -> tuple[Counts, Counts]:
    """(the ``ruff`` check's counts, the ``excepts`` check's counts)."""
    rest = {k: n for k, n in counts.items() if k[1] not in EXCEPT_CODES}
    exc = {k: n for k, n in counts.items() if k[1] in EXCEPT_CODES}
    return rest, exc


def to_json(counts: Counts) -> dict[str, dict[str, int]]:
    """Baseline file shape: {path: {code: count}}, sorted, zero counts dropped."""
    out: dict[str, dict[str, int]] = {}
    for (path, code), n in sorted(counts.items()):
        if n > 0:
            out.setdefault(path, {})[code] = n
    return out


def from_json(data: dict[str, dict[str, int]]) -> Counts:
    return {(path, code): int(n)
            for path, codes in data.items() for code, n in codes.items()}


@dataclass
class Comparison:
    """``failures`` fail the check; ``hints`` are counts that shrank."""
    failures: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    zero_tolerance: list[str] = field(default_factory=list)
    increases: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def compare(current: Counts, baseline: Counts) -> Comparison:
    """Check ``current`` counts against ``baseline`` (see the module docstring)."""
    res = Comparison()
    for (path, code), n in sorted(current.items()):
        if n <= 0:
            continue
        base = baseline.get((path, code), 0)
        if is_zero_tolerance(code):
            msg = f"{path}: {code} x{n} -- zero tolerance, the baseline does not apply"
            res.zero_tolerance.append(msg)
            res.failures.append(msg)
        elif base == 0:
            msg = f"{path}: {code} x{n} -- new (not in the baseline)"
            res.increases.append(msg)
            res.failures.append(msg)
        elif n > base:
            msg = f"{path}: {code} {base} -> {n} -- grew"
            res.increases.append(msg)
            res.failures.append(msg)
        elif n < base:
            res.hints.append(f"{path}: {code} {base} -> {n}")
    for (path, code), base in sorted(baseline.items()):
        if base > 0 and current.get((path, code), 0) <= 0:
            res.hints.append(f"{path}: {code} {base} -> 0")
    return res


def refuse_update(comparison: Comparison, allow_increase: bool) -> str | None:
    """Why ``--update`` must not write this baseline, or None when it may."""
    if comparison.zero_tolerance:
        return ("zero-tolerance findings are never baselined; fix them first")
    if comparison.increases and not allow_increase:
        return ("the update would raise the baseline; pass --allow-increase "
                "if that is intended")
    return None


# --- running the tools ---------------------------------------------------------

def _run(cmd: list[str], ok_codes: tuple[int, ...]) -> str:
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8")
    except OSError as e:
        raise ToolError(f"could not run {cmd[0]}: {e}") from e
    if proc.returncode not in ok_codes:
        raise ToolError(f"{cmd[2]} exited {proc.returncode} "
                        f"(is the lint group installed? uv sync --group lint)\n"
                        f"{(proc.stderr.strip() or proc.stdout.strip())[:2000]}")
    return proc.stdout


def _json_document(text: str, tool: str):
    """The JSON document in a tool's stdout. Lines before it (such as pyright's
    first-run download notices) are skipped: parsing starts at the first line
    that begins with '{' or '[' and parses to the end."""
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.lstrip()[:1] in ("{", "["):
            try:
                return json.loads(text[offset:])
            except ValueError:
                pass
        offset += len(line)
    raise ToolError(f"{tool} printed no readable JSON:\n{text[:2000]}")


def ruff_counts() -> Counts:
    out = _run([sys.executable, "-m", "ruff", "check", "--output-format=json",
                "--exit-zero", "."], ok_codes=(0,))
    findings = _json_document(out, "ruff")
    if not isinstance(findings, list):
        raise ToolError("ruff JSON is not a list of findings")
    return reduce_ruff(findings, ROOT)


def pyright_counts() -> Counts:
    # --pythonpath: resolve imports in THIS interpreter's environment (the locked
    # project env under `uv run`), not whatever `python` is first on PATH.
    out = _run([sys.executable, "-m", "pyright", "--outputjson",
                "--pythonpath", sys.executable], ok_codes=(0, 1))
    report = _json_document(out, "pyright")
    if not isinstance(report, dict) or not report.get("summary", {}).get("filesAnalyzed"):
        raise ToolError("pyright analysed no files; check [tool.pyright] include")
    return reduce_pyright(report, ROOT)


def current_counts(check: str) -> Counts:
    if check == "pyright":
        return pyright_counts()
    rest, exc = split_excepts(ruff_counts())
    return exc if check == "excepts" else rest


# --- CLI ------------------------------------------------------------------------

def baseline_path(check: str) -> str:
    return os.path.join(BASELINE_DIR, f"{check}.json")


def load_baseline(check: str) -> Counts:
    try:
        with open(baseline_path(check), encoding="utf-8") as fh:
            return from_json(json.load(fh))
    except FileNotFoundError:
        return {}


def write_baseline(check: str, counts: Counts) -> None:
    os.makedirs(BASELINE_DIR, exist_ok=True)
    with open(baseline_path(check), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(to_json(counts), fh, indent=1, sort_keys=True)
        fh.write("\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("check", choices=CHECKS)
    ap.add_argument("--update", action="store_true",
                    help="re-record tools/baselines/<check>.json from the current counts")
    ap.add_argument("--allow-increase", action="store_true",
                    help="with --update: accept new keys and grown counts")
    args = ap.parse_args(argv)
    if args.allow_increase and not args.update:
        ap.error("--allow-increase only applies with --update")

    try:
        current = current_counts(args.check)
    except ToolError as e:
        print(f"{args.check}: {e}", file=sys.stderr)
        return 2
    baseline = load_baseline(args.check)
    cmp = compare(current, baseline)
    rel = os.path.relpath(baseline_path(args.check), ROOT).replace("\\", "/")
    total = sum(current.values())

    if args.update:
        why = refuse_update(cmp, args.allow_increase)
        if why:
            for msg in cmp.zero_tolerance + cmp.increases:
                print(f"  {msg}")
            print(f"{args.check}: NOT updating {rel}: {why}")
            return 1
        write_baseline(args.check, current)
        print(f"{args.check}: wrote {rel} ({total} findings in {len(current)} "
              f"(path, code) keys)")
        return 0

    for msg in cmp.failures:
        print(f"FAIL {msg}")
    if cmp.hints:
        print(f"{args.check}: {len(cmp.hints)} count(s) shrank -- run "
              f"`make lint-baseline` and commit {rel} to lock that in:")
        for msg in cmp.hints:
            print(f"  {msg}")
    verdict = "OK" if cmp.ok else f"FAILED ({len(cmp.failures)})"
    print(f"{args.check}: {total} findings (baseline {sum(baseline.values())}) -- {verdict}")
    return 0 if cmp.ok else 1


if __name__ == "__main__":
    sys.exit(main())
