"""The hub link must survive failures without dying silently.

Regressions for the lab outage where the hub host rebooted and every client's
grpc.aio loop died permanently while the UI stayed green and the store sync
kept reporting "synced N samples" — so the agent LOOKED like it was streaming
but no viewer ever saw live data again until an app restart.

Three pinned behaviors:
 1. A CancelledError surfaced by the CALL (grpc.aio raises it when a dying
    stream is locally cancelled, e.g. the hub vanishing mid-write) must NOT end
    the reconnect loop — only stop() may.
 2. stop()/announce()/feed() must tolerate a dead worker (closed loop): a wedged
    agent must never abort HubController.disconnect()/reconnect with
    "Event loop is closed".
 3. Restart e2e: the hub goes away mid-stream and comes back → the agent
    reconnects and RE-ANNOUNCES, so viewers' catalogs self-heal.
"""
import asyncio
import socket
import threading
import time
import types

import pytest

grpc = pytest.importorskip("grpc")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core.reading import Reading           # noqa: E402
from ferrodac.net.agent import HubAgent             # noqa: E402


def _desc(uuid="fake-uuid-1", name="Fake Gauge"):
    # convert.descriptor_to_proto only reads attributes
    return types.SimpleNamespace(
        uuid=uuid, instance_id="fake-1", name=name, driver="fake",
        hardware_id="", firmware="",
        sources=[types.SimpleNamespace(id="ch1", name="ch1", unit="mbar",
                                       dtype="float")],
        sinks=[])


def test_session_loop_survives_a_cancelled_call(monkeypatch):
    """A CancelledError from the channel/call while stop() was NOT requested is a
    disconnect → the loop must retry, not silently end (the wedged-agent bug)."""
    import ferrodac.net.session as session_mod   # the reconnect FSM opens the channel

    attempts = {"n": 0}

    class CancelledChannel:
        def __init__(self, *a, **k):
            attempts["n"] += 1

        async def __aenter__(self):
            raise asyncio.CancelledError()      # what a dying call surfaces as

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(session_mod.grpc.aio, "insecure_channel", CancelledChannel)
    states = []
    ag = HubAgent("127.0.0.1:1", agent_id="t",
                  on_state=lambda c, d: states.append((c, d)))
    ag.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and attempts["n"] < 2:
            time.sleep(0.05)
        assert attempts["n"] >= 2, \
            f"loop died after the first CancelledError ({attempts['n']} attempt(s))"
        assert any("cancelled" in d for _, d in states)   # surfaced as a disconnect
    finally:
        ag.stop()
    assert not ag._thread, "stop() did not tear the worker down"


def test_agent_api_tolerates_a_dead_worker():
    """What a crashed/finished worker leaves behind is a CLOSED loop. The GUI
    thread's stop() (via disconnect→reconnect) and the engine thread's feed()
    must both shrug, not raise 'Event loop is closed'."""
    ag = HubAgent("127.0.0.1:1", agent_id="t")
    loop = asyncio.new_event_loop()
    loop.close()
    ag._loop = loop
    ag.announce(_desc())                                   # GUI-thread path
    ag.feed([Reading(device="fake-uuid-1", source="ch1",
                     t=time.time(), value=1.0)])           # engine-thread path
    ag.stop()                                              # disconnect path


