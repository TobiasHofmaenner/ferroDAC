"""When the opt-in harnesses run (``tests/conftest.py``; DESIGN §8.5.16, PR 16).

The mixed fleet (marker ``fleet``) and the fidelity measurement (``fidelity``)
start ferroDAC in processes of their own, released versions among them, so they
take minutes and need the release tags: they run only when asked for, by naming
the marker in ``-m`` (``-m fleet``, ``-m "fleet or fidelity"``) or with
``FERRODAC_FLEET=1`` / ``FERRODAC_FIDELITY=1``.

They are made for Linux, where CI runs them (macOS has what they use, untested),
and are skipped on Windows, where they could not work:
the fleet reads each bench's answers with ``select()`` on its pipe, which Windows
offers only for sockets, and both put their virtual screen's file into
``QT_QPA_PLATFORM`` (``offscreen:configfile=<path>``), where Qt splits a Windows
path at its drive's colon and finds no file.
"""

from __future__ import annotations

import re

OPT_IN = {"fleet": "FERRODAC_FLEET", "fidelity": "FERRODAC_FIDELITY"}

WINDOWS = ("not on Windows: the fleet reads its benches with select() on pipes, "
           "which Windows offers only for sockets, and Qt splits the virtual "
           "screen's path in QT_QPA_PLATFORM at the drive's colon")


def skip_reason(marker: str, expr: str, environ, platform: str) -> str:
    """Why a test with the opt-in ``marker`` is skipped, or "" when it runs:
    ``expr`` is pytest's ``-m`` expression, ``environ`` the environment,
    ``platform`` ``sys.platform``."""
    if platform == "win32":
        return f"{marker}: {WINDOWS}"
    env = OPT_IN[marker]
    if environ.get(env) == "1" or re.search(rf"\b{marker}\b", expr or ""):
        return ""
    return f"opt-in: -m {marker} or {env}=1"
