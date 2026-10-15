"""Agent-side store-and-forward sync over gRPC (DESIGN §12.1).

A thin gRPC `transport` for `ferrodac.store.SyncEngine`: `state()` calls the
hub's GetSyncState (the reconciliation truth), `push()` calls PushChunk with the
chunk's start offset, both under a deadline. Uses a **synchronous** gRPC channel
and runs in a **background thread** — so the sync is a separate consumer of the
local store and never blocks acquisition (headless).

The whole feature degrades to a no-op if grpcio isn't importable.
"""

from __future__ import annotations

import logging
import re
import threading
import weakref

import numpy as np

from . import GRPC_AVAILABLE, GRPC_CHANNEL_OPTIONS
from ..core.periodic import PeriodicWorker
from ..store import ChunkRejected, OffsetMismatch, SyncEngine

log = logging.getLogger("ferrodac.sync")

if GRPC_AVAILABLE:
    import grpc
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc


def _chunk_to_pb(source, epoch, chunk):
    t = np.asarray(chunk["t"], dtype="f8").tolist()
    if chunk["dtype"] == "trace":
        y = np.asarray(chunk["y"], dtype="f8")
        return pb.Chunk(source=source, epoch=epoch, dtype="trace", t=t,
                        y=y.reshape(-1).tolist(),
                        x=np.asarray(chunk["x"], dtype="f8").tolist(),
                        m=int(y.shape[1]) if y.ndim == 2 else 0)
    return pb.Chunk(source=source, epoch=epoch, dtype="scalar", t=t,
                    v=np.asarray(chunk["v"], dtype="f8").tolist())


class GrpcSyncTransport:
    """`state()` / `push()` over the hub's Store service (sync stub). Every call
    has a deadline, so a hub that stops answering fails the pass instead of
    hanging the sync thread."""

    def __init__(self, channel, token: str = "", state_timeout: float = 30.0,
                 push_timeout: float = 60.0):
        self.stub = rpc.StoreStub(channel)
        self.token = token
        self.state_timeout = state_timeout
        self.push_timeout = push_timeout

    def state(self) -> dict:
        resp = self.stub.GetSyncState(pb.SyncStateRequest(token=self.token),
                                      timeout=self.state_timeout)
        return {(e.source, e.epoch): e.n for e in resp.epochs}

    def push(self, source, epoch, chunk, start=None) -> int:
        """PushChunk the rows read from offset ``start``; returns the hub's ack n
        (the epoch's new length). The hub's refusals map to the store's
        exceptions: ABORTED → OffsetMismatch (the hub holds a different n),
        INVALID_ARGUMENT → ChunkRejected. Any other RPC error propagates."""
        msg = _chunk_to_pb(source, epoch, chunk)
        msg.token = self.token
        if start is not None:
            msg.start = int(start)
        try:
            ack = self.stub.PushChunk(msg, timeout=self.push_timeout)
        except grpc.RpcError as exc:
            code = exc.code() if callable(getattr(exc, "code", None)) else None
            detail = (exc.details() if callable(getattr(exc, "details", None))
                      else "") or ""
            if code == grpc.StatusCode.ABORTED:
                m = re.search(r"holds (\d+)", detail)
                raise OffsetMismatch(int(m.group(1)) if m else None, start) from exc
            if code == grpc.StatusCode.INVALID_ARGUMENT:
                raise ChunkRejected(detail or "the hub refused the chunk") from exc
            raise
        return int(ack.n)


# One sync pass at a time per local store, across every SyncRunner in the
# process: a reconnect starts a new runner while the old one may still be in a
# pass, and two passes over one store would race on the same epoch tails.
_PASS_LOCKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_PASS_LOCKS_GUARD = threading.Lock()


def _pass_lock(store) -> threading.Lock:
    with _PASS_LOCKS_GUARD:
        lock = _PASS_LOCKS.get(store)
        if lock is None:
            lock = _PASS_LOCKS[store] = threading.Lock()
        return lock


