"""The git the app runs: the Windows build's bundled MinGit, and a startup probe
(DESIGN §8.2 — clients are git clients).

Project history (core.projectgit) and the automatic hub file sync (ui.projectsync)
shell out to ``git``. A lab PC without git used to fail quietly: every commit and
every sync logged "[WinError 2]" for weeks and nothing on screen said why. So:

- the Windows release bundles the official MinGit (packaging/ferrodac.spec lays it
  out as ``<bundle>/mingit``); :func:`use_bundled_git` puts its ``cmd`` folder first
  on PATH when the frozen app starts (ferrodac/__init__.py), so every git call
  site — and git's own children, such as the shell that runs the sync's credential
  helper — finds it. MinGit's system config includes an installed Git for Windows'
  one, so a bench that has Git keeps its settings (core.autocrlf, helpers);
- :func:`probe_git` says whether ``git`` runs at all, with a reason the app shows
  in a persistent status-bar chip while it does not.

Qt-free and stdlib-only: ferrodac/__init__.py imports it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

from .proc import run_hidden

GIT_MISSING = "git is not installed"
BUNDLED_DIR = "mingit"                  # the bundle's MinGit folder (ferrodac.spec)


@dataclass(frozen=True)
class GitProbe:
    """What :func:`probe_git` found: ``ok`` with git's ``version`` line and the
    ``path`` it resolved to, or not ``ok`` with ``error`` saying why (shown as is)."""
    ok: bool
    version: str = ""
    path: str = ""
    error: str = ""


def bundle_dir() -> str:
    """The frozen app's bundle folder (PyInstaller's ``_internal``), "" when not
    frozen."""
    if not getattr(sys, "frozen", False):
        return ""
    return getattr(sys, "_MEIPASS", "") or os.path.dirname(sys.executable)


def bundled_git_cmd(base: str | None = None) -> str:
    """The bundled MinGit's ``cmd`` folder (the one holding git.exe) under the
    bundle folder ``base`` (default: :func:`bundle_dir`), or "" when the bundle
    carries none (not frozen, the Linux build, a Windows build made without it)."""
    base = bundle_dir() if base is None else base
    if not base:
        return ""
    cmd = os.path.join(base, BUNDLED_DIR, "cmd")
    return cmd if os.path.isfile(os.path.join(cmd, "git.exe")) else ""


def use_bundled_git(base: str | None = None, environ=None) -> str:
    """Put the bundled MinGit's ``cmd`` folder first on PATH (``environ``, default
    os.environ — on Windows that is the PATH a child is looked up on). Idempotent;
    a no-op without a bundled MinGit. Returns the folder, or ""."""
    cmd = bundled_git_cmd(base)
    if not cmd:
        return ""
    env = os.environ if environ is None else environ
    key = os.path.normcase(os.path.abspath(cmd))
    rest = [p for p in env.get("PATH", "").split(os.pathsep)
            if p and os.path.normcase(os.path.abspath(p)) != key]
    env["PATH"] = os.pathsep.join([cmd, *rest])
    return cmd


def probe_git(timeout: float = 10.0) -> GitProbe:
    """Does ``git`` run? ``shutil.which`` and then ``git --version``, exactly as the
    call sites start it. Never raises. Blocking (one short child process): call it
    off the GUI thread."""
    path = shutil.which("git") or ""
    if not path:
        return GitProbe(False, error=GIT_MISSING)
    try:
        r = run_hidden(["git", "--version"], capture_output=True, text=True,
                       timeout=timeout)
    except FileNotFoundError:
        return GitProbe(False, path=path, error=GIT_MISSING)
    except subprocess.TimeoutExpired:
        return GitProbe(False, path=path,
                        error=f"git did not answer within {timeout:g} s")
    except OSError as exc:
        return GitProbe(False, path=path, error=f"git cannot be started ({exc})")
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out.startswith("git version"):
        lines = [ln.strip() for ln in (r.stderr or r.stdout or "").splitlines()
                 if ln.strip()]
        why = lines[0] if lines else f"exit code {r.returncode}"
        return GitProbe(False, path=path, error=f"git does not run ({why})")
    return GitProbe(True, version=out.splitlines()[0], path=path)
