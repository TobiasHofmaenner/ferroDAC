"""Background child processes: without a console window, and not for ever.

The Windows build is a windowed exe (packaging/ferrodac.spec: ``console=False``), so
it has no console to share: every console-subsystem child it starts (git, tesseract,
ffmpeg) gets a console window of its own, which flashes up for as long as the child
runs. :func:`run_hidden` is ``subprocess.run`` with ``CREATE_NO_WINDOW`` OR-ed into
``creationflags`` on Windows, and plain ``subprocess.run`` everywhere else.

A child that waits for a server (git fetch, push, clone) is run with
``stoppable=True``. A closed ferroDAC lives on until its last background task is done,
and keeps the data folder locked that long (DESIGN §17.1): with a hub that no longer
answers that was two minutes, in which it could not be started again. main() ends such
children soon after the window is gone (:func:`stop_children_in`). Everything else
(a commit, a merge, an export's ffmpeg) runs to its end: stopped halfway it would leave
a project in the middle of a merge, or the user without the export.

Every background child in ferrodac/ goes through it (tests/test_proc.py scans for
raw launches). The exceptions are the user's configured external-editor command
(ui/app.py, ui/docs.py), which may be a console editor the user wants to see, and
the dev-checkout ``git describe`` in ferrodac/__init__.py, which a frozen exe never
runs.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

# subprocess only defines it on Windows; the value is winbase.h's.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


_stop_at: float | None = None     # from this time.monotonic() on, no stoppable child runs
_LOOK_S = 0.25                    # how often a stoppable run looks at it
_GONE_S = 2.0                     # how long a stopped child may take to be gone


def stop_children_in(seconds: float) -> None:
    """The app is leaving: end every ``stoppable`` child still running in `seconds`, and
    start none after that. For good, so only for a process about to end."""
    global _stop_at
    _stop_at = time.monotonic() + seconds


def run_hidden(cmd, *, stoppable: bool = False, **kw) -> subprocess.CompletedProcess:
    """``subprocess.run(cmd, **kw)`` that opens no console window on Windows.

    On win32 ``CREATE_NO_WINDOW`` is OR-ed into the caller's ``creationflags`` (if
    any); elsewhere the arguments pass through untouched. Results and exceptions
    (``CalledProcessError``, ``TimeoutExpired``, ``FileNotFoundError``) are
    ``subprocess.run``'s.

    ``stoppable``: the caller can do without this child when the app closes. One that
    is stopped raises ``TimeoutExpired``, as if its time were up."""
    if sys.platform == "win32":
        kw["creationflags"] = (kw.get("creationflags") or 0) | CREATE_NO_WINDOW
    if stoppable:
        return _run_stoppable(cmd, **kw)
    return subprocess.run(cmd, **kw)


def _run_stoppable(cmd, *, capture_output=False, check=False, timeout=None, **kw):
    """``subprocess.run`` that also ends at ``_stop_at``, and ends the child's helpers
    with it. Not ``subprocess.run`` itself: when its time is up on Windows it kills git
    only and then waits for the end of the output, without a limit, while the
    git-remote-https that git had started still holds it open."""
    if capture_output:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    began = time.monotonic()
    if _stop_at is not None and began >= _stop_at:
        raise subprocess.TimeoutExpired(cmd, 0)
    p = subprocess.Popen(cmd, **kw)
    try:
        while True:
            with suppress(subprocess.TimeoutExpired):
                out, err = p.communicate(timeout=_LOOK_S)
                break
            now = time.monotonic()
            if timeout is not None and now - began >= timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if _stop_at is not None and now >= _stop_at:
                raise subprocess.TimeoutExpired(cmd, now - began)
    except BaseException:
        _stop(p)
        raise
    done = subprocess.CompletedProcess(cmd, p.returncode, out, err)
    if check:
        done.check_returncode()
    return done


def _stop(p: subprocess.Popen) -> None:
    """End `p` and the processes it started: git talks to a server through helpers
    (git-remote-https, ssh), and those do not end with it."""
    with suppress(OSError, subprocess.SubprocessError):
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                           creationflags=CREATE_NO_WINDOW, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=_GONE_S)
        else:
            for pid in _tree(p.pid):      # asked to end, not killed: git then takes its
                with suppress(OSError):   # lock files and a half clone with it
                    os.kill(pid, signal.SIGTERM)
            p.wait(_GONE_S)
    with suppress(OSError):
        p.kill()                          # (does nothing if it is gone)
    # closes our ends of its output (which may be cut inside a character)
    with suppress(subprocess.TimeoutExpired, ValueError, LookupError):
        p.communicate(timeout=_GONE_S)


def _tree(pid: int) -> list:
    """`pid` and every process below it; `pid` alone where there is no ps."""
    below: dict = {}
    with suppress(OSError, ValueError, subprocess.SubprocessError):
        for line in subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                                   text=True, timeout=_GONE_S).stdout.splitlines():
            child, parent = map(int, line.split())
            below.setdefault(parent, []).append(child)
    tree = [pid]
    for p in tree:                        # (grows while it is walked)
        tree.extend(below.get(p, ()))
    return tree