@pytest.mark.integration
def test_agent_reannounces_after_hub_restart():
    """Hub dies mid-stream and comes back on the same port → the agent must
    reconnect and re-announce its devices (viewers' catalogs self-heal)."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc
    from hub.main import build_server

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    addr = f"127.0.0.1:{port}"

    agent = HubAgent(addr, agent_id="e2e-restart")
    feeding = threading.Event()
    feeding.set()

    def feeder():
        while feeding.is_set():
            agent.feed([Reading(device="fake-uuid-1", source="ch1",
                                t=time.time(), value=1.23)])
            time.sleep(0.1)

    async def has_device() -> bool:
        async with grpc.aio.insecure_channel(addr) as ch:
            cat = await rpc.ViewerStub(ch).GetCatalog(pb.CatalogRequest())
            return any(d.name == "Fake Gauge" and d.online for d in cat.devices)

    async def wait_for_device(timeout: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                if await has_device():
                    return True
            except Exception:
                pass                                # hub (re)starting
            await asyncio.sleep(0.25)
        return False

    async def scenario() -> tuple:
        server1, _ = build_server()
        server1.add_insecure_port(addr)
        await server1.start()

        agent.start()
        agent.announce(_desc())
        threading.Thread(target=feeder, daemon=True).start()
        before = await wait_for_device(10)

        await server1.stop(grace=None)              # hub vanishes mid-stream
        await asyncio.sleep(1.0)                    # agent is now in its retry loop

        server2, _ = build_server()
        server2.add_insecure_port(addr)
        await server2.start()
        after = await wait_for_device(15)           # reconnect + re-announce
        await server2.stop(grace=None)
        return before, after

    try:
        before, after = asyncio.run(scenario())
    finally:
        feeding.clear()
        agent.stop()
    assert before, "device never appeared in the catalog on first connect"
    assert after, "agent did not re-announce after the hub restart"


def test_outgen_replays_the_open_prompt_mirror():
    """§7.3 reconnect: every (re)connected session must RE-PUBLISH the agent's
    still-open prompts (the hub closes them when a session drops, leaving viewers
    blind after a blip/restart) — and must NOT resurrect one closed while offline."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb

    ag = HubAgent("127.0.0.1:1", agent_id="t")           # never started: offline
    ag.publish_prompt(pb.WirePrompt(id="p-1", device_uuid="d", question="A?"))
    ag.publish_prompt(pb.WirePrompt(id="p-2", device_uuid="d", question="B?"))
    ag.close_prompt("p-2", by="device")                  # resolved while offline

    async def session_opening():
        # what _run_session does before draining the queue
        ag._stop = asyncio.Event()
        ag._outq = asyncio.Queue()
        ag._outq.put_nowait(None)                        # end the generator after the replay
        return [m async for m in ag._outgen()]

    msgs = asyncio.run(session_opening())
    assert msgs[0].WhichOneof("msg") == "hello"
    opened = [m.prompt.opened.id for m in msgs
              if m.WhichOneof("msg") == "prompt" and m.prompt.WhichOneof("ev") == "opened"]
    assert opened == ["p-1"], f"mirror replay wrong: {opened}"



def test_outgen_drains_an_uplink():
    """The out generator drains the bounded _Uplink exactly like the old queue: the
    hello + prompt replay first, then the queued messages (control overtakes
    readings), and it ends on the uplink's close (None)."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb

    from ferrodac.net.agent import _Uplink

    ag = HubAgent("127.0.0.1:1", agent_id="t")           # never started: offline
    ag.publish_prompt(pb.WirePrompt(id="p-1", device_uuid="d", question="A?"))
    readings = pb.AgentMessage(readings=pb.ReadingBatch(readings=[
        pb.Reading(device_uuid="d", source_id="s", t=1.0, scalar=2.0)]))
    ack = pb.AgentMessage(ack=pb.Ack(request_id="r1", ok=True))

    async def session():
        ag._stop = asyncio.Event()
        ag._outq = _Uplink()
        ag._outq.put(readings)
        ag._outq.put(ack)
        out = []
        async for m in ag._outgen():
            out.append(m)
            if m.WhichOneof("msg") == "readings":        # the backlog is drained…
                ag._outq.put(None)                       # …close: the generator ends
        return out

    msgs = asyncio.run(session())
    kinds = [m.WhichOneof("msg") for m in msgs]
    assert kinds == ["hello", "prompt", "ack", "readings"], kinds
    assert msgs[1].prompt.opened.id == "p-1"
    assert msgs[2] == ack and msgs[3] == readings


def test_agent_uplink_drops_oldest_readings_under_backlog():
    """A stalled Session stream (HTTP/2 flow control) must not grow the agent's
    out-queue without bound (209 MB in 8 s with raw frames): past the default cap
    (50k readings) the OLDEST live readings are dropped, control messages are never
    dropped (they overtake the readings), and stop() still ends the generator."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb

    ag = HubAgent("127.0.0.1:1", agent_id="t")           # never started: drive the hooks
    ag._on_loop_created(None)                            # what the worker thread does
    big = pb.AgentMessage(readings=pb.ReadingBatch(readings=[
        pb.Reading(device_uuid="d", source_id="s", t=float(i), scalar=1.0)
        for i in range(1000)]))
    for _ in range(60):                                  # 60k readings queued
        ag._safe_put(big)
    ag._safe_put(pb.AgentMessage(ack=pb.Ack(request_id="r1", ok=True)))

    async def drain():
        out = []
        while True:                                      # until get() would block
            try:
                out.append(await asyncio.wait_for(ag._outq.get(), 0.05))
            except asyncio.TimeoutError:
                break
        ag._do_stop()                                    # closes the uplink…
        assert await asyncio.wait_for(ag._outq.get(), 1.0) is None   # …→ gen ends
        return out

    msgs = asyncio.run(drain())
    assert msgs[0].WhichOneof("msg") == "ack", "the ack queued behind 60k readings"
    n = sum(len(m.readings.readings) for m in msgs if m.WhichOneof("msg") == "readings")
    assert n <= 50_000, f"uplink unbounded: {n} readings retained"
    assert n + ag._outq.dropped == 60_000

