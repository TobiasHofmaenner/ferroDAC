"""RecordSync — mirror one kind of LWW record to a hub channel (DESIGN §18.2).

Tags (§7.3), hub projects (§8.1) and samples (§18.2) all sync the same way, so the
client is written once and parameterised by the stub, the three RPCs and the
converters:

* every published record is held in a pending map (id -> wire record, the newest
  per id) and **re-published on every (re)connect**, tombstones included, so a
  write made while the hub was down still converges;
* a live publish of a tombstone goes through the kind's Delete RPC, everything
  else (and every replay) through its Publish RPC (samples pass their Publish RPC
  as the Delete one too, so a tombstone always carries the full record);
* the Watch stream (snapshot, then live) hands each incoming record, converted,
  to a callback. The hub fans our own writes back to us; the local stores merge
  idempotently by version, so there is no echo loop.

Role-independent and Qt-free; grpc.aio runs in the ReconnectingClient's worker
thread and the callback fires on that thread (the Qt glue re-posts it to the GUI
thread). The kind-specific classes (HubTagSync, HubProjectSync, HubSampleSync)
are thin subclasses that only supply the parameters.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, AsyncIterator, Callable

from ..core.errors import report
from .session import ReconnectingClient


class RecordSync(ReconnectingClient):
    """One record channel. Parameters:

    * ``stub_factory(channel)`` -> the service stub;
    * ``publish_rpc(stub, wire)`` / ``delete_rpc(stub, wire)`` -> awaitable — the
      Publish and Delete calls for one wire record (``delete_rpc`` receives the
      tombstone and builds the Delete request from its id/version/origin_id);
    * ``watch_rpc(stub)`` -> an async iterator of WIRE RECORDS (the subclass
      unwraps the event message);
    * ``to_proto(local)`` / ``from_proto(wire)`` — the converters;
    * ``on_record(local)`` — an incoming record (or tombstone);
    * ``report_as`` — the noun failures are reported under (``"tag"`` →
      ``"tag publish"`` / ``"tag replay"`` through ``core.errors.report``), or
      None to leave them unreported (they are replayed on reconnect either way);
    * ``logger`` — where reports go.
    """

    _thread_name = "hub-records"
    _disconnect_label = "record sync"

    def __init__(self, addr: str, *, agent_id: str = "ferrodac",
                 stub_factory: Callable[[Any], Any],
                 publish_rpc: Callable[[Any, Any], Any],
                 delete_rpc: Callable[[Any, Any], Any],
                 watch_rpc: Callable[[Any], AsyncIterator[Any]],
                 to_proto: Callable[[Any], Any],
                 from_proto: Callable[[Any], Any],
                 on_record: "Callable[[Any], None] | None" = None,
                 on_state=None, report_as: "str | None" = None,
                 logger: "logging.Logger | None" = None):
        super().__init__(addr, on_state)       # thread / loop / stop / reconnect FSM
        self._agent_id = agent_id
        self._stub_factory = stub_factory
        self._publish_rpc = publish_rpc
        self._delete_rpc = delete_rpc
        self._watch_rpc = watch_rpc
        self._to_proto = to_proto
        self._from_proto = from_proto
        self._on_record = on_record
        self._report_as = report_as
        self._log = logger or logging.getLogger("hub.records")
        self._stub: Any = None                 # set on the loop thread when connected
        self._lock = threading.Lock()
        self._pending: dict = {}               # id -> wire record (replayed on reconnect)

    # -- public API (any thread) --------------------------------------------
    def publish(self, record: Any) -> None:
        """Publish a local record (or, if it is deleted, its tombstone). Held for
        replay on reconnect; sent now if connected."""
        wire = self._to_proto(record)
        with self._lock:
            self._pending[wire.id] = wire
        self._schedule(self._send_one(wire))

    # -- internals -----------------------------------------------------------
    def _schedule(self, coro) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(lambda: loop.create_task(coro))
        else:
            coro.close()                       # not running yet — replayed later

    def _failed(self, what: str, key: str) -> None:
        """Called inside an ``except`` block: report the failure (rate-limited,
        with the traceback) when this kind reports, else leave it to the replay."""
        if self._report_as is not None:
            report(self._log, f"{self._report_as} {what}", key=key)

    async def _send_one(self, wire: Any) -> None:
        stub = self._stub
        if stub is None:
            return                             # offline — reconnect replays it
        try:
            if wire.deleted:
                await self._delete_rpc(stub, wire)
            else:
                await self._publish_rpc(stub, wire)
        except Exception:                      # noqa: BLE001 — replayed on reconnect
            self._failed("publish", wire.id)

    async def _run_session(self, channel) -> None:
        self._stub = self._stub_factory(channel)
        self._notify(True, f"{self._disconnect_label} connected to {self._addr}")
        stop = self._stop
        try:
            await self._replay()               # re-assert local records on (re)connect
            if stop is None:                   # unreachable: the loop made it
                return
            watch = asyncio.create_task(self._watch())
            stopper = asyncio.create_task(stop.wait())
            await asyncio.wait({watch, stopper}, return_when=asyncio.FIRST_COMPLETED)
            for t in (watch, stopper):
                t.cancel()
            await asyncio.gather(watch, stopper, return_exceptions=True)
        finally:
            self._stub = None

    async def _replay(self) -> None:
        with self._lock:
            pending = list(self._pending.values())
        stub = self._stub
        for wire in pending:                   # uniform replay (tombstones too)
            try:
                await self._publish_rpc(stub, wire)
            except Exception:                  # noqa: BLE001 — the next reconnect replays
                self._failed("replay", wire.id)
                return

    async def _watch(self) -> None:
        async for wire in self._watch_rpc(self._stub):
            if self._on_record is not None:
                self._on_record(self._from_proto(wire))
