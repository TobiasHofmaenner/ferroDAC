"""The hub agent runs remote commands in per-device lanes, and drops expired ones.

Regression for net-client-F4: the agent's Session reader awaited every Command /
Configure / AddDevice / RemoveDevice inline, so one slow device write blocked every
later message of the session, for every device. The hub gave up after 10 s ('agent
did not respond') while the agent still executed the queued writes late (both
commands reported failed, both executed at 11.5 s).

Pinned here:
 - one lane per device: a slow write on U1 does not hold up U2's command;
 - one device's commands still run in arrival order;
 - a message carries the hub's ttl_ms; one still queued when its time to live
   (minus the Ack's margin) is up is acked 'NOT applied' and never executed;
   ttl_ms = 0 (an older hub) means the agent's default;
 - the time left travels with the command into the device lane (resolution A4):
   the agent hands it to on_command / on_configure as ``ttl``, and the app's
   callbacks pass it to manager.write_sync / set_option_sync.
"""
import asyncio
import threading
import types

import pytest

pytest.importorskip("grpc")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac_contract.v1 import data_plane_pb2 as pb   # noqa: E402

import ferrodac.net.agent as agent_mod                   # noqa: E402
from ferrodac.net.agent import HubAgent                  # noqa: E402


def _cmd(rid, uuid="U1", value=1.0, ttl_ms=0):
    return pb.Command(request_id=rid, device_uuid=uuid, sink_id="sp", scalar=value,
                      ttl_ms=ttl_ms)


def _acks(sent) -> dict:
    """request_id -> Ack, from the messages the agent sent up."""
    return {m.ack.request_id: m.ack for m in sent if m.WhichOneof("msg") == "ack"}


