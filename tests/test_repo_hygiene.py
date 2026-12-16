"""Repo hygiene guards: what is (and is not) tracked, and how CI pins its tooling.

- Build/test artifacts (coverage DBs, benchmark dumps, bytecode, node_modules) must
  not be committed: they leak local paths and churn on every run.
- Every GitHub Action is pinned to an immutable 40-hex commit SHA (a mutable tag
  like ``@v4`` can be re-pointed upstream); the tag goes in a trailing comment so
  Dependabot can bump both together. A local ``./`` reusable workflow is exempt: it
  runs from the same commit as its caller.
- Every ``uv sync`` in CI is ``--locked``: it fails on a stale uv.lock instead of
  silently re-resolving.
- A release is gated on the whole test workflow: both build jobs need it, and only
  the single tag-gated release job may write to the repo (contents: write).
- Every pytest run in the test workflow is parallel (pytest-xdist ``-n``), and a job
  that uploads coverage measures its workers with pytest-cov (``--cov``):
  ``coverage run -m pytest -n ...`` would measure only the controller, which runs
  no tests.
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
            if ref.startswith("./"):
                continue    # a local reusable workflow: same commit as the caller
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


def test_workflow_uv_sync_is_locked():
    """A plain ``uv sync`` re-resolves a stale uv.lock instead of failing on it."""
    seen, bad = 0, []
    for wf in _workflow_files():
        for n, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            code = line.split(" #", 1)[0]
            if not re.search(r"\buv\s+sync\b", code):
                continue
            seen += 1
            if not re.search(r"\s--locked\b", code):
                bad.append(f"{wf.name}:{n}: {line.strip()}")
    assert seen, "found no `uv sync` steps; the scan is broken"
    assert not bad, "uv sync without --locked:\n" + "\n".join(bad)


_JOB = re.compile(r"^  ([A-Za-z_][\w-]*):[ \t]*(?:#.*)?$")


def _jobs(text: str) -> dict[str, str]:
    """The workflow's jobs as {job id: its block}, split by indentation (PyYAML is
    not in the locked environment; the workflows indent by two spaces)."""
    _, sep, body = text.partition("\njobs:\n")
    assert sep, "no top-level `jobs:` key"
    jobs: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        if line.strip() and not line.startswith(" ") and not line.startswith("#"):
            break                       # the next top-level key ends `jobs:`
        m = _JOB.match(line)
        if m:
            current = m.group(1)
            jobs[current] = []
        elif current is not None:
            jobs[current].append(line)
    return {name: "\n".join(lines) for name, lines in jobs.items()}


def _needs(block: str) -> set[str]:
    """The job ids a job block lists under ``needs:`` (inline or as a list)."""
    m = re.search(r"^    needs:[ \t]*([^#\n]*)", block, re.M)
    if not m:
        return set()
    inline = m.group(1).strip()
    if inline:
        return {n.strip(" '\"") for n in inline.strip("[]").split(",") if n.strip()}
    out = set()
    for line in block[m.end():].splitlines()[1:]:
        item = re.match(r"^\s+-\s+([^\s#]+)", line)
        if not item:
            break
        out.add(item.group(1).strip("'\""))
    return out


def test_build_workflow_needs_tests():
    """No binary is built, let alone released, unless the whole test workflow passed,
    and only the one tag-gated release job holds a write token."""
    text = (WORKFLOWS / "build.yml").read_text(encoding="utf-8")
    head = text.partition("\njobs:\n")[0]
    jobs = _jobs(text)

    assert re.search(r"^\s+workflow_call:", (WORKFLOWS / "tests.yml").read_text(
        encoding="utf-8"), re.M), "tests.yml must be callable (on: workflow_call)"
    assert re.search(r"^    uses:\s*\./\.github/workflows/tests\.yml\s*$",
                     jobs.get("tests", ""), re.M), (
        "build.yml must run the test workflow as its job `tests`")

    builds = sorted(j for j in jobs if j.startswith("build-"))
    assert builds == ["build-linux", "build-windows"], builds
    for job in builds:
        assert "tests" in _needs(jobs[job]), f"{job} does not need `tests`"

    release = jobs.get("release", "")
    assert set(builds) <= _needs(release), "the release job must need both builds"
    assert re.search(r"^    if:.*startsWith\(github\.ref,\s*'refs/tags/", release,
                     re.M), "the release job must run on tags only"

    assert re.search(r"^permissions:[ \t]*(?:#.*)?\n\s+contents:\s*read\b", head,
                     re.M), "workflow-level permissions must be contents: read"
    assert not re.search(r"contents:\s*write", head)
    writers = sorted(j for j, block in jobs.items()
                     if re.search(r"^\s+contents:\s*write\b", block, re.M))
    assert writers == ["release"], f"jobs with contents: write: {writers}"
    publishers = sorted(j for j, block in jobs.items()
                        if "softprops/action-gh-release@" in block)
    assert publishers == ["release"], f"jobs that publish a Release: {publishers}"


_PYTEST_RUN = re.compile(r"^\s*(?:-\s+)?run:\s*(?P<cmd>.*\bpytest\b.*)$")


def test_ci_test_jobs_run_in_parallel_and_measure_their_workers():
    jobs = _jobs((WORKFLOWS / "tests.yml").read_text(encoding="utf-8"))
    seen, bad = 0, []
    for name, block in jobs.items():
        uploads_coverage = re.search(r"^\s+name:\s*coverage-", block, re.M)
        for line in block.splitlines():
            m = _PYTEST_RUN.match(line.split(" #", 1)[0])
            if not m:
                continue
            seen += 1
            cmd = m.group("cmd")
            if not re.search(r"\s-n\s+(?:auto|logical|\d+)\b", cmd):
                bad.append(f"{name}: not parallel (no -n): {cmd}")
            if re.search(r"\bcoverage\s+run\b", cmd):
                bad.append(f"{name}: `coverage run` measures the controller only: {cmd}")
            if uploads_coverage and not re.search(r"\s--cov\b", cmd):
                bad.append(f"{name}: uploads coverage but runs without --cov: {cmd}")
    assert seen >= 3, f"found {seen} pytest runs in tests.yml; the scan is broken"
    assert not bad, "\n".join(bad)


def test_web_lockfile_tracked():
    assert "ferrodac/ui/web/package-lock.json" in _tracked(), (
        "the committed web bundle needs its npm lockfile tracked to be rebuildable")
