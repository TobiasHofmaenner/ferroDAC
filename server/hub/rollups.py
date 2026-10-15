"""Hub-side rollups: finalize the epochs agents sync to the hub, amortized.

A PushChunk lands through ZarrStore.apply_chunk → append, which leaves the hub's
epoch dirty with no rollup pyramid, so a hub-served Query of it takes the O(N)
raw path and its cached coverage intervals never form. The wire carries no
"final" flag and the agent cannot ask, so the hub decides itself: StoreServicer
notes every accepted push here, and a periodic pass finalizes a noted epoch
when either

* it went IDLE: no push for ``idle_s`` (15 s, so a live agent's ~5 s sync tail
  never counts as idle), or
* it GREW by ``max(min_new, growth * rolled)`` rows since its last rollup, so
  a long backfill is rebuilt geometrically: with growth 0.25 the total rebuild
  work stays near 5N, and after a pass the unrolled tail is below min_new rows
  or ~20 % of the epoch.

An idle key is dropped once finalized, unless a push re-noted it meanwhile.
Each finalize snapshots the epoch under the store lock (pausing every agent's
PushChunk for that moment); the policy bounds how often. On start the worker
seeds every dirty scalar epoch already on disk (ZarrStore.dirty_epochs) as
long idle, which heals a hub whose epochs were synced before it had this.

build_server builds the scheduler but never starts it (tests drive run_once);
serve() starts it after the gRPC server and stops it after.
"""

from __future__ import annotations

import logging
import threading
import time

from ferrodac.core.periodic import PeriodicWorker

log = logging.getLogger("hub.rollups")


class RollupScheduler:
    """Finalize synced hub epochs once idle or grown (see the module docstring).

    ``note_push`` is cheap and thread-safe (called on the event loop per push);
    ``run_once`` does the store work and runs on the ``hub-rollup`` worker
    thread every ``interval`` seconds once ``start()`` is called. ``clock`` is
    the monotonic time source (a test injects its own)."""

    def __init__(self, store, idle_s: float = 15.0, min_new: int = 50_000,
                 growth: float = 0.25, interval: float = 5.0,
                 clock=time.monotonic):
        self.store = store
        self.idle_s = float(idle_s)
        self.min_new = int(min_new)
        self.growth = float(growth)
        self.clock = clock
        self._lock = threading.Lock()
        self._pending: dict = {}             # (source, epoch) -> clock() of its last push
        self._worker = PeriodicWorker(self.run_once, interval, "hub-rollup",
                                      on_start=self._sweep)

    def note_push(self, source, epoch) -> None:
        """A chunk was appended to ``source``/``epoch``: (re)arm its idle timer."""
        with self._lock:
            self._pending[(source, epoch)] = self.clock()

    def pending(self) -> set:
        """The (source, epoch) keys still awaiting a decision."""
        with self._lock:
            return set(self._pending)

    def _drop(self, key, last) -> None:
        """Forget ``key`` unless a push re-noted it since ``last`` was read."""
        with self._lock:
            if self._pending.get(key) == last:
                del self._pending[key]

    def run_once(self) -> int:
        """One pass over the noted epochs; returns how many it finalized.

        A key whose epoch is gone, a trace epoch (no rollups) or already clean is
        dropped. Otherwise the epoch is finalized when idle (no push for
        ``idle_s``) or grown (``n - rolled_n >= max(min_new, growth * rolled_n)``);
        an idle one is then dropped. A key whose state read or finalize raises
        is logged and dropped: the epoch stays dirty (queries read it raw) until
        its next push or the next start's sweep, rather than retrying a failing
        O(epoch) rebuild every pass. Bails out between keys once ``stop()`` was
        asked."""
        with self._lock:
            todo = list(self._pending.items())
        done = 0
        for key, last in todo:
            if self._worker.stop_requested():
                break
            source, epoch = key
            try:
                st = self.store.epoch_rollup_state(source, epoch)
                if st is None or st["modality"] == "trace" or not st["dirty"]:
                    self._drop(key, last)
                    continue
                rolled = st["rolled_n"] or 0
                idle = self.clock() - last >= self.idle_s
                grown = st["n"] - rolled >= max(self.min_new, int(self.growth * rolled))
                if not (idle or grown):
                    continue
                self.store.finalize_rollups(source, epoch)
            except Exception as exc:             # noqa: BLE001 — one epoch never stops the rest
                log.warning("rollups: %s/%s failed (left dirty): %s",
                            source, epoch, exc)
                self._drop(key, last)
                continue
            done += 1
            log.debug("rollups: finalized %s/%s (%d rows, %s)", source, epoch,
                      st["n"], "idle" if idle else "grown")
            if idle:
                self._drop(key, last)
        return done

    def _sweep(self) -> None:
        """Seed every dirty scalar epoch on disk as long idle (an epoch synced
        before the hub ran this, or while it was down), so the first pass
        finalizes it. A key a push already noted keeps its own time. Runs on
        the worker thread before the first pass; never raises (a failed sweep
        must not abort the loop)."""
        try:
            keys = self.store.dirty_epochs()
        except Exception as exc:                 # noqa: BLE001
            log.warning("rollups: the dirty-epoch sweep failed: %s", exc)
            return
        with self._lock:
            for key in keys:
                self._pending.setdefault(tuple(key), float("-inf"))
        if keys:
            log.info("rollups: %d dirty epoch(s) on disk queued for finalize",
                     len(keys))

    @property
    def running(self) -> bool:
        return self._worker.running

    def start(self) -> bool:
        """Start the ``hub-rollup`` worker (sweep, then a pass every interval).
        False when it is already running."""
        return self._worker.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop the worker: the pass in progress finishes the epoch it is on and
        skips the rest; the join is bounded by ``timeout``."""
        self._worker.stop(timeout)
