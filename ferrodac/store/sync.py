"""Store-and-forward sync — copy the local Zarr to a remote (hub) store,
epoch-incrementally (DESIGN §12.1 / §7.4).

The local store is the **ledger**: it's group-per-source, append-only sub-array-
per-epoch, so sync is simply "upload the tail of each epoch the remote doesn't
have yet." Reconciliation is against the **remote's** reported per-epoch lengths
(the remote is the truth) — so it's robust to a wiped hub and naturally backfills
history recorded while offline: a freshly-connected hub reports 0 everywhere, and
the agent uploads everything; a hub that already has the first N samples of an
epoch gets only `[N:]`.

Every push carries its start offset (the row it was read from), and the hub
appends it only at its committed n (``ZarrStore.apply_chunk(expect_start=)``).
A pass whose view of the hub is stale (another pass overlapping it pushed first)
gets OffsetMismatch, records a conflict and leaves the epoch to the next pass,
which re-reads the state: no tail is appended twice. The hub also refuses what it
must never store (bad names, non-finite data, times that go backwards): such an
epoch is reported in ``last_report['rejected']`` and not pushed again by this
engine, and an epoch the local store flagged ``nonmono`` is never uploaded
(``last_report['excluded']``). Both stay local-only, reported on every pass.

Data that came FROM the hub is never uploaded back: the pass reconciles the local
store's ``syncable_epoch_lengths()`` (when it has one), which leaves out every
epoch stamped origin="hub" (pins, a viewer's persisted remote readings) and
legacy "pin-" epochs. Those stay local, silently: they are the hub's own data.

Headless: the write path (acquisition) doesn't depend on this at all — the
SyncEngine is a *separate consumer* of the local store, so the network never
blocks acquisition.

Transport-agnostic: a `transport` provides `state()` (remote per-epoch lengths)
and `push(source, epoch, chunk, start=None)` (append a chunk read from row
`start`; returns the epoch's new remote n, or None when it cannot tell, and
raises OffsetMismatch / ChunkRejected for a refused chunk). In-process for
tests / same-box hubs; a gRPC client in production. Qt-free.
"""

from __future__ import annotations

import logging

import numpy as np

from ..core.errors import report
from .zarrstore import ChunkRejected, OffsetMismatch

log = logging.getLogger(__name__)


class SyncError(RuntimeError):
    """The remote acknowledged a push with an epoch length other than the one
    that push must produce (its start + its rows): a hub that appended it
    blindly (an old hub, a duplicate) or stored nothing. The pass stops."""


