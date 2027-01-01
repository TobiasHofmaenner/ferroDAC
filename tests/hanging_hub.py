"""A hung hub for GUI-thread tests: a real gRPC server speaking the ferroDAC
contract where EVERY RPC hangs until the caller's deadline (or its cancel) ends
it, the way helios answered nothing under boot I/O pressure (2026-12-16).

- ``HangingHub()``: start it, point the app at ``hub.addr``. ``answer(name, fn)``
  makes one method answer instead (``"Store/ListSources"``; ``fn(request)`` returns
  the response, or an iterable of them for a server stream); ``hang(name)`` makes
  it hang again. ``calls`` counts the RPCs the hub received, per method.
- ``GuiRpcRecorder``: wraps every synchronous client channel (``grpc.insecure_channel``)
  so each RPC made ON THE MAIN (GUI) THREAD is recorded with its stack: the hub
  must never be waited on there. ``install(monkeypatch)`` patches the module.
- ``StallProbe``: a QTimer heartbeat on the GUI thread and a watcher thread that
  records every gap over ``threshold`` seconds with the main thread's stack while
  it is still stalled (the app's watchdog, ``diagnostics.install_gui_watchdog``,
  made assertable), sampled every 10 ms through the stall: a ``Stall`` says whether
  the GUI thread WAITED in it (a lock, an event, a sleep, a join, a future) or sat
  in hub code, or only computed (a frame counts when two samples in a row find the
  thread at the same line: a blocking call, not code passing through).

Import with ``from hanging_hub import ...`` (pytest puts tests/ on sys.path).
"""

from __future__ import annotations

import re
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import grpc
from ferrodac.diagnostics import main_thread_stack, release_frames
from ferrodac_contract.v1 import data_plane_pb2 as pb
from google.protobuf import message_factory

_PKG = "ferrodac_contract.v1"


def _methods() -> dict:
    """'/pkg.Service/Method' -> (short 'Service/Method', request class, response
    class, client_streaming, server_streaming) for every method of the contract."""
    out = {}
    for svc in pb.DESCRIPTOR.services_by_name.values():
        for m in svc.methods:
            out[f"/{svc.full_name}/{m.name}"] = (
                f"{svc.name}/{m.name}",
                message_factory.GetMessageClass(m.input_type),
                message_factory.GetMessageClass(m.output_type),
                m.client_streaming, m.server_streaming)
    return out


class HangingHub:
    def __init__(self, max_workers: int = 96):
        self._methods = _methods()
        self._answers: dict = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.calls: Counter = Counter()
        self.server = grpc.server(ThreadPoolExecutor(max_workers=max_workers),
                                  handlers=[_Handler(self)])
        self.port = self.server.add_insecure_port("127.0.0.1:0")
        self.addr = f"127.0.0.1:{self.port}"

    def start(self) -> "HangingHub":
        self.server.start()
        return self

    def stop(self) -> None:
        self._stop.set()                              # every hung handler returns
        self.server.stop(grace=None)

    def answer(self, name: str, fn) -> None:
        with self._lock:
            self._answers[name] = fn

    def hang(self, name: str) -> None:
        with self._lock:
            self._answers.pop(name, None)

    def answers(self, name: str):
        with self._lock:
            return self._answers.get(name)

    def _hold(self, context) -> None:
        """Hang until the call ends on the client side (deadline or cancel) or the
        hub stops, then fail it as a hub that never answered."""
        done = threading.Event()
        context.add_callback(done.set)
        while not done.wait(0.05) and not self._stop.is_set():
            pass
        context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "hung hub")

    def _unary(self, name):
        def handle(request, context):
            self.calls[name] += 1
            fn = self.answers(name)
            if fn is None:
                self._hold(context)
            return fn(request)
        return handle

    def _stream_out(self, name):
        def handle(request, context):
            self.calls[name] += 1
            fn = self.answers(name)
            if fn is None:
                self._hold(context)
            yield from fn(request)
        return handle

    def _stream_in(self, name, streams_out):
        def handle(request_iter, context):
            self.calls[name] += 1
            fn = self.answers(name)
            if fn is None:
                self._hold(context)
            res = fn(request_iter)
            if streams_out:
                yield from res
            else:
                return res
        if streams_out:
            return handle

        def unary_out(request_iter, context):
            self.calls[name] += 1
            fn = self.answers(name)
            if fn is None:
                self._hold(context)
            return fn(request_iter)
        return unary_out


