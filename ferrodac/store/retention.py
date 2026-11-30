"""Store retention — disk usage, the free-space floor and the manual prune plan
(DESIGN §7.4; roadmap v1 item 2 "retention & disk honesty").

The always-on store grows until someone prunes it. The v1 policy (decided
2026-11-30; automatic time/size rollover is v1.1):

- a **free-space floor**: below it the StoreWriter stops appending — loudly (a red
  status label in the app, a warning in the log) — until free space is back above
  the floor plus a margin, so a full disk never corrupts the store or the system;
- a **usage view** per source (``ZarrStore.usage`` / ``epoch_spans``);
- a **manual prune**: delete a source's epochs older than a chosen age, never one
  that overlaps a *recorded* span (a recording pins its data) and never one the
  writer is still appending to. ``prunable`` is that decision, Qt-free and pure, so
  the dialog only renders it.

Qt-free.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

# Below this much free space on the store's disk the writer pauses. The ambient
# video store pauses at 5 GB (core.videostore.DISK_FLOOR_GB): video gives way
# first, the data store last.
STORE_DISK_FLOOR_GB = float(os.environ.get("FERRODAC_STORE_FLOOR_GB") or 2.0)
FLOOR_BYTES = int(STORE_DISK_FLOOR_GB * 1e9)
# The writer resumes only this far ABOVE the floor (hysteresis: a disk hovering at
# the floor must not flap between paused and writing every flush).
RESUME_MARGIN_BYTES = max(256_000_000, FLOOR_BYTES // 10)


@dataclass(frozen=True)
class EpochSpan:
    """One epoch of one source as the prune tool sees it."""
    epoch: str
    t0: float
    t1: float
    n: int
    bytes: int


def dir_bytes(path: str) -> int:
    """Bytes on disk under ``path`` (files only, symlinks not followed); 0 when it
    does not exist. A store's chunk files are many and small, so this is a walk —
    call it on demand (the dialog), not on a hot path."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue                    # vanished mid-walk (a flush, a prune)
    return total


def free_bytes(path: str) -> int:
    """Free bytes on the filesystem holding ``path`` (the nearest existing parent
    when the path itself is not there yet)."""
    p = path
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return shutil.disk_usage(p or os.sep).free


def overlaps(a0: float, a1: float, b0: float, b1: float) -> bool:
    """Closed-interval overlap: a shared instant counts (a recording that starts
    the second an epoch ends still owns that sample)."""
    return a0 <= b1 and b0 <= a1


def prunable(spans, cutoff: float, protected=(), live=()) -> list:
    """The epochs of one source to delete for "older than ``cutoff``":

    - the epoch ended before ``cutoff`` (``t1 < cutoff``; an epoch still receiving
      data has a moving t1 and is excluded by ``live`` anyway);
    - it overlaps none of the ``protected`` ``(t0, t1)`` spans — the recorded spans,
      which pin their data (an open recording passes ``t1 = inf``);
    - its name is not in ``live`` (the epochs the writer appends to).

    Returns the matching ``EpochSpan`` items oldest first. Pure: no I/O."""
    live = set(live)
    out = []
    for s in spans:
        if s.epoch in live or not (s.t1 < cutoff):
            continue
        if any(overlaps(s.t0, s.t1, p0, p1) for p0, p1 in protected):
            continue
        out.append(s)
    out.sort(key=lambda s: (s.t0, s.epoch))
    return out


def fmt_bytes(n: float) -> str:
    n = float(n or 0)
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} kB"