class SyncRunner:
    """Runs `SyncEngine.sync_once()` on a background thread every `interval`
    seconds (and once immediately on start) until stopped. Reconnect-safe: a
    failed pass is logged and retried next tick, and the hub's reported state
    drives what is (re-)uploaded.

    No tail is appended twice: every push carries its start offset and the hub
    appends only at its committed n, and at most one pass per local store runs
    at a time (a module-level lock shared by all runners; a pass that cannot get
    it within 1 s reports 'waiting for the previous sync pass to stop' and
    retries next tick). An epoch the hub refuses, or that the local store
    flagged nonmono, stays local-only and is reported as 'warn' on every pass.

    stop() is cooperative and bounded: it asks the pass to stop between chunks,
    closes the channel (cancelling an in-flight RPC), then joins the thread for
    at most 2 s.

    The thread ("ferrodac-sync") is the shared PeriodicWorker skeleton (§21.4);
    the channel is opened/closed ON that thread via its on_start/on_stop hooks
    (stop() closes it early too; the second close is harmless)."""

    def __init__(self, local_store, addr: str, interval: float = 5.0, token: str = "",
                 on_status=None):
        self.local_store = local_store
        self.addr = addr
        self.interval = interval
        self.token = token
        self._on_status = on_status      # callback(state, detail); fired off-thread
        self._channel = None
        self._engine: "SyncEngine | None" = None
        self._conflicted = False         # the last pass ended on an offset conflict
        self._worker = PeriodicWorker(self._pass, interval, "ferrodac-sync",
                                      run_immediately=True,
                                      on_start=self._open, on_stop=self._close)

    def _report(self, state: str, detail: str = "") -> None:
        if self._on_status is not None:
            try:
                self._on_status(state, detail)
            except Exception:            # a bad observer must never break sync
                pass

    def start(self) -> bool:
        if not GRPC_AVAILABLE:
            return False
        return self._worker.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._worker.request_stop()      # the pass stops at its next chunk …
        ch = self._channel
        if ch is not None:               # … and an in-flight RPC is cancelled now
            try:
                ch.close()
            except Exception:            # noqa: BLE001 — closing is best-effort
                pass
        self._worker.stop(timeout=timeout)

    # -- worker thread ---------------------------------------------------------
    def _open(self) -> None:
        self._channel = grpc.insecure_channel(self.addr, options=GRPC_CHANNEL_OPTIONS)
        self._engine = SyncEngine(self.local_store,
                                  GrpcSyncTransport(self._channel, self.token))
        log.info("sync started → %s", self.addr)
        self._report("connecting", f"→ {self.addr}")

    def _pass(self) -> None:
        lock = _pass_lock(self.local_store)
        if not lock.acquire(timeout=1.0):
            self._report("syncing", "waiting for the previous sync pass to stop")
            return
        try:
            self._report("syncing")
            n = self._engine.sync_once(should_stop=self._worker.stop_requested)
            rep = self._engine.last_report or {}
            if n:
                log.info("synced %d samples", n)
            kept = {**rep.get("rejected", {}), **rep.get("excluded", {})}
            conflicted, self._conflicted = self._conflicted, bool(rep.get("conflicts"))
            if self._conflicted:
                self._report("syncing", "resolving overlap…")
                if not conflicted:       # re-read the hub's state now — once: a
                    self._worker.wake()  # conflict that persists waits the interval
            elif kept:
                why = next(iter(kept.values()))
                self._report("warn", f"{len(kept)} epoch(s) kept local-only: "
                                     f"{why}"[:80])
            else:
                detail = f"synced {n} samples" if n else "up to date"
                ahead = rep.get("hub_ahead")
                if ahead:
                    detail += f" (hub ahead on {len(ahead)} epoch(s))"
                self._report("idle", detail)
        except Exception as exc:                      # noqa: BLE001  (reconnect next tick)
            if self._worker.stop_requested():
                return                   # stop() cancelled the RPC: not an error
            log.warning("sync pass failed (retry in %.0fs): %s", self.interval, exc)
            self._report("error", str(exc).splitlines()[0][:80])
        finally:
            lock.release()

    def _close(self) -> None:
        ch, self._channel = self._channel, None
        if ch is not None:
            try:
                ch.close()               # stop() may have closed it already
            except Exception:            # noqa: BLE001
                pass
        self._engine = None
        log.info("sync stopped")
        self._report("offline", "")