class SyncEngine:
    """Reconcile a local store to a remote via `transport`, epoch tail at a time.

    ``last_report`` describes the last (or running) sync_once pass: ``sent``
    (samples), ``stopped``, and per {(source, epoch): detail} ``conflicts``
    (stale offset, retried next pass), ``rejected`` (refused by the hub, not
    pushed again), ``excluded`` (flagged nonmono locally, never pushed) and
    ``hub_ahead`` ((n_remote, n_local) when the hub holds more than this store)."""

    def __init__(self, local_store, transport, chunk: int = 20000,
                 max_values: int = 250_000):
        self.local = local_store
        self.transport = transport
        self.chunk = chunk                           # max ROWS per push (scalars)
        self.max_values = max_values                 # max VALUES per push (caps wide traces)
        self.last_report: dict = {}
        self._skip: dict = {}                        # (source, epoch) -> why the hub
        #   refused it: not pushed again for this engine's life (a refusal is about
        #   the data, which a retry cannot change)
        self._logged: set = set()                    # (what, source, epoch) logged once

    def _log_once(self, what, key, level, msg, *args) -> None:
        if (what,) + key not in self._logged:
            self._logged.add((what,) + key)
            log.log(level, msg, *args)

    def sync_once(self, should_stop=None) -> int:
        """One reconciliation pass: for every syncable local epoch (not one of
        hub origin, see the module docstring), upload whatever the remote is
        missing (`[n_remote : n_local]`), in order, in chunks, each push
        carrying its start offset. Returns the number of samples uploaded.
        Safe to call repeatedly (a no-op once the remote has caught up) and to
        overlap with another pass on the same remote (a stale push is refused,
        never appended twice); see ``last_report`` for what it skipped.

        ``should_stop()`` is polled before each epoch and each chunk; once it is
        true the pass returns what it sent so far (``last_report['stopped']``).
        Raises SyncError when an ack disagrees with its push; a transport error
        propagates (the caller retries on its next pass)."""
        rep = {"sent": 0, "stopped": False, "conflicts": {}, "rejected": {},
               "excluded": {}, "hub_ahead": {}}
        self.last_report = rep
        stop = should_stop if should_stop is not None else (lambda: False)
        remote = self.transport.state()              # {(source, epoch): n_remote}
        lengths = (getattr(self.local, "syncable_epoch_lengths", None)
                   or self.local.epoch_lengths)      # hub-origin epochs left out
        local = lengths()                            # {(source, epoch): n_local}
        flagged = getattr(self.local, "epoch_nonmono", None)
        touched = set()
        for (source, epoch), n_local in local.items():
            if stop():
                rep["stopped"] = True
                break
            key = (source, epoch)
            n_remote = int(remote.get(key, 0))
            if n_remote > n_local:                   # never silent: the hub holds rows
                rep["hub_ahead"][key] = (n_remote, n_local)   # this store does not
                self._log_once("ahead", key, logging.WARNING,
                               "sync: the hub is ahead on %s/%s (it holds %d "
                               "samples, this store %d); not syncing it", source,
                               epoch, n_remote, n_local)
                continue
            if n_remote == n_local:                  # remote already has it
                continue
            if key in self._skip:                    # refused before: still reported
                rep["rejected"][key] = self._skip[key]
                continue
            if flagged is not None and flagged(source, epoch):
                rep["excluded"][key] = "timestamps go backwards (flagged nonmono)"
                self._log_once("excluded", key, logging.WARNING,
                               "sync: %s/%s is flagged nonmono (its times go "
                               "backwards); kept local-only, not uploaded",
                               source, epoch)
                continue
            step = self._row_step(source, epoch, n_remote, n_local)
            i = n_remote
            while i < n_local:                       # chunked, in time order
                if stop():
                    rep["stopped"] = True
                    break
                j = min(i + step, n_local)
                chunk = self.local.read_epoch(source, epoch, i, j)
                try:
                    n_ack = self.transport.push(source, epoch, chunk, start=i)
                except OffsetMismatch as exc:        # another pass got there first:
                    rep["conflicts"][key] = str(exc)  # the next pass re-reads state
                    log.info("sync: %s/%s: %s; retrying next pass", source, epoch, exc)
                    break
                except ChunkRejected as exc:
                    rep["rejected"][key] = self._skip[key] = str(exc)
                    log.warning("sync: the hub refused %s/%s (kept local-only): %s",
                                source, epoch, exc)
                    break
                if n_ack is not None and int(n_ack) != j:
                    raise SyncError(f"push of {source}/{epoch} rows [{i}:{j}] was "
                                    f"acknowledged with n={n_ack}, expected {j}")
                rep["sent"] += j - i
                touched.add(key)
                i = j
            if rep["stopped"]:
                break
        # apply_chunk → append leaves a RECEIVER epoch dirty with no rollup pyramid,
        # so a query there takes the O(N) raw path until something rebuilds it
        # (coverage() still gap-splits a dirty epoch). A transport that can rebuild
        # it offers finalize(): only the in-process LocalTransport does. The gRPC
        # transport has none: a hub finalizes the epochs synced to it on its own
        # (server/hub/rollups.py, RollupScheduler). Best-effort (a failure is
        # reported, never fails a sync) and skipped on a stopped pass.
        finalize = getattr(self.transport, "finalize", None)
        if finalize is not None and not rep["stopped"]:
            for source, epoch in touched:
                try:
                    finalize(source, epoch)
                except Exception:                    # noqa: BLE001 — never fail a sync on this
                    report(log, "sync finalize", key=f"{source}/{epoch}")
        return rep["sent"]

    def _row_step(self, source, epoch, i, n_local) -> int:
        """Rows per push. A trace row carries `m` bins, so a fixed ROW count can
        blow past the gRPC message cap on wide spectra (DESIGN §12.1). Probe one row
        to learn the width and bound the step by `max_values` (≈ a couple MB)."""
        try:
            probe = self.local.read_epoch(source, epoch, i, min(i + 1, n_local))
        except Exception:                            # noqa: BLE001 — fall back to row count
            return self.chunk
        if probe.get("dtype") == "trace":
            y = np.asarray(probe["y"])
            m = int(y.shape[1]) if y.ndim == 2 else max(1, int(y.size))
            return max(1, min(self.chunk, self.max_values // max(1, m)))
        return self.chunk


class LocalTransport:
    """In-process transport: applies chunks straight into a target ZarrStore (a
    same-box / test hub). The gRPC client implements the same push/state protocol."""

    def __init__(self, target_store):
        self.target = target_store

    def state(self) -> dict:
        return self.target.epoch_lengths()

    def push(self, source, epoch, chunk, start=None) -> int:
        return self.target.apply_chunk(source, epoch, chunk, expect_start=start)

    def finalize(self, source, epoch) -> None:
        """(Re)build the target's rollup pyramid + gap-split intervals for a just-synced
        epoch. Only this in-process transport offers it: the gRPC transport has no
        counterpart (the wire carries no final flag); a hub schedules the same
        rebuild itself when its synced epochs go idle or grow (RollupScheduler)."""
        self.target.finalize_rollups(source, epoch)