async def _until(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def _agent(**kw):
    """A never-started agent with a fake clock and its up-stream captured."""
    now = [0.0]
    ag = HubAgent("127.0.0.1:1", agent_id="t", clock=lambda: now[0], **kw)
    sent = []
    ag._send = sent.append
    return ag, now, sent


def test_slow_write_does_not_block_other_devices(monkeypatch):
    """Driven through the real Session reader: U1's write blocks on device I/O, and
    U2's command (and a lifecycle message) still run and are acked meanwhile. When the
    session ends, its lanes are cancelled and forgotten."""
    down: asyncio.Queue = asyncio.Queue()

    class _Call:
        def __aiter__(self):
            return self

        async def __anext__(self):
            msg = await down.get()
            if msg is None:
                raise StopAsyncIteration
            return msg

    class _Stub:
        def __init__(self, _ch):
            pass

        def Session(self, _requests):                    # noqa: N802
            return _Call()

    async def _no_watch(*_a):
        await asyncio.Event().wait()

    monkeypatch.setattr(agent_mod.rpc, "IngestStub", _Stub)
    monkeypatch.setattr(agent_mod, "watch_connectivity", _no_watch)

    gate = threading.Event()
    ran = []

    def on_command(uuid, sink_id, value, **_kw):
        if uuid == "U1":
            gate.wait(5.0)                               # the slow device write
        ran.append(uuid)
        return True, ""

    ag = HubAgent("127.0.0.1:1", agent_id="t", on_command=on_command,
                  on_remove_device=lambda iid: (True, ""))
    sent = []
    ag._send = sent.append

    async def run():
        ag._stop = asyncio.Event()           # set up by the worker before any session
        session = asyncio.ensure_future(ag._run_session(None))
        try:
            down.put_nowait(pb.HubMessage(command=_cmd("r1", "U1")))
            down.put_nowait(pb.HubMessage(command=_cmd("r2", "U2")))
            down.put_nowait(pb.HubMessage(remove_device=pb.RemoveDevice(
                request_id="r3", instance_id="i-9")))
            await _until(lambda: {"r2", "r3"} <= set(_acks(sent)))
            assert _acks(sent)["r2"].ok and _acks(sent)["r3"].ok
            assert "r1" not in _acks(sent) and ran == ["U2"], "U1 should still block"

            down.put_nowait(None)                        # the session ends, U1 blocked
            await asyncio.wait_for(session, 2.0)
            assert ag._lanes == {} and ag._lane_tasks == {}
        finally:
            gate.set()
            down.put_nowait(None)
            await asyncio.wait_for(asyncio.shield(session), 2.0)
        await asyncio.sleep(0.05)
        assert "r1" not in _acks(sent), "a cancelled lane must not ack late"

    asyncio.run(run())


def test_expired_command_is_dropped_not_executed():
    gate = threading.Event()
    seen = []

    def on_command(uuid, sink_id, value, **_kw):
        seen.append(value)
        if value == 1.0:
            gate.wait(5.0)
        return True, ""

    ag, now, sent = _agent(on_command=on_command)

    async def run():
        try:
            ag._enqueue("U1", "command", _cmd("c1", value=1.0))
            ag._enqueue("U1", "command", _cmd("c2", value=2.0))
            await _until(lambda: seen == [1.0])          # c1 is running, c2 queued
            now[0] += 20                                 # c2 waits past its TTL
        finally:
            gate.set()
        await _until(lambda: {"c1", "c2"} <= set(_acks(sent)))
        assert _acks(sent)["c1"].ok
        c2 = _acks(sent)["c2"]
        assert not c2.ok and "NOT applied" in c2.detail, c2.detail
        assert seen == [1.0], "the expired command reached the device"
        await _until(lambda: not ag._lanes and not ag._lane_tasks)

    asyncio.run(run())


def test_same_device_commands_stay_ordered():
    gate = threading.Event()
    order = []

    def on_command(uuid, sink_id, value, **_kw):
        if value == 1.0:
            gate.wait(5.0)                               # let the others queue up
        order.append(value)
        return True, ""

    ag, _now, sent = _agent(on_command=on_command)

    async def run():
        try:
            for i in (1, 2, 3):
                ag._enqueue("U1", "command", _cmd(f"c{i}", value=float(i)))
            await asyncio.sleep(0.05)
        finally:
            gate.set()
        await _until(lambda: len(_acks(sent)) == 3)
        assert order == [1.0, 2.0, 3.0]
        assert [m.ack.request_id for m in sent] == ["c1", "c2", "c3"]

    asyncio.run(run())


def test_ttl_from_hub_is_honoured():
    """ttl_ms=2000 leaves 2 s - 1.5 s margin = 0.5 s to start; ttl_ms=0 (an older hub)
    falls back to the agent's 10 s default (8.5 s to start)."""
    gate = threading.Event()
    seen = []

    def on_command(uuid, sink_id, value, **_kw):
        seen.append(value)
        if value == 1.0:
            gate.wait(5.0)
        return True, ""

    ag, now, sent = _agent(on_command=on_command)

    async def blocked_then(after, advance):
        """Queue `after` behind a blocking command, let `advance` s of fake time pass
        once the blocker runs, release it and return `after`'s Ack."""
        gate.clear()
        n = len(seen)
        try:
            ag._enqueue("U1", "command", _cmd("b-" + after.request_id, value=1.0))
            ag._enqueue("U1", "command", after)
            await _until(lambda: len(seen) == n + 1)     # the blocker is running
            now[0] += advance
        finally:
            gate.set()
        await _until(lambda: after.request_id in _acks(sent))
        return _acks(sent)[after.request_id]

    async def run():
        ack = await blocked_then(_cmd("short-late", value=2.0, ttl_ms=2000), 0.6)
        assert not ack.ok and "NOT applied" in ack.detail
        ack = await blocked_then(_cmd("short-ok", value=2.0, ttl_ms=2000), 0.4)
        assert ack.ok
        ack = await blocked_then(_cmd("default-ok", value=2.0, ttl_ms=0), 8.0)
        assert ack.ok
        ack = await blocked_then(_cmd("default-late", value=2.0, ttl_ms=0), 9.0)
        assert not ack.ok and "NOT applied" in ack.detail
        assert seen.count(2.0) == 2, "an expired command reached the device"

    asyncio.run(run())


def test_remaining_ttl_reaches_the_device_lane():
    """Resolution A4: what is left of the TTL when a command / configure leaves the
    agent lane is handed to the callback as ``ttl`` (seconds), so the device lane
    can still refuse to start it late."""
    gate = threading.Event()
    got = []

    def on_command(uuid, sink_id, value, ttl=None):
        got.append(("command", value, ttl))
        if value == 1.0:
            gate.wait(5.0)
        return True, ""

    def on_configure(uuid, action, *args, ttl=None):
        got.append(("configure", action, ttl))
        return True, ""

    ag, now, sent = _agent(on_command=on_command, on_configure=on_configure)

    async def run():
        try:
            ag._enqueue("U1", "command", _cmd("c1", value=1.0, ttl_ms=10_000))
            ag._enqueue("U1", "command", _cmd("c2", value=2.0, ttl_ms=10_000))
            ag._enqueue("U1", "configure", pb.Configure(
                request_id="g1", device_uuid="U1", rate_hz=2.0, ttl_ms=6_000))
            await _until(lambda: len(got) == 1)
            now[0] += 3.0                                # c2 + g1 waited 3 s
        finally:
            gate.set()
        await _until(lambda: len(_acks(sent)) == 3)

    asyncio.run(run())
    assert got[0] == ("command", 1.0, pytest.approx(8.5))
    assert got[1] == ("command", 2.0, pytest.approx(5.5))
    assert got[2] == ("configure", "rate", pytest.approx(1.5))


def test_app_callbacks_pass_the_ttl_to_the_manager():
    """The app's agent callbacks thread ``ttl`` into the device lane's sync verbs."""
    from ferrodac.ui.hubclient import HubController

    calls = []

    def write_sync(*a, **k):
        calls.append(("write", a, k))
        return True, ""

    def set_option_sync(*a, **k):
        calls.append(("option", a, k))
        return True, ""

    host = types.SimpleNamespace(manager=types.SimpleNamespace(
        instance_for_uuid=lambda u: "i-" + u, write_sync=write_sync,
        set_option_sync=set_option_sync))
    assert HubController._on_agent_command(host, "U1", "sp", 3.0, ttl=4.5) == (True, "")
    assert HubController._on_agent_configure(host, "U1", "option", "mode", "fast",
                                             ttl=2.0) == (True, "")
    assert calls == [("write", ("i-U1", "sp", 3.0), {"ttl": 4.5}),
                     ("option", ("i-U1", "mode", "fast"), {"ttl": 2.0})]
