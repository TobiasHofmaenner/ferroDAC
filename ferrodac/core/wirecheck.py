"""Wire-id validation + per-boundary path containment (stdlib only).

Ids that arrive over the wire (project ids, the project half of a doc id) are
joined into filesystem paths on the hub (project folders, backups, zips, docs)
and on the client (the hub cache). A crafted id such as ``../victim`` or an
absolute path would otherwise reach outside the intended folder. Two checks,
applied at every such join:

* ``is_safe_id`` gates the VALUE: one ASCII letter/digit, then up to 127 more
  letters, digits, ``_`` or ``-``. Real ids (uuid4, with or without hyphens)
  always match; nothing that names a path (``.``, ``/``, ``\\``, ``:``) does.
* ``contained`` gates the RESULT: the joined path, symlinks resolved, must lie
  strictly inside the resolved base, so a symlink pointing out of the base is
  refused too.

Shared by the hub (``server/hub``) and the app, so both sides agree on one rule.
"""

from __future__ import annotations

import os
import re

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def is_safe_id(v) -> bool:
    """True if `v` is a string usable as a single path segment: matches
    ``[A-Za-z0-9][A-Za-z0-9_-]{0,127}`` in full. Anything else (non-str, empty,
    dots, separators, drive letters, whitespace, non-ASCII) is False."""
    return isinstance(v, str) and _SAFE_ID.fullmatch(v) is not None


def contained(base: str, *parts: str) -> "str | None":
    """``realpath(join(base, *parts))`` if it lies STRICTLY inside
    ``realpath(base)``, else None. None also for a path that cannot be resolved or
    compared (an embedded NUL, a different drive on Windows). The returned path is
    the resolved one, so callers act on exactly what was checked."""
    try:
        root = os.path.realpath(base)
        path = os.path.realpath(os.path.join(base, *parts))
        if path != root and os.path.commonpath([root, path]) == root:
            return path
    except (OSError, ValueError):
        pass
    return None
