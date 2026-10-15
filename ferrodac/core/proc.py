"""Background child processes without a console window.

The Windows build is a windowed exe (packaging/ferrodac.spec: ``console=False``), so
it has no console to share: every console-subsystem child it starts (git, tesseract,
ffmpeg) gets a console window of its own, which flashes up for as long as the child
runs. :func:`run_hidden` is ``subprocess.run`` with ``CREATE_NO_WINDOW`` OR-ed into
``creationflags`` on Windows, and plain ``subprocess.run`` everywhere else.

Every background child in ferrodac/ goes through it (tests/test_proc.py scans for
raw launches). The exceptions are the user's configured external-editor command
(ui/app.py, ui/docs.py), which may be a console editor the user wants to see, and
the dev-checkout ``git describe`` in ferrodac/__init__.py, which a frozen exe never
runs.
"""
from __future__ import annotations

import subprocess
import sys

# subprocess only defines it on Windows; the value is winbase.h's.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def run_hidden(cmd, **kw) -> subprocess.CompletedProcess:
    """``subprocess.run(cmd, **kw)`` that opens no console window on Windows.

    On win32 ``CREATE_NO_WINDOW`` is OR-ed into the caller's ``creationflags`` (if
    any); elsewhere the arguments pass through untouched. Results and exceptions
    (``CalledProcessError``, ``TimeoutExpired``, ``FileNotFoundError``) are
    ``subprocess.run``'s."""
    if sys.platform == "win32":
        kw["creationflags"] = (kw.get("creationflags") or 0) | CREATE_NO_WINDOW
    return subprocess.run(cmd, **kw)
