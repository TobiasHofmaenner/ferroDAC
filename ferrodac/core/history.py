"""HistoryBuffer — a bounded, always-on ring of recent readings.

The data plane's hot tier (in RAM): it lets a chart redraw on demand and lets
Record reach *backwards* (pre-roll) when the start marker is dragged before the
moment Record was pressed. Values are stored as plain floats (`scalar_value`:
bools as 0/1, numpy scalars converted); image/trace/text/complex values and
unconvertible ones (np.timedelta64, ints beyond float range) are skipped —
this is the scalar history, not a frame store. Partial (preview) readings are
skipped too.

Each key's ring is always sorted by time and bounded by the window: a reading
stamped before the ring's newest (a backward clock step, or a stray reading
from the future followed by normal ones) clears the key's ring, which restarts
on the new clock (the durable store keeps the older samples).

Thread-safe (DESIGN §21.2): `feed` runs on the engine drain while `slice`/`span`
are read from resolver worker threads — a deque iterated during a cross-thread
append raises RuntimeError, so all access serializes behind one lock (per-batch
and per-query cost, never per-sample).
"""

from __future__ import annotations

import threading
from collections import deque

from .reading import scalar_value


class HistoryBuffer:
    def __init__(self, window_s: float = 300.0):
        self._window = window_s
        self._data: dict[str, deque] = {}
        self._lock = threading.Lock()

    def feed(self, batch) -> None:
        with self._lock:
            for r in batch:
                if getattr(r, "partial", False):
                    continue                     # preview frame, not a sample
                v = scalar_value(r.value)
                if v is None:
                    continue
                dq = self._data.get(r.key)
                if dq is None:
                    dq = self._data[r.key] = deque()
                if dq and r.t < dq[-1][0]:
                    dq.clear()                   # backward step: restart on the new
                    #                              clock, so the ring stays sorted and
                    #                              front eviction keeps it bounded
                dq.append((r.t, v, r.status))
                cutoff = r.t - self._window
                while dq and dq[0][0] < cutoff:
                    dq.popleft()

    def slice(self, key: str, t0: float, t1: float) -> list:
        with self._lock:
            return [(t, v, s) for (t, v, s) in self._data.get(key, ())
                    if t0 <= t <= t1]

    def keys(self) -> list:
        with self._lock:
            return list(self._data)

    def span(self, key: str):
        """(oldest, newest) timestamp held for `key`, or None — the coverage
        this tier advertises to the resolver (DESIGN §7.4)."""
        with self._lock:
            dq = self._data.get(key)
            return (dq[0][0], dq[-1][0]) if dq else None
