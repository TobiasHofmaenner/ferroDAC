"""Repo hygiene guards: what is (and is not) tracked, and how CI pins its tooling.

- Build/test artifacts (coverage DBs, benchmark dumps, bytecode, node_modules) must
  not be committed: they leak local paths and churn on every run.
- Every GitHub Action is pinned to an immutable 40-hex commit SHA (a mutable tag
  like ``@v4`` can be re-pointed upstream); the tag goes in a trailing comment so
  Dependabot can bump both together.
- The in-app doc-view bundle (ferrodac/ui/web/dist) is committed, so the npm
  lockfile it was built from must be committed too, or CI cannot rebuild it
  reproducibly.

The git-backed checks skip outside a git checkout (an unpacked sdist, a copied tree).
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _tracked() -> set[str]:
    """Repo-relative paths git tracks, or skip when ROOT is not its own checkout."""
    try:
        top = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=True).stdout.strip()
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                             capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    if Path(top).resolve() != ROOT:
        pytest.skip("tests are not at the root of their own git checkout")
    return {p for p in out.decode("utf-8", "surrogateescape").split("\0") if p}


def _is_build_artifact(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return (
        name == ".coverage" or name.startswith(".coverage.")
        or name == "benchmark.json"
        or name.endswith((".pyc", ".pyo"))
        or "node_modules" in parts[:-1]
        or "htmlcov" in parts[:-1]
        or ".benchmarks" in parts[:-1]
        or (len(parts) == 1 and re.fullmatch(r"composition-.*\.png", name) is not None)
        or parts[0] == "testexp"
    )


def test_no_tracked_build_artifacts():
    bad = sorted(p for p in _tracked() if _is_build_artifact(p))
    assert not bad, f"build/test artifacts are tracked (git rm --cached them): {bad}"


def _workflow_files() -> list[Path]:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    assert files, f"no workflow files under {WORKFLOWS}"
    return files


_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")
_PINNED = re.compile(r"[^@\s]+@[0-9a-f]{40}")
_TAG_COMMENT = re.compile(r"\s+#\s*v\d")


def test_workflow_actions_are_sha_pinned():
    seen, bad = 0, []
    for wf in _workflow_files():
        for n, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            m = _USES.match(line)
            if not m:
                continue
            seen += 1
            ref, rest = m.group(1).strip("'\""), m.group(2)
            if not _PINNED.fullmatch(ref) or not _TAG_COMMENT.match(rest):
                bad.append(f"{wf.name}:{n}: {line.strip()}")
    assert seen, "found no 'uses:' steps; the scan is broken"
    assert not bad, ("actions must be pinned as owner/repo@<40-hex sha>  # vX.Y.Z:\n"
                     + "\n".join(bad))


def test_setup_uv_pins_the_uv_version():
    """An unpinned setup-uv installs whatever uv is newest on the day of the run."""
    seen, bad = 0, []
    for wf in _workflow_files():
        lines = wf.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            if "astral-sh/setup-uv@" not in line:
                continue
            seen += 1
            indent = len(line) - len(line.lstrip(" -"))
            block = []
            for nxt in lines[n + 1:]:
                if nxt.strip() and len(nxt) - len(nxt.lstrip(" ")) < indent:
                    break
                block.append(nxt)
            if not any(re.match(r"\s*version:\s*['\"]?\d+\.\d+\.\d+['\"]?\s*$", b)
                       for b in block):
                bad.append(f"{wf.name}:{n + 1}")
    assert seen, "found no setup-uv steps; the scan is broken"
    assert not bad, f"setup-uv steps without an exact `version:`: {bad}"


def test_web_lockfile_tracked():
    assert "ferrodac/ui/web/package-lock.json" in _tracked(), (
        "the committed web bundle needs its npm lockfile tracked to be rebuildable")
