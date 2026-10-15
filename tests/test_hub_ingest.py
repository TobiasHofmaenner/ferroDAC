"""Ingest Session teardown is fenced to the session that owns a device's route.

An agent reconnect overlaps its dead session: the client notices a dead link
before the hub does, so the new session S2 re-announces device U1 while the old
session S1 is still open on the hub. When S1 finally ends, its teardown must not
retire U1 or drop S2's command route (the agent never re-announces an unchanged
descriptor, so the device would stay gone). The same fence applies to an explicit
retire message from the stale session. A session that is cancelled (the viewer
side of gRPC going away) must also leave no orphaned asyncio task behind.

The IngestServicer.Session generators are driven directly with queue-fed request
iterators (no gRPC server).
"""

import asyncio

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402
from hub.core import Hub                                     # noqa: E402
from hub.service import IngestServicer                       # noqa: E402

AGENT = "a@lab"


def _desc(uuid="U1"):
    return pb.DeviceDescriptor(uuid=uuid, instance_id="i-" + uuid, name="Gauge",
                               online=True)


class _Agent:
    """One fake agent's up-stream: messages are fed through a queue, None ends it."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()

    def send(self, msg) -> None:
        self.q.put_nowait(msg)

    def end(self) -> None:
        self.q.put_nowait(None)

    async def requests(self):
        while True:
            msg = await self.q.get()
            if msg is None:
                return
            yield msg


async def _until(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0)


async def _open(svc, hub, uuid="U1"):
    """Open a session that says hello and announces `uuid`; return the agent, the
    session generator and the session's out-queue (now the device's route)."""
    agent = _Agent()
    agent.send(pb.AgentMessage(hello=pb.Hello(agent_id=AGENT, contract_version=1)))
    agent.send(pb.AgentMessage(announce=_desc(uuid)))
    gen = svc.Session(agent.requests(), None)
    first = await gen.__anext__()
    assert first.WhichOneof("msg") == "welcome"
    await _until(lambda: hub._agent_conns.get(AGENT) is not None
                 and hub._agent_outq.get(uuid) is hub._agent_conns[AGENT])
    return agent, gen, hub._agent_outq[uuid]


async def _close(agent, gen):
    """End the agent's stream and run the session generator to completion."""
    agent.end()
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()


def _catalog(hub):
    return sorted(d.uuid for d in hub.snapshot())


def test_stale_session_teardown_keeps_live_owner():
    async def run():
        hub = Hub()
        svc = IngestServicer(hub)
        a1, s1, q1 = await _open(svc, hub)
        a2, s2, q2 = await _open(svc, hub)          # reconnect re-announces U1
        assert q2 is not q1 and hub._agent_outq["U1"] is q2

        await _close(a1, s1)                        # the stale session ends late
        assert _catalog(hub) == ["U1"]
        assert hub._agent_outq["U1"] is q2

        # the live owner's route still carries commands, and its Ack resolves them
        pending = asyncio.ensure_future(hub.send_command(pb.CommandRequest(
            device_uuid="U1", sink_id="setpoint", scalar=1.5)))
        down = await asyncio.wait_for(s2.__anext__(), 2.0)
        assert down.WhichOneof("msg") == "command"
        assert down.command.device_uuid == "U1" and down.command.scalar == 1.5
        a2.send(pb.AgentMessage(ack=pb.Ack(request_id=down.command.request_id,
                                           ok=True)))
        ack = await asyncio.wait_for(pending, 2.0)
        assert ack.ok

        await _close(a2, s2)                        # the owner's end does retire it
        assert _catalog(hub) == []
        assert "U1" not in hub._agent_outq

    asyncio.run(run())


def test_last_session_teardown_still_retires():
    async def run():
        hub = Hub()
        svc = IngestServicer(hub)
        a1, s1, _q1 = await _open(svc, hub)
        assert _catalog(hub) == ["U1"]
        await _close(a1, s1)
        assert _catalog(hub) == []
        assert "U1" not in hub._agent_outq

    asyncio.run(run())


def test_retire_from_non_owner_is_ignored():
    async def run():
        hub = Hub()
        svc = IngestServicer(hub)
        a1, s1, _q1 = await _open(svc, hub)
        a2, s2, q2 = await _open(svc, hub)          # S2 took U1 over

        a1.send(pb.AgentMessage(retire=pb.Retire(device_uuid="U1")))
        # the reader is sequential: once S1's next announce lands, the retire ran
        a1.send(pb.AgentMessage(announce=_desc("U9")))
        await _until(lambda: "U9" in hub._agent_outq)
        assert _catalog(hub) == ["U1", "U9"]
        assert hub._agent_outq["U1"] is q2

        # the owner's own retire still removes it
        a2.send(pb.AgentMessage(retire=pb.Retire(device_uuid="U1")))
        await _until(lambda: "U1" not in hub._agent_outq)
        assert _catalog(hub) == ["U9"]

        await _close(a1, s1)
        await _close(a2, s2)
        assert _catalog(hub) == []

    asyncio.run(run())


def test_session_teardown_leaves_no_pending_tasks():
    async def run():
        hub = Hub()
        svc = IngestServicer(hub)
        _a1, s1, _q1 = await _open(svc, hub)
        consumer = asyncio.ensure_future(s1.__anext__())   # parked on the down-queue
        for _ in range(5):
            await asyncio.sleep(0)
        consumer.cancel()                           # gRPC cancels the stream's task
        with pytest.raises(asyncio.CancelledError):
            await consumer
        for _ in range(5):
            await asyncio.sleep(0)
        left = asyncio.all_tasks() - {asyncio.current_task()}
        assert not left, [t.get_coro() for t in left]
        assert _catalog(hub) == []

    asyncio.run(run())


def test_hub_timeout_detail_is_honest_and_ttl_sent(monkeypatch):
    """The hub stamps its Ack timeout on every down-message as ttl_ms (the agent drops
    one it cannot start in time), and an unacknowledged request is reported as what it
    is: no Ack in time, NOT a failed write — it may still complete on the device."""
    import hub.core as core

    monkeypatch.setattr(core, "_ACK_TIMEOUT_S", 0.05)

    async def run():
        hub = Hub()
        outq: asyncio.Queue = asyncio.Queue(maxsize=64)  # an agent that never acks
        hub._agent_outq["U1"] = outq
        hub._agent_conns[AGENT] = outq
        hub.announce(_desc("U1"))

        acks = [
            await hub.send_command(pb.CommandRequest(device_uuid="U1", sink_id="sp",
                                                     scalar=1.0)),
            await hub.send_config(pb.ConfigureRequest(device_uuid="U1", rename="x")),
            await hub.add_device(pb.AddDeviceRequest(agent_id=AGENT,
                                                     instance_id="i-U2")),
            await hub.remove_device(pb.RemoveDeviceRequest(device_uuid="U1")),
        ]
        for ack in acks:
            assert not ack.ok
            assert "may still complete" in ack.detail, ack.detail
        downs = [outq.get_nowait() for _ in range(4)]
        assert [d.WhichOneof("msg") for d in downs] == \
            ["command", "configure", "add_device", "remove_device"]
        assert downs[0].command.ttl_ms == 50
        assert downs[1].configure.ttl_ms == 50
        assert downs[2].add_device.ttl_ms == 50
        assert downs[3].remove_device.ttl_ms == 50
        assert hub._pending_cmds == {}

    asyncio.run(run())
