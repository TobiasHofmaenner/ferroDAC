"""ReconnectingClient — the reconnect/back-off/teardown FSM every hub channel
controller shares (DESIGN §12.1).

The audit found this loop copy-pasted FIVE times (agent, viewer, tags, projects,
docs), its semantics already diverging. It is now here, once: the base owns the
worker thread, the event loop, the channel lifecycle, the 2 s back-off, the
"a CancelledError is a disconnect (reconnect), not a shutdown (only stop() is)"
rule, and clean loop teardown. A subclass implements ``_run_session(channel)``
with just its per-concern stream logic (the part that actually differs), sets
``_thread_name`` + ``_disconnect_label``, and optionally overrides
``_on_loop_created`` (to build an out-queue) / ``_do_stop`` (to unblock it).
A session blocked on a stream call races it against stop with
``_pump_until_stopped``, so an unresponsive hub never holds stop up.

Stopping is two-phase: ``request_stop()`` asks the worker to exit without
waiting, ``join_worker(timeout)`` waits for it; ``stop()`` is both. ``stop_all``
stops several clients against one shared deadline (the GUI's disconnect).

Qt-free (plain threading + grpc.aio), like the rest of net/.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

import grpc

from . import GRPC_CHANNEL_OPTIONS, _drain, call_soon_safe, retire_loop

log = logging.getLogger("hub.session")


class ReconnectingClient:
    _thread_name = "hub-client"        # the worker thread's name
    _disconnect_label = "hub"          # prefix for the "<label> disconnected" notice

    def __init__(self, addr: str, on_state=None):
        self._addr = addr
        self._on_state = on_state      # callback(connected: bool, detail: str)
        self._thread: "threading.Thread | None" = None
        self._loop: "asyncio.AbstractEventLoop | None" = None
        self._stop: "asyncio.Event | None" = None
        # set by request_stop(); read by the worker once its loop exists, so a stop
        # requested before then (no loop to schedule _do_stop on) is not lost
        self._stop_requested = False

    # -- lifecycle (identical for every channel) ----------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_requested = False
        self._thread = threading.Thread(
            target=self._run, name=self._thread_name, daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """Ask the worker to exit (the stop event; ``_do_stop``) and return at once.
        Thread-safe, idempotent, harmless on a client never started or already gone."""
        self._stop_requested = True
        call_soon_safe(self._loop, self._do_stop)

    def join_worker(self, timeout: "float | None" = None) -> bool:
        """Wait up to ``timeout`` s for the worker thread to exit. True once it has
        (or none ran); the client then forgets it. False while it still runs.
        (Not ``join``: HubDocSync.join joins a doc room.)"""
        t = self._thread
        if t is not None:
            t.join(timeout)
            if t.is_alive():
                return False
            if self._thread is t:
                self._thread = None
        return True

    def stop(self) -> None:
        """request_stop() + join_worker(3.0). A worker still running after that is
        logged and forgotten (a daemon thread; it exits once its pending call
        fails)."""
        self.request_stop()
        if not self.join_worker(3.0):
            log.warning("%s did not stop within 3 s; leaving its thread behind",
                        self._thread_name)
        self._thread = None

    def _do_stop(self) -> None:
        """Signal the loop to exit. Override to ALSO unblock a blocked out-queue
        generator (agent/docs), then call super()._do_stop(). Runs on the worker
        thread: on its loop, or (a stop requested before the loop existed) just
        before the loop starts."""
        if self._stop is not None:
            self._stop.set()

    def _notify(self, connected: bool, detail: str) -> None:
        log.info("%s", detail)
        if self._on_state is not None:
            try:
                self._on_state(connected, detail)
            except Exception:          # a bad observer must never break the loop
                pass

    # -- worker thread ------------------------------------------------------
    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._on_loop_created(loop)    # hook: build per-loop state (e.g. an outq)
        self._stop = asyncio.Event()
        self._loop = loop              # set LAST → senders see a ready loop/queue
        if self._stop_requested:       # request_stop() came before the loop existed
            self._do_stop()
        try:
            loop.run_until_complete(self._loop_forever())
        finally:
            _drain(loop)
            retire_loop(loop)          # closed later: grpc.aio may still deliver to it

    def _on_loop_created(self, loop) -> None:
        """Hook: create per-loop state (e.g. the out-queue) before the loop runs."""

    async def _loop_forever(self) -> None:
        while not self._stop.is_set():
            try:
                async with grpc.aio.insecure_channel(
                        self._addr, options=GRPC_CHANNEL_OPTIONS) as ch:
                    await self._run_session(ch)
            except asyncio.CancelledError:
                # grpc.aio also surfaces a locally-cancelled CALL this way (the hub
                # vanishing mid-write). Only OUR stop() is a shutdown; anything else
                # is a disconnect → reconnect. (Treating every CancelledError as a
                # shutdown once left the agent silently dead after a hub restart.)
                if self._stop.is_set():
                    break
                self._notify(
                    False, f"{self._disconnect_label} disconnected: stream cancelled")
            except Exception as e:             # hub down / connection lost
                self._notify(False, f"{self._disconnect_label} disconnected: {e}")
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass                           # back off, then reconnect

    async def _run_session(self, channel) -> None:
        """One connected session: the per-concern stream logic. Returns when the
        session ends (naturally or on stop). Subclass MUST implement."""
        raise NotImplementedError

    async def _pump_until_stopped(self, call, pump) -> None:
        """Run ``pump`` (a coroutine reading the stream ``call``) until it ends or
        stop is requested, whichever comes first. On stop the call and the pump
        are cancelled at once: a call blocked on an unresponsive hub (TCP accepted,
        HTTP/2 never answered) must not hold stop() up. A pump that ended on its
        own has its outcome re-raised (an error → the disconnect notice; a
        CancelledError → a disconnect too, see _loop_forever)."""
        task = asyncio.ensure_future(pump)
        stopper = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not task.done():        # stop won (or this session is torn down)
                call.cancel()
            for t in (task, stopper):
                t.cancel()
            await asyncio.gather(task, stopper, return_exceptions=True)
        if not self._stop.is_set():
            task.result()


def stop_all(clients, timeout: float = 2.0) -> list:
    """Stop several clients against ONE shared deadline: request_stop() on every
    client first, then join each with whatever is left of ``timeout``, so N
    clients cost at most ``timeout`` in total, not N x 3 s one after another.
    Returns (and logs) the clients whose worker was still running at the deadline;
    their daemon threads exit on their own once their pending call fails."""
    clients = [c for c in clients if c is not None]
    for c in clients:
        c.request_stop()
    deadline = time.monotonic() + timeout
    left = []
    for c in clients:
        if not c.join_worker(max(0.0, deadline - time.monotonic())):
            left.append(c)
    for c in left:
        log.warning("%s did not stop within %.1f s; leaving its thread behind",
                    getattr(c, "_thread_name", type(c).__name__), timeout)
    return left
