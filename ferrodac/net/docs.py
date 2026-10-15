"""HubDocSync — relay one client's collaborative edits to/from a hub Docs.Session.

Bidirectional like HubAgent's egress Session, but TWO-WAY: opaque Yjs update bytes
+ awareness + presence flow both ways over a single stream that multiplexes every
doc room this client joined. The CRDT lives in the editor (JS); this layer is a
DUMB pipe and never parses the bytes — it only base64-codes them at the Qt/JS seam
(gRPC carries raw bytes; QWebChannel carries strings). Role-independent like tags/
projects. Re-joins every open doc on (re)connect so the hub replays state and the
session self-heals. Each session has its own out-queue: messages queued while
offline are dropped, superseded by the full state the editor re-sends when the
re-join's DocSeed arrives (main.js enterCollab). grpc.aio in its own daemon
thread; Qt-free.

Callbacks fire on the WORKER thread (like HubAgent's on_state) — the Qt glue
(hubclient.HubController) marshals them to the GUI thread via forced
QueuedConnection signals.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading

from ferrodac_contract.v1 import data_plane_pb2 as pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

from . import CONTRACT_VERSION, call_soon_safe
from .session import ReconnectingClient

log = logging.getLogger("hub.docs")


class HubDocSync(ReconnectingClient):
    _thread_name = "hub-docs"
    _disconnect_label = "doc sync"

    def __init__(self, addr: str, agent_id: str = "ferrodac",
                 on_seed=None, on_update=None, on_awareness=None,
                 on_presence=None, on_state=None):
        super().__init__(addr, on_state)     # thread / loop / stop / reconnect FSM
        self._agent_id = agent_id
        self._on_seed = on_seed              # (doc_id, should_seed: bool, text: str)
        self._on_update = on_update          # (doc_id, update_b64: str)
        self._on_awareness = on_awareness    # (doc_id, state_b64: str)
        self._on_presence = on_presence      # (doc_id, actors: list[str])
        self._outq: "asyncio.Queue | None" = None
        self._lock = threading.Lock()
        self._joined: dict = {}              # doc_id -> (actor, color), replayed on reconnect

    def _on_loop_created(self, loop) -> None:
        self._outq = asyncio.Queue()         # a queue for _send/_do_stop before session 1
        #                                      (each session swaps in its own)

    def _do_stop(self) -> None:
        super()._do_stop()                   # set the stop event…
        if self._outq is not None:
            self._outq.put_nowait(None)      # …and unblock the live session's generator

    # -- public API (any thread) — base64 in/out at the Qt/JS seam ----------
    def join(self, doc_id: str, actor: str = "", color: str = "") -> None:
        with self._lock:
            self._joined[doc_id] = (actor, color)
        self._send(pb.DocClientMsg(join=pb.DocJoin(
            doc_id=doc_id, actor=actor, color=color)))

    def leave(self, doc_id: str) -> None:
        with self._lock:
            self._joined.pop(doc_id, None)
        self._send(pb.DocClientMsg(leave=pb.DocLeave(doc_id=doc_id)))

    def send_update(self, doc_id: str, update_b64: str, compaction: bool = False) -> None:
        self._send(pb.DocClientMsg(update=pb.DocUpdate(
            doc_id=doc_id, update=base64.b64decode(update_b64), compaction=compaction)))

    def send_awareness(self, doc_id: str, state_b64: str) -> None:
        self._send(pb.DocClientMsg(awareness=pb.DocAwareness(
            doc_id=doc_id, state=base64.b64decode(state_b64))))

    def send_snapshot(self, doc_id: str, text: str) -> None:
        self._send(pb.DocClientMsg(snapshot=pb.DocSnapshot(doc_id=doc_id, text=text)))

    # -- internals -----------------------------------------------------------
    def _send(self, msg) -> None:
        call_soon_safe(self._loop, self._safe_put, msg)

    def _safe_put(self, msg) -> None:
        try:
            self._outq.put_nowait(msg)
        except Exception:
            pass

    def _dispatch(self, msg) -> None:
        """Hand an incoming DocServerMsg to the right callback (worker thread)."""
        which = msg.WhichOneof("msg")
        try:
            if which == "seed" and self._on_seed is not None:
                self._on_seed(msg.seed.doc_id, msg.seed.should_seed, msg.seed.text)
            elif which == "update" and self._on_update is not None:
                self._on_update(msg.update.doc_id,
                                base64.b64encode(msg.update.update).decode("ascii"))
            elif which == "awareness" and self._on_awareness is not None:
                self._on_awareness(
                    msg.awareness.doc_id,
                    base64.b64encode(msg.awareness.state).decode("ascii"))
            elif which == "presence" and self._on_presence is not None:
                self._on_presence(msg.presence.doc_id, list(msg.presence.actors))
        except Exception:                    # a callback must never kill the stream
            log.exception("doc callback failed")

    async def _run_session(self, ch) -> None:
        # A FRESH out-queue per session, pinned to its generator: the previous
        # session's generator can outlive its dead call, parked on its queue, and
        # with one shared queue it took the new session's first message (lost) and
        # could take stop()'s sentinel. None ends that stale generator; whatever
        # was still queued for the old session is dropped: the re-join replays
        # every room, and the editor answers its DocSeed with its full state.
        old, self._outq = self._outq, asyncio.Queue()
        if old is not None:
            old.put_nowait(None)
        call = rpc.DocsStub(ch).Session(self._outgen(self._outq))
        # raced against stop: a call blocked on an unresponsive hub is cancelled at
        # once instead of holding stop() (and the GUI's disconnect) up
        await self._pump_until_stopped(call, self._pump(call))

    async def _pump(self, call) -> None:
        async for msg in call:
            self._dispatch(msg)

    async def _outgen(self, outq: "asyncio.Queue"):
        """One session's requests: hello, the re-joins, then ``outq`` (this
        session's own queue — never a successor's) until None or stop."""
        yield pb.DocClientMsg(hello=pb.Hello(
            agent_id=self._agent_id, contract_version=CONTRACT_VERSION))
        with self._lock:
            joined = list(self._joined.items())
        for doc_id, (actor, color) in joined:    # re-join every open doc on (re)connect
            yield pb.DocClientMsg(join=pb.DocJoin(
                doc_id=doc_id, actor=actor, color=color))
        self._notify(True, f"doc sync connected to {self._addr}")
        while True:
            msg = await outq.get()
            if msg is None or self._stop.is_set():
                break
            yield msg