class _Handler(grpc.GenericRpcHandler):
    def __init__(self, hub: HangingHub):
        self.hub = hub

    def service(self, details):
        spec = self.hub._methods.get(details.method)
        if spec is None:
            return None
        name, req, resp, cstream, sstream = spec
        kw = {"request_deserializer": req.FromString,
              "response_serializer": resp.SerializeToString}
        if not cstream and not sstream:
            return grpc.unary_unary_rpc_method_handler(self.hub._unary(name), **kw)
        if not cstream and sstream:
            return grpc.unary_stream_rpc_method_handler(self.hub._stream_out(name), **kw)
        if cstream and not sstream:
            return grpc.stream_unary_rpc_method_handler(
                self.hub._stream_in(name, False), **kw)
        return grpc.stream_stream_rpc_method_handler(
            self.hub._stream_in(name, True), **kw)


class _Record(grpc.UnaryUnaryClientInterceptor, grpc.UnaryStreamClientInterceptor,
              grpc.StreamUnaryClientInterceptor, grpc.StreamStreamClientInterceptor):
    """Notes each call. A call on the channel once it is closed raises the
    ValueError a plain closed channel raises: an intercepted closed channel
    crashes the process in grpc's registered-call lookup instead (grpcio 1.82)."""

    def __init__(self, rec: "GuiRpcRecorder"):
        self.rec = rec
        self.closed = False

    def _note(self, details):
        if self.closed:
            raise ValueError("Cannot invoke RPC on closed channel!")
        self.rec.note(details.method)

    def intercept_unary_unary(self, continuation, details, request):
        self._note(details)
        return continuation(details, request)

    def intercept_unary_stream(self, continuation, details, request):
        self._note(details)
        return continuation(details, request)

    def intercept_stream_unary(self, continuation, details, request_iterator):
        self._note(details)
        return continuation(details, request_iterator)

    def intercept_stream_stream(self, continuation, details, request_iterator):
        self._note(details)
        return continuation(details, request_iterator)


class GuiRpcRecorder:
    """Every synchronous RPC started on the main thread: [(method, stack)]."""

    def __init__(self):
        self.on_gui: list = []
        self.off_gui: Counter = Counter()

    def note(self, method) -> None:
        if threading.current_thread() is threading.main_thread():
            self.on_gui.append((method, "".join(traceback.format_stack(limit=25))))
        else:
            self.off_gui[method] += 1

    def install(self, monkeypatch) -> "GuiRpcRecorder":
        real = grpc.insecure_channel

        def channel(target, options=None, compression=None):
            inner = real(target, options, compression)
            hook = _Record(self)
            close = inner.close

            def closing():
                hook.closed = True
                close()
            inner.close = closing
            return grpc.intercept_channel(inner, hook)
        monkeypatch.setattr(grpc, "insecure_channel", channel)
        return self

    def methods(self) -> list:
        return [m for m, _s in self.on_gui]


HUB_FRAMES = ("ferrodac/net/", "grpc/", "hanging_hub")    # code that talks to the hub
_WAIT_FILES = ("threading.py", "concurrent/futures/_base.py", "queue.py")
_WAIT_LINE = re.compile(r"\.acquire\(|\bsleep\(|^with\b.*lock")   # caller of a C wait


