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
  made assertable).

Import with ``from hanging_hub import ...`` (pytest puts tests/ on sys.path).
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import grpc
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


class StallProbe:
    """GUI-thread stalls longer than ``threshold`` s while armed: [(seconds, stack)]
    (the stack is the main thread's, taken while it was still stalled)."""

    def __init__(self, threshold: float = 0.25, beat_ms: int = 10):
        from qtpy.QtCore import QTimer
        self.threshold = threshold
        self.stalls: list = []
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

    def arm(self) -> None:
        self._beat = time.monotonic()
        self._armed = True

    def disarm(self) -> None:
        self._armed = False

    def _watch(self) -> None:
        main = threading.main_thread()
        since, stack = None, ""
        while not self._quit.wait(0.01):
            gap = time.monotonic() - self._beat
            if self._armed and gap > self.threshold:
                if since is None:
                    since = self._beat
                    frame = sys._current_frames().get(main.ident)
                    stack = "".join(traceback.format_stack(frame)) if frame else "?"
            elif since is not None:
                self.stalls.append((time.monotonic() - since, stack))
                since = None

    def close(self) -> None:
        self._quit.set()
        self._timer.stop()
        self._th.join(1.0)

    def worst(self) -> float:
        return max((s for s, _ in self.stalls), default=0.0)

    def report(self) -> str:
        return "\n".join(f"--- stall {s * 1000:.0f} ms:\n{st}" for s, st in self.stalls)
