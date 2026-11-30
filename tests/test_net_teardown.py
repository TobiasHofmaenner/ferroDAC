"""Worker-loop teardown (ferrodac.net._drain).

The hub sync controllers each run a grpc.aio loop in a thread; on (re)connect the
loop's default ThreadPoolExecutor spins up NON-daemon worker threads. If _drain
doesn't shut that executor down they leak per reconnect and hang the whole
process at exit (the interpreter joins them and they never stop) — the
"won't terminate while connected to the hub" bug. This pins the shutdown.
"""

import asyncio
import socket
import threading
import time

import pytest

from ferrodac.net import _drain


def test_drain_shuts_down_default_executor():
    loop = asyncio.new_event_loop()
    grabbed = {}
    # use the loop's default executor → it spins up a (non-daemon) worker thread
    loop.run_until_complete(
        loop.run_in_executor(None, lambda: grabbed.setdefault(
            "t", threading.current_thread())))
    worker = grabbed["t"]
    assert worker.is_alive() and not worker.daemon     # the leak-prone kind

    _drain(loop)                                        # …must wake + join it
    loop.close()
    worker.join(timeout=5)
    assert not worker.is_alive(), "default-executor worker leaked (blocks exit)"


def test_agent_reports_failure_for_a_dead_hub():
    """The agent's link state reflects the REAL channel: connecting to a dead port
    reports connected=False (it must NOT optimistically say connected). Regression for
    the 'button always green' bug — the optimism was in the agent itself."""
    import time

    import pytest
    from ferrodac.net import GRPC_AVAILABLE
    if not GRPC_AVAILABLE:
        pytest.skip("grpcio unavailable")
    from ferrodac.net.agent import HubAgent

    states = []
    ag = HubAgent("127.0.0.1:1", agent_id="t",          # port 1 → nothing listening
                  on_state=lambda connected, _d: states.append(connected))
    ag.start()
    try:
        t = time.time()
        while time.time() - t < 8 and False not in states:
            time.sleep(0.05)
        assert False in states, f"never reported failure: {states}"
        assert True not in states, f"falsely reported connected: {states}"
    finally:
        ag.stop()


# -- stop against an unresponsive hub (two-phase stop) ------------------------
#
# A hub that accepts TCP but never answers HTTP/2 (a wedged process, a black-holed
# link) leaves a Session call blocked forever. Every hub stream client must still
# stop at once — the GUI thread's disconnect() waits for them — and disconnect()
# asks all of them to stop first, then waits against ONE shared deadline.


@pytest.fixture
def silent_hub():
    """An address whose socket listen()s (the kernel completes the TCP handshake)
    but never speaks HTTP/2."""
    from ferrodac.net import GRPC_AVAILABLE
    if not GRPC_AVAILABLE:
        pytest.skip("grpcio unavailable")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(16)
    try:
        yield "127.0.0.1:%d" % s.getsockname()[1]
    finally:
        s.close()


def _wait_loop(client, timeout=5.0):
    t = time.monotonic()
    while client._loop is None and time.monotonic() - t < timeout:
        time.sleep(0.01)
    assert client._loop is not None, "worker loop never came up"


def test_agent_stop_against_silent_hub_is_prompt(silent_hub):
    from ferrodac.net.agent import HubAgent

    in_session = threading.Event()

    class Agent(HubAgent):
        async def _run_session(self, ch):
            in_session.set()
            await super()._run_session(ch)

    ag = Agent(silent_hub, agent_id="t")
    ag.start()
    worker = ag._thread
    assert in_session.wait(5), "session never started"
    time.sleep(0.3)                         # …and is now blocked on the silent hub
    t = time.monotonic()
    ag.stop()
    elapsed = time.monotonic() - t
    alive = worker.is_alive()
    worker.join(timeout=30)                 # don't leak it into later tests
    assert elapsed < 1.0, f"stop() took {elapsed:.2f} s against a silent hub"
    assert not alive, "stop() returned with the worker thread still running"


