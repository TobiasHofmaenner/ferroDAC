"""The exception policy, and the two helpers that implement it (Qt-free).

The rule. A *broad handler* is ``except Exception``, ``except BaseException``, a
bare ``except:``, or a tuple naming one of them.

- **R1 (scope)** In ``ferrodac/core``, ``ferrodac/store``, ``ferrodac/net``,
  ``ferrodac/devices`` and ``server/hub``, and in the persistence/control methods
  of ``ferrodac/ui`` (names, leading underscores ignored, matching ``save*``,
  ``load*``, ``write*``, ``export*``, ``restore*``, ``*autosave*``, ``flush*``),
  a broad handler must do one of: re-raise; call :func:`report`; log at WARNING
  or above with ``exc_info``; or carry ``# silent-ok: <reason>`` on its
  ``except`` line. ``silent-ok`` is only for expected conditions: an optional
  import, a best-effort cosmetic, the teardown of an already-dead resource.
- **R2 (context)** The record names *what* failed and *which* object: a path, a
  source key, a device id, a sink id, an RPC name.
- **R3 (rate)** Anything on a per-reading, per-poll or per-RPC path goes through
  :func:`report` (the first 3 occurrences, then every 100th, per
  ``(where, key)``), never a bare ``log.exception``.
- **R4 (level)** DEBUG (or INFO) is not enough for a failure that loses data,
  skips a control action, or answers a reader with "no data".
- **R5 (counters)** A fan-out isolation point (a bus inline sink or pump, the
  store writer) counts its failures in its ``stats()``.

``tools/check_excepts.py`` enforces R1 mechanically (see its docstring for what
it can and cannot tell): a broad handler in scope that leaves no record fails the
lint job unless it is one of the handlers grandfathered in
``tools/baselines/silent_excepts.json``.

:func:`report` is the rate-limited log call of R3; :func:`quarantine` moves an
unreadable state file aside so the next save cannot overwrite the only copy.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

__all__ = ["report", "counts", "quarantine"]

_lock = threading.Lock()
_counts: dict[str, int] = {}             # "<where>|<key>" -> occurrences so far


def report(logger: logging.Logger, where: str, *, key: str = "",
           level: int = logging.WARNING, first: int = 3, every: int = 100,
           **context) -> int:
    """Count one failure of ``where`` (for ``key``) and log it, rate-limited.

    Call it inside the ``except`` block: the record carries the active exception
    (``exc_info``) and its one-line summary. Occurrences are counted per
    ``(where, key)`` for the life of the process; the first ``first`` and then
    every ``every``-th are logged at ``level``, the rest only counted. Each
    ``context`` item is appended to the message as ``name=value`` (R2). Returns
    the occurrence count, this one included."""
    k = f"{where}|{key}"
    with _lock:
        n = _counts[k] = _counts.get(k, 0) + 1
    if n <= first or (every > 0 and n % every == 0):
        exc = sys.exc_info()[1]
        what = f": {type(exc).__name__}: {exc}" if exc is not None else ""
        ctx = "".join(f" {a}={v!r}" for a, v in context.items())
        logger.log(level, "%s failed%s%s%s (x%d)", where,
                   f" [{key}]" if key else "", ctx, what, n, exc_info=True)
    return n


def counts() -> dict[str, int]:
    """A snapshot of the :func:`report` counters, ``{"<where>|<key>": n}``."""
    with _lock:
        return dict(_counts)


def _reset_counts() -> None:
    """Test-only: forget every :func:`report` count, so a test's first failure is
    logged whatever ran earlier in the process (``tests/conftest.py`` calls it
    before each test)."""
    with _lock:
        _counts.clear()


def quarantine(path: str) -> str | None:
    """Rename the unreadable state file ``path`` to
    ``<path>.corrupt-<UTC YYYYmmddTHHMMSSZ>`` (suffixed ``-1``, ``-2``… when that
    name is taken), so a later save cannot overwrite the only copy. Returns the
    new path, or None when nothing was moved: ``path`` does not exist, or the
    rename failed (logged as a warning; the file then stays where it was)."""
    if not os.path.exists(path):
        return None
    base = f"{path}.corrupt-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    out, i = base, 1
    while os.path.exists(out):
        out, i = f"{base}-{i}", i + 1
    try:
        os.rename(path, out)
    except OSError:
        logging.getLogger(__name__).warning("could not move %s aside to %s", path,
                                            out, exc_info=True)
        return None
    return out
