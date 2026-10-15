"""The agent's hub uplink (_Uplink) is bounded like the bus conflate lane.

Regression for the out-queue that grew without bound whenever HTTP/2 flow control
stalled the Session stream (209 MB in 8 s with raw camera frames): the bus lane
feeding the agent is conflate-bounded, but the agent's own unbounded asyncio.Queue
undid that bound. Pinned: live readings are oldest-dropped by a reading-count AND a
byte cap (the newest batch always survives), control messages (announce, retire,
ack, prompt) are never dropped and overtake queued readings, and closing the uplink
unblocks a waiting reader (flushing control messages, dropping queued readings).
"""
import asyncio
import logging

import pytest

pytest.importorskip("grpc")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac_contract.v1 import data_plane_pb2 as pb   # noqa: E402

from ferrodac.net.agent import _Uplink                   # noqa: E402


def _batch(seq: int, n: int = 100) -> "pb.AgentMessage":
    # t = sequence number: batch `seq` carries readings seq*n .. seq*n + n-1
    return pb.AgentMessage(readings=pb.ReadingBatch(readings=[
        pb.Reading(device_uuid="d", source_id="s", t=float(seq * n + i), scalar=1.0)
        for i in range(n)]))


def _ack(i: int) -> "pb.AgentMessage":
    return pb.AgentMessage(ack=pb.Ack(request_id=f"r{i}", ok=True))


def _frame(seq: int, size: int = 1 << 20) -> "pb.AgentMessage":
    r = pb.Reading(device_uuid="cam", source_id="frame", t=float(seq))
    r.frame.data = bytes(size)
    r.frame.encoding = "rgb888"
    return pb.AgentMessage(readings=pb.ReadingBatch(readings=[r]))


async def _drain(up: _Uplink) -> list:
    """Everything get() hands out until the uplink idles (get() would block); then
    close it and check the reader ends on None."""
    out = []
    while True:
        try:
            m = await asyncio.wait_for(up.get(), 0.05)
        except asyncio.TimeoutError:
            break
        assert m is not None, "get() returned None on an open uplink"
        out.append(m)
    up.put(None)
    assert await asyncio.wait_for(up.get(), 1.0) is None
    return out


def test_uplink_bounds_readings_and_keeps_control(caplog):
    up = _Uplink(max_readings=1000)
    with caplog.at_level(logging.INFO, logger="hub.agent"):
        for seq in range(50):                       # 50 batches x 100 readings
            up.put(_batch(seq))
            if seq % 5 == 4:                        # …interleaved with 10 acks
                up.put(_ack(seq // 5))
        msgs = asyncio.run(_drain(up))

    acks = [m.ack.request_id for m in msgs if m.WhichOneof("msg") == "ack"]
    assert acks == [f"r{i}" for i in range(10)], "a control message was lost/reordered"
    ts = [r.t for m in msgs if m.WhichOneof("msg") == "readings"
          for r in m.readings.readings]
    assert 0 < len(ts) <= 1000 + 100                # max_readings plus one batch
    assert ts == [float(t) for t in range(5000 - len(ts), 5000)], \
        "the retained readings are not the newest, in order"
    assert up.dropped == 5000 - len(ts)
    ours = [r for r in caplog.records if r.name == "hub.agent"]
    warns = [r for r in ours if r.levelname == "WARNING"]
    assert len(warns) == 1, "the drop warning must latch (once per episode)"
    infos = [r for r in ours if r.levelname == "INFO"]
    assert len(infos) == 1, "draining below half the caps logs the recovery once"


def test_uplink_byte_cap_drops_oldest_frames():
    mib = 1 << 20
    up = _Uplink(max_readings=50_000, max_bytes=4 * mib)
    for seq in range(20):                           # 20 x 1 MiB raw frames
        up.put(_frame(seq))
    msgs = asyncio.run(_drain(up))
    ts = [m.readings.readings[0].t for m in msgs]
    assert 1 <= len(ts) <= 5
    assert ts == [float(t) for t in range(20 - len(ts), 20)], "not the latest frames"
    assert up.dropped == 20 - len(ts)


def test_uplink_newest_batch_survives_alone():
    """A single batch bigger than both caps is still delivered (never starve)."""
    up = _Uplink(max_readings=10, max_bytes=1000)
    up.put(_batch(0))
    up.put(_batch(1))
    msgs = asyncio.run(_drain(up))
    assert [m.readings.readings[0].t for m in msgs] == [100.0]
    assert up.dropped == 100


def test_uplink_close_unblocks_get():
    async def scenario():
        up = _Uplink()
        reader = asyncio.ensure_future(up.get())
        await asyncio.sleep(0.01)
        assert not reader.done(), "get() must wait on an empty uplink"
        up.put(None)
        return await asyncio.wait_for(reader, timeout=2.0)

    assert asyncio.run(scenario()) is None


def test_uplink_close_flushes_control_and_drops_readings():
    """Closing (stop) still delivers queued control messages, then ends — it does
    not stream a stale readings backlog first."""
    up = _Uplink()
    up.put(_batch(0))
    up.put(_ack(0))
    up.put(None)

    async def scenario():
        return [await up.get(), await up.get(), await up.get()]

    first, second, third = asyncio.run(scenario())
    assert first.WhichOneof("msg") == "ack"
    assert second is None and third is None


def test_uplink_wakes_a_waiting_reader_on_put():
    async def scenario():
        up = _Uplink()
        reader = asyncio.ensure_future(up.get())
        await asyncio.sleep(0.01)
        up.put(_batch(0, n=1))
        return await asyncio.wait_for(reader, timeout=2.0)

    m = asyncio.run(scenario())
    assert m.WhichOneof("msg") == "readings"