def test_parallel_stop_shares_one_deadline(silent_hub):
    from ferrodac.net.agent import HubAgent
    from ferrodac.net.docs import HubDocSync
    from ferrodac.net.session import stop_all
    from ferrodac.net.tags import HubTagSync

    clients = [HubAgent(silent_hub, agent_id="t"),
               HubDocSync(silent_hub, agent_id="t"),
               HubTagSync(silent_hub, agent_id="t")]
    for c in clients:
        c.start()
    workers = [c._thread for c in clients]
    for c in clients:
        _wait_loop(c)
    time.sleep(0.5)                         # every session blocked on the hub
    t = time.monotonic()
    left = stop_all(clients, timeout=2.0)
    elapsed = time.monotonic() - t
    alive = [w.name for w in workers if w.is_alive()]
    for w in workers:
        w.join(timeout=30)
    assert elapsed < 1.5, f"stopping three clients took {elapsed:.2f} s"
    assert left == [] and alive == [], f"still running: {left} {alive}"


class _StuckClient:
    """A client whose worker never ends: join_worker waits out its whole timeout."""

    def __init__(self, log):
        self._log = log

    def request_stop(self):
        self._log.append("request_stop")

    def join_worker(self, timeout=None):
        self._log.append("join")
        time.sleep(timeout)
        return False


def test_stop_all_requests_every_stop_before_one_shared_deadline():
    from ferrodac.net.session import stop_all

    log = []
    stuck = [_StuckClient(log) for _ in range(3)]
    t = time.monotonic()
    left = stop_all(stuck, timeout=0.3)
    elapsed = time.monotonic() - t
    assert log[:3] == ["request_stop"] * 3     # phase 1: ask every client first
    assert left == stuck                        # each still-running one is returned
    assert elapsed < 0.6, f"{elapsed:.2f} s: the deadline was not shared"


def test_stop_requested_before_the_loop_exists_is_not_lost(silent_hub):
    """request_stop() between start() and the worker creating its loop must still
    stop the worker (it used to be dropped: the client then retried for ever)."""
    from ferrodac.net.tags import HubTagSync

    gate = threading.Event()

    class Slow(HubTagSync):
        def _on_loop_created(self, loop):
            gate.wait(5)                    # hold the worker before _loop is set

    c = Slow(silent_hub, agent_id="t")
    c.start()
    worker = c._thread
    c.request_stop()                        # no loop yet
    gate.set()
    stopped = c.join_worker(2.0)
    if not stopped:                         # clean up the leaked worker
        c.request_stop()
        worker.join(timeout=5)
    assert stopped, "a stop requested before the loop existed was lost"


# -- a worker's loop is retired, not closed (grpc.aio's poller may still deliver) ----
#
# On Windows grpc.aio's poller thread delivers completions straight into the owning
# loop with call_soon_threadsafe(); a loop closed the moment the worker returned makes
# that raise inside the poller thread, which dies and takes every later grpc.aio call
# in the process with it (stops run to their deadline, the last channel's collection
# spins forever). So a worker's loop keeps accepting threadsafe calls after the worker
# exited and is closed only after the retire grace.

def test_retire_loop_keeps_the_loop_open_for_late_deliveries_then_closes_it():
    from ferrodac import net
    loop = asyncio.new_event_loop()
    try:
        timer = net.retire_loop(loop, grace=0.2)
        assert not loop.is_closed()
        loop.call_soon_threadsafe(lambda: None)     # what grpc's poller does on Windows
        timer.join(timeout=5)
        assert loop.is_closed(), "retired loop was not closed after the grace"
    finally:
        if not loop.is_closed():
            loop.close()


def test_stopped_worker_leaves_its_loop_open_until_the_grace(monkeypatch):
    from ferrodac import net
    from ferrodac.net import GRPC_AVAILABLE
    if not GRPC_AVAILABLE:
        pytest.skip("grpcio unavailable")
    from ferrodac.net.agent import HubAgent
    monkeypatch.setattr(net, "_LOOP_CLOSE_GRACE_S", 0.3)
    ag = HubAgent("127.0.0.1:1", agent_id="t")       # port 1 → nothing listening
    ag.start()
    _wait_loop(ag)
    loop = ag._loop
    worker = ag._thread
    ag.stop()
    assert not worker.is_alive(), "stop() did not join the worker"
    # the worker returned, its loop is still open: a late completion delivered by
    # grpc's poller thread must not raise
    loop.call_soon_threadsafe(lambda: None)
    t = time.monotonic()
    while not loop.is_closed() and time.monotonic() - t < 5:
        time.sleep(0.02)
    assert loop.is_closed(), "retired worker loop never closed"