def test_promptwatch_respond_reports_the_ack():
    """§7.3 answer relay: the viewer must HEAR what became of its answer — a delivered
    Ack, an authoritative hub rejection (ok=False: prompt gone), or NO Ack at all
    (None: channel down / transport failure) — never a silent void (the old behavior
    swallowed everything and the card just vanished)."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb

    from ferrodac.net.prompts import HubPromptWatch

    results = []
    w = HubPromptWatch("127.0.0.1:1")

    # not started (no loop): the caller hears the failure immediately
    w.respond("p-1", True, on_result=lambda ok, d: results.append((ok, d)))
    assert results == [(None, "prompt channel not running")]

    class _Stub:
        def __init__(self, ack=None, boom=None):
            self.ack, self.boom = ack, boom

        async def RespondPrompt(self, req):              # noqa: N802
            if self.boom is not None:
                raise self.boom
            return self.ack

    def roundtrip(stub):
        w._stub = stub
        req = pb.RespondPromptRequest(id="p", boolean=True)
        asyncio.run(w._respond(req, lambda ok, d: results.append((ok, d))))
        return results[-1]

    assert roundtrip(_Stub(ack=pb.Ack(ok=True))) == (True, "")
    assert roundtrip(_Stub(ack=pb.Ack(ok=False, detail="no such open prompt"))) == \
        (False, "no such open prompt")
    ok, detail = roundtrip(_Stub(boom=RuntimeError("hub unreachable")))
    assert ok is None and "unreachable" in detail
    # between sessions (stub gone): also a no-Ack, not silence
    assert roundtrip(None) == (None, "prompt channel disconnected")
    # and a broken observer must never propagate out of the relay
    w._stub = _Stub(ack=pb.Ack(ok=True))
    asyncio.run(w._respond(pb.RespondPromptRequest(id="p", boolean=True),
                           lambda ok, d: 1 / 0))


def test_set_devices_dedups_unchanged_announces():
    """set_devices re-announces only NEW or CHANGED descriptors. Re-pushing an
    identical catalog (what active_changed does on every tick — a single device's
    flapping sink readback fired it ~every 2 s) must produce ZERO announce traffic,
    else every viewer rebuilds its whole device/source list (the flashing bug)."""
    ag = HubAgent("127.0.0.1:1", agent_id="t")           # never started: offline
    sent = []
    ag._send = lambda msg: sent.append(msg)

    def announces():
        return [m for m in sent if m.WhichOneof("msg") == "announce"]

    ag.set_devices([_desc(uuid="u1"), _desc(uuid="u2", name="B")])
    assert len(announces()) == 2                         # first time → both announced
    sent.clear()

    ag.set_devices([_desc(uuid="u1"), _desc(uuid="u2", name="B")])
    assert announces() == []                             # identical → nothing re-sent

    sent.clear()
    ag.set_devices([_desc(uuid="u1"), _desc(uuid="u2", name="B-renamed")])
    a = announces()
    assert len(a) == 1 and a[0].announce.uuid == "u2"    # only the CHANGED one


def test_set_devices_skips_unconvertible_descriptor(monkeypatch, caplog):
    """One descriptor convert.descriptor_to_proto cannot serialize (a malformed sink
    schema) must not stop the announce for every other device: it is logged and
    skipped, and if it had been announced before, the reconcile retires it."""
    from ferrodac.net import convert
    real = convert.descriptor_to_proto

    def flaky(d, *a, **kw):
        if d.uuid == "bad":
            raise AttributeError("'str' object has no attribute 'unit'")
        return real(d, *a, **kw)

    ag = HubAgent("127.0.0.1:1", agent_id="t")           # never started: offline
    sent = []
    ag._send = lambda msg: sent.append(msg)

    def of(kind):
        return [m for m in sent if m.WhichOneof("msg") == kind]

    ag.set_devices([_desc(uuid="u1"), _desc(uuid="bad")],
                   available=[_desc(uuid="u2", name="Avail")])
    avail = convert.available_uuid("t", "fake-1")
    assert {m.announce.uuid for m in of("announce")} == {"u1", "bad", avail}
    sent.clear()

    monkeypatch.setattr(convert, "descriptor_to_proto", flaky)
    ag.set_devices([_desc(uuid="u1"), _desc(uuid="bad"), _desc(uuid="u3", name="C")],
                   available=[_desc(uuid="u2", name="Avail")])
    assert [m.announce.uuid for m in of("announce")] == ["u3"]   # others still go out
    assert [m.retire.device_uuid for m in of("retire")] == ["bad"]   # now unconvertible
    with ag._lock:
        assert set(ag._devices) == {"u1", "u3", avail}
    errs = [r for r in caplog.records if r.name == "hub.agent" and r.levelname == "ERROR"]
    assert len(errs) == 1                                 # logged once…
    ag.set_devices([_desc(uuid="u1"), _desc(uuid="bad"), _desc(uuid="u3", name="C")])
    errs = [r for r in caplog.records if r.name == "hub.agent" and r.levelname == "ERROR"]
    assert len(errs) == 1                                 # …per episode, not per call


# -- docs relay across a reconnect (HY-11) -----------------------------------
#
# HubDocSync's out-queue used to be ONE queue for the client's whole life. After a
# reconnect the dead session's request generator was still parked on it, so it
# took the first message meant for the new session (lost) and could take stop()'s
# sentinel too. Each session now owns a fresh queue its generator is pinned to.

_DOC = "p1::a.md"


def _free_addr() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"127.0.0.1:{port}"


async def _until(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return bool(pred())


def _across_hub_restart(tmp_path, after):
    """Alice and Bob share a doc room on an in-process hub; the hub is restarted on
    the same port; once both have reconnected and re-joined the room on the new
    hub, ``await after(alice, bob, bob_updates)`` runs and its result is returned.
    Both clients and the hub are torn down afterwards."""
    import base64

    from ferrodac.net.docs import HubDocSync
    from hub.core import Hub
    from hub.main import build_server

    addr = _free_addr()
    (tmp_path / "p1" / "docs").mkdir(parents=True)
    (tmp_path / "p1" / "docs" / "a.md").write_text("x", encoding="utf-8")
    a_states, b_states, a_seeds, b_seeds, b_updates = [], [], [], [], []
    a = HubDocSync(addr, agent_id="alice",
                   on_seed=lambda d, s, t: a_seeds.append(s),
                   on_state=lambda c, d: a_states.append(c))
    b = HubDocSync(addr, agent_id="bob",
                   on_seed=lambda d, s, t: b_seeds.append(s),
                   on_update=lambda d, u: b_updates.append(base64.b64decode(u)),
                   on_state=lambda c, d: b_states.append(c))

    async def serve():
        hub = Hub(projects_dir=str(tmp_path))
        srv, _ = build_server(hub=hub)
        srv.add_insecure_port(addr)
        await srv.start()
        return srv, hub

    async def scenario():
        srv, _ = await serve()
        srv2 = None
        try:
            a.start()
            b.start()
            a.join(_DOC, actor="alice")
            assert await _until(lambda: a_seeds, 10), "alice never got a DocSeed"
            b.join(_DOC, actor="bob")
            assert await _until(lambda: b_seeds, 10), "bob never got a DocSeed"
            a.send_update(_DOC, base64.b64encode(b"PRE").decode())
            assert await _until(lambda: b"PRE" in b_updates, 5), \
                "no fan-out before the restart"

            await srv.stop(grace=None)                  # the hub goes away …
            assert await _until(lambda: False in a_states and False in b_states, 10), \
                "the clients never noticed the hub going away"
            n_a, n_b = a_states.count(True), len(b_seeds)
            srv2, hub2 = await serve()                  # … and comes back, same port

            def rejoined():
                room = hub2._rooms.get(_DOC)
                return (room is not None and len(room.members) == 2
                        and a_states.count(True) > n_a and len(b_seeds) > n_b)
            assert await _until(rejoined, 15), "the clients did not re-join the room"
            await asyncio.sleep(0.3)                    # let bob's replay land
            return await after(a, b, b_updates)
        finally:
            await asyncio.to_thread(a.stop)
            await asyncio.to_thread(b.stop)
            if srv2 is not None:
                await srv2.stop(grace=None)

    return asyncio.run(scenario())


@pytest.mark.integration
def test_docsync_first_update_after_hub_restart_is_delivered(tmp_path):
    """The FIRST update after a reconnect must reach the peer: the dead session's
    generator, still parked on a shared out-queue, used to swallow it (bob got
    only POST1 and POST2)."""
    import base64

    async def after(a, b, b_updates):
        for i in range(3):
            a.send_update(_DOC, base64.b64encode(f"POST{i}".encode()).decode())

        def posts():
            return [u for u in b_updates if u.startswith(b"POST")]
        await _until(lambda: len(posts()) >= 3, 5)
        return posts()

    got = _across_hub_restart(tmp_path, after)
    assert got == [b"POST0", b"POST1", b"POST2"], f"bob received {got}"


@pytest.mark.integration
def test_docsync_stop_after_reconnect_is_prompt(tmp_path):
    """stop() after a reconnect ends the LIVE session at once: its sentinel goes to
    the live session's own queue, not to the dead session's parked generator."""
    async def after(a, b, b_updates):
        worker = a._thread
        t = time.monotonic()
        await asyncio.to_thread(a.stop)
        elapsed = time.monotonic() - t
        alive = worker.is_alive()
        worker.join(timeout=10)                     # don't leak it into later tests
        return elapsed, alive

    elapsed, alive = _across_hub_restart(tmp_path, after)
    assert elapsed < 1.0, f"stop() after a reconnect took {elapsed:.2f} s"
    assert not alive, "stop() returned with the worker thread still running"


def test_docsync_stop_against_silent_hub_is_prompt():
    """A hub that accepts TCP but never speaks HTTP/2 leaves the Docs session call
    blocked: stop() must still return at once with the worker gone."""
    from ferrodac.net.docs import HubDocSync

    in_session = threading.Event()

    class DocSync(HubDocSync):
        async def _run_session(self, ch):
            in_session.set()
            await super()._run_session(ch)

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(16)                                    # TCP handshake, then silence
    try:
        c = DocSync("127.0.0.1:%d" % s.getsockname()[1], agent_id="t")
        c.start()
        worker = c._thread
        assert in_session.wait(5), "session never started"
        c.join(_DOC, actor="t")
        time.sleep(0.3)                             # …blocked on the silent hub
        t = time.monotonic()
        c.stop()
        elapsed = time.monotonic() - t
        alive = worker.is_alive()
        worker.join(timeout=30)
    finally:
        s.close()
    assert elapsed < 1.0, f"stop() took {elapsed:.2f} s against a silent hub"
    assert not alive, "stop() returned with the worker thread still running"
