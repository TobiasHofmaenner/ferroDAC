"""Hub connect must not block the GUI thread on ListSources (§21.4).

`HubController.connect_to_hub` used to call `HubReadTier.sources()` — a synchronous gRPC
ListSources with a 4 s timeout — inline, so every connect (including the launch
autoconnect) froze the event loop for as long as the hub took to answer. The
catalog fetch now rides `ReadService.call` and lands through a completion
callback on the GUI thread; until then the controller reports it is loading.

The hub is faked at the stub level: `StoreStub.ListSources` stalls on an Event
(honouring the RPC timeout, like a hung hub), so the real `HubReadTier.sources`
path runs. The tag/doc sync clients are replaced with inert fakes so no gRPC
worker threads start; the read channel itself is lazy and never dials.
"""

import threading
import time
import types

import pytest

pytest.importorskip("grpc")

from ferrodac.store.asyncread import ReadService  # noqa: E402

_SRCS = [("dev/a", "A", "V", "scalar"), ("dev/spec", "Spec", "", "trace")]


class _Sig:
    def __init__(self):
        self.slots = []

    def connect(self, fn):
        self.slots.append(fn)

    def disconnect(self, fn):
        if fn not in self.slots:
            raise TypeError("not connected")       # what Qt raises
        self.slots.remove(fn)


class _Markers:
    def __init__(self):
        self.tag_changed, self.tag_removed = _Sig(), _Sig()

    def snapshot(self):
        return []


class _Dash:
    def __init__(self):
        self.markers = _Markers()
        self.send_command = self.set_config = None
        self.refresh_threads = []                  # thread of each refresh_ports call

    def local_uuids(self):
        return set()

    def refresh_ports(self, *_):
        self.refresh_threads.append(threading.current_thread())

    def clear_remote_devices(self):
        pass


class _Resolver:
    def __init__(self):
        self.remote = None

    def set_remote(self, tier):
        self.remote = tier

    def clear_remote(self):
        self.remote = None


class _InertSync:
    """Stands in for HubTagSync / HubDocSync: no threads, no dialing."""

    def __init__(self, *a, **kw):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def request_stop(self):
        pass

    def join_worker(self, timeout=None):
        return True

    def publish(self, *_a, **_kw):
        pass


def _stalled_store(gate, calls):
    """A StoreStub whose ListSources hangs until `gate` is set (or the RPC
    timeout lapses, then raises like a DEADLINE_EXCEEDED)."""
    def ctor(_channel):
        def list_sources(req, timeout=None):
            calls.append(threading.current_thread())
            if not gate.wait(timeout):
                raise TimeoutError("DEADLINE_EXCEEDED")
            return types.SimpleNamespace(sources=[
                types.SimpleNamespace(key=k, name=n, unit=u, dtype=d)
                for k, n, u, d in _SRCS])
        return types.SimpleNamespace(ListSources=list_sources)
    return ctor


@pytest.fixture
def stalled_hub(qapp, monkeypatch):
    import ferrodac.net.readtier as readtier
    gate, calls = threading.Event(), []
    monkeypatch.setattr(readtier.rpc, "StoreStub", _stalled_store(gate, calls))
    monkeypatch.setattr("ferrodac.net.tags.HubTagSync", _InertSync)
    monkeypatch.setattr("ferrodac.net.docs.HubDocSync", _InertSync)
    yield gate, calls
    gate.set()                                     # never leave a worker parked


def _controller(reads):
    from ferrodac.ui.hubclient import HubController
    dash = _Dash()
    mgr = types.SimpleNamespace(active_changed=_Sig(), available_changed=_Sig())
    hub = HubController(dash, None, mgr, resolver=_Resolver(), reads=reads)
    status = []
    hub.status.connect(status.append)
    return hub, dash, status


def _pump(qapp, pred, secs=3.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    return False


@pytest.mark.parametrize("with_reads", [True, False],
                         ids=["read-service", "no-read-service"])
def test_connect_against_a_stalled_hub_does_not_block_the_event_loop(
        qapp, stalled_hub, with_reads):
    gate, calls = stalled_hub
    reads = ReadService(None) if with_reads else None
    hub, dash, status = _controller(reads)
    try:
        t0 = time.monotonic()
        hub.connect_to_hub("127.0.0.1:1", as_agent=False, as_viewer=False)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"connect blocked {elapsed:.2f}s on ListSources"
        assert hub.read_tier is not None
        assert hub.hub_sources() == [] and hub.hub_sources_loading
        assert any("loading hub sources" in m for m in status), status

        # the event loop turns while the ListSources RPC is still stalled
        assert _pump(qapp, lambda: bool(calls)), "ListSources never issued"
        assert calls[0] is not threading.main_thread()      # ran off the GUI thread
        ticked = []
        from qtpy.QtCore import QTimer
        QTimer.singleShot(0, lambda: ticked.append(True))
        assert _pump(qapp, lambda: bool(ticked)), "event loop blocked"
        assert not gate.is_set() and hub.hub_sources_loading

        gate.set()                                 # the hub answers
        assert _pump(qapp, lambda: hub.hub_sources() == _SRCS), hub.hub_sources()
        assert not hub.hub_sources_loading
        assert dash.refresh_threads == [threading.main_thread()]  # ports, on the GUI
        assert hub.read_tier.source_dtype("dev/spec") == "trace"  # dtype cache warmed
        assert any("2 hub sources loaded" in m for m in status), status
    finally:
        hub.disconnect()
        if reads is not None:
            reads.shutdown()


def test_a_result_landing_after_disconnect_is_dropped(qapp, stalled_hub):
    gate, calls = stalled_hub
    reads = ReadService(None)
    hub, dash, _status = _controller(reads)
    try:
        hub.connect_to_hub("127.0.0.1:1", as_agent=False, as_viewer=False)
        assert _pump(qapp, lambda: bool(calls)), "ListSources never issued"
        hub.disconnect()                           # user disconnects mid-fetch
        assert not hub.hub_sources_loading
        gate.set()                                 # …then the old RPC answers
        _pump(qapp, lambda: False, secs=0.3)       # let any stale delivery run
        assert hub.hub_sources() == []             # no ghost catalog after disconnect
        assert dash.refresh_threads == []
    finally:
        hub.disconnect()
        reads.shutdown()