@dataclass
class Stall:
    """One GUI-thread stall: how long, the main thread's stack when it began, and
    from the samples taken through it for how long the thread waited (its innermost
    frame a blocking call), and whether it was in hub code at any of them."""
    seconds: float
    stack: str
    watched: float = 0.0        # of ``seconds``: from the threshold on
    waiting: float = 0.0        # of ``watched``
    hub: bool = False
    where: list = field(default_factory=list)   # the distinct innermost frames

    def __iter__(self):                         # (seconds, stack), as before
        return iter((self.seconds, self.stack))

    @property
    def waited(self) -> bool:
        """Whether the wait is what made it long. (To start a thread is a wait as well, of
        some 20 ms on a busy machine, in a stall that is all computing.)"""
        return self.waiting >= 0.1 or self.waiting > self.watched / 2


def _is_wait(top) -> bool:
    """Whether the innermost frame (a FrameSummary) is a blocking call."""
    if top.filename.replace("\\", "/").endswith(_WAIT_FILES):
        return True
    return bool(_WAIT_LINE.search((top.line or "").strip()))


class StallProbe:
    """GUI-thread stalls longer than ``threshold`` s while armed: ``Stall`` records
    (they unpack as (seconds, stack); the stack is the main thread's, taken while it
    was still stalled)."""

    def __init__(self, threshold: float = 0.25, beat_ms: int = 10):
        from qtpy.QtCore import QTimer
        self.threshold = threshold
        self.stalls: list = []
        self._release: list = []    # main-thread frames _watch read: dropped by _tick
        self._beat = time.monotonic()
        self._armed = False
        self._timer = QTimer()
        self._timer.timeout.connect(self._tick)
        self._timer.start(beat_ms)
        self._quit = threading.Event()
        self._th = threading.Thread(target=self._watch, name="stall-probe", daemon=True)
        self._th.start()

    def _tick(self) -> None:
        self._beat = time.monotonic()
        if self._release:
            release_frames(self._release)   # on the GUI thread (main_thread_stack)

    def arm(self) -> None:
        self._beat = time.monotonic()
        self._armed = True

    def disarm(self) -> None:
        self._armed = False

    def _watch(self) -> None:
        # never holds a main-thread frame itself: main_thread_stack hands them to
        # _tick, so their locals (GUI objects) are never freed on this thread
        since, cur, prev, at = None, None, None, time.monotonic()
        while not self._quit.wait(0.01):
            now, before = time.monotonic(), at
            at, gap = now, now - self._beat
            if self._armed and gap > self.threshold:
                summary = main_thread_stack(self._release)
                stack = "".join(summary.format()) if summary else "?"
                if since is None:
                    since = self._beat
                    cur, prev = Stall(0.0, stack), None
                if summary and cur is not None:
                    cur.watched += now - before
                    top = summary[-1]
                    here = f"{top.filename}:{top.lineno} {top.name}: {top.line}"
                    if here == prev:                 # held there: not passing through
                        cur.waiting += now - before if _is_wait(top) else 0.0
                        cur.hub |= any(f in stack for f in HUB_FRAMES)
                    prev = here
                    if not cur.where or cur.where[-1] != here:
                        cur.where.append(here)
            elif since is not None and cur is not None:
                cur.seconds = time.monotonic() - since
                self.stalls.append(cur)
                since, cur, prev = None, None, None

    def close(self) -> None:
        self._quit.set()
        self._timer.stop()
        self._th.join(1.0)
        release_frames(self._release)       # (called on the GUI thread)

    def worst(self) -> float:
        return max((s.seconds for s in self.stalls), default=0.0)

    def waits(self) -> list:
        """The stalls in which the GUI thread waited or was in hub code."""
        return [s for s in self.stalls if s.waited or s.hub]

    def report(self, stalls=None) -> str:
        return "\n".join(
            f"--- stall {s.seconds * 1000:.0f} ms (waited {s.waiting * 1000:.0f} of the last "
            f"{s.watched * 1000:.0f} ms, hub={s.hub}):\n"
            + "\n".join(f"  at {w}" for w in s.where[-6:]) + "\n" + s.stack
            for s in (self.stalls if stalls is None else stalls))
