"""Reading.status over the hub: the additive wire field Reading.code (= 6).

The contract's Status enum is OK/ERROR, so a remote viewer used to get status 1 for
every reading without a value. The sending app now puts its Reading.status in
``code``; the viewer restores it, so a remote 7-seg says "Underrange" too. An old
peer's message carries no code and still reads as a failed read (1), an old peer
ignores the field, and the hub forwards the Reading it received unchanged, so an
un-upgraded hub passes the code through (unknown fields survive its re-batching).
"""

import asyncio
import math

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb             # noqa: E402
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory  # noqa: E402

from ferrodac.core.reading import (STATUS_FAILED, STATUS_IDENT_ERROR, STATUS_INVALID,  # noqa: E402
                                   STATUS_NO_SENSOR, STATUS_OVERRANGE, STATUS_SENSOR_ERROR,
                                   STATUS_SENSOR_OFF, STATUS_UNDERRANGE, Reading, status_text)
from ferrodac.net import convert                                    # noqa: E402

CODES = [STATUS_FAILED, STATUS_INVALID, STATUS_UNDERRANGE, STATUS_OVERRANGE,
         STATUS_SENSOR_OFF, STATUS_SENSOR_ERROR, STATUS_NO_SENSOR, STATUS_IDENT_ERROR]


def _wire(m):
    """Through the wire: serialize and parse back (what gRPC does)."""
    return type(m).FromString(m.SerializeToString())


def _old_contract():
    """The contract as a peer that predates field 6 compiled it: Reading without
    ``code``, in a pool of its own."""
    fdp = descriptor_pb2.FileDescriptorProto()
    pb.DESCRIPTOR.CopyToProto(fdp)
    reading = next(m for m in fdp.message_type if m.name == "Reading")
    keep = [f for f in reading.field if f.name != "code"]
    del reading.field[:]
    reading.field.extend(keep)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(fdp)

    def cls(name):
        return message_factory.GetMessageClass(
            pool.FindMessageTypeByName(f"ferrodac_contract.v1.{name}"))
    return cls("Reading"), cls("ReadingBatch")


@pytest.mark.parametrize("code", CODES)
def test_the_status_survives_the_wire(code):
    m = _wire(convert.reading_to_proto(Reading("dev", "ch5", 1.0, float("nan"), code), "U"))
    assert m.status == pb.ERROR and m.code == code
    r = convert.reading_from_proto(m)
    assert r.status == code and math.isnan(r.value) and r.origin == "hub"
    if code == STATUS_UNDERRANGE:
        assert status_text(r.status) == "Underrange"


def test_an_ok_reading_carries_no_code():
    m = _wire(convert.reading_to_proto(Reading("dev", "ch1", 1.0, 2.5e-9), "U"))
    assert m.status == pb.OK and m.code == 0 and m.WhichOneof("payload") == "scalar"
    r = convert.reading_from_proto(m)
    assert r.status == 0 and r.value == 2.5e-9


def test_a_message_without_the_code_still_reads_as_a_failed_read():
    old_reading, _ = _old_contract()
    for st in (pb.ERROR, pb.STALE, pb.WARN):
        old = old_reading(device_uuid="U", source_id="ch5", t=1.0, status=st, scalar=0.0)
        m = pb.Reading.FromString(old.SerializeToString())
        assert m.code == 0                                   # absent → 0 (unspecified)
        assert convert.reading_from_proto(m).status == STATUS_FAILED
    assert convert.reading_from_proto(pb.Reading(status=pb.OK, scalar=1.0)).status == 0
    assert convert.reading_from_proto(pb.Reading(scalar=1.0)).status == 0  # UNSPECIFIED


def test_a_status_that_is_no_int32_goes_out_as_a_failed_read():
    m = convert.reading_to_proto(Reading("dev", "x", 1.0, float("nan"), 2**40), "U")
    assert m.status == pb.ERROR and m.code == STATUS_FAILED


def test_an_old_peer_ignores_the_code_and_passes_it_on_when_it_re_batches():
    # what an un-upgraded hub does: parse the agent's batch with the old contract,
    # build new batches of (some of) its Readings, serialize them to the viewers
    old_reading, old_batch = _old_contract()
    new = pb.ReadingBatch(readings=[
        convert.reading_to_proto(Reading("dev", "ch5", 1.0, float("nan"),
                                         STATUS_UNDERRANGE), "U"),
        convert.reading_to_proto(Reading("dev", "ch1", 1.0, 3.0), "U")])
    seen = old_batch.FromString(new.SerializeToString())
    assert "code" not in seen.readings[0].DESCRIPTOR.fields_by_name
    assert seen.readings[0].status == pb.ERROR and seen.readings[1].scalar == 3.0
    rebatched = old_batch(readings=[r for r in seen.readings if r.source_id == "ch5"])
    back = pb.ReadingBatch.FromString(rebatched.SerializeToString())
    assert back.readings[0].code == STATUS_UNDERRANGE
    assert convert.reading_from_proto(back.readings[0]).status == STATUS_UNDERRANGE
    assert old_reading.FromString(new.readings[0].SerializeToString()).status == pb.ERROR


def test_the_hub_forwards_the_code_from_ingest_to_every_subscriber():
    from hub.core import Hub, Subscriber
    from hub.service import IngestServicer

    async def run():
        hub = Hub()
        everyone, ch5 = Subscriber(None), Subscriber({("U", "ch5")})
        hub.add_subscriber(everyone)
        hub.add_subscriber(ch5)
        q: asyncio.Queue = asyncio.Queue()
        for msg in (pb.AgentMessage(hello=pb.Hello(agent_id="a@lab", contract_version=1)),
                    pb.AgentMessage(readings=pb.ReadingBatch(readings=[
                        convert.reading_to_proto(Reading("dev", "ch5", 1.0, float("nan"),
                                                         STATUS_SENSOR_OFF), "U"),
                        convert.reading_to_proto(Reading("dev", "ch1", 1.0, 3.0), "U")])),
                    None):
            q.put_nowait(msg)

        async def requests():
            while (msg := await q.get()) is not None:
                yield msg
        session = IngestServicer(hub).Session(requests(), None)
        async for _ in session:                    # the welcome; then the stream ends
            pass
        got = []
        for sub in (everyone, ch5):
            batch = _wire(sub.queue.get_nowait())
            got.append({r.source_id: convert.reading_from_proto(r).status
                        for r in batch.readings})
        return got

    everyone_got, ch5_got = asyncio.run(run())
    assert everyone_got == {"ch5": STATUS_SENSOR_OFF, "ch1": 0}
    assert ch5_got == {"ch5": STATUS_SENSOR_OFF}
