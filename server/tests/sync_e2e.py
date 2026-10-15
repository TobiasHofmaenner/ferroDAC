"""Store-and-forward sync + read tier over REAL gRPC (DESIGN §12.1).

An agent syncs a local Zarr store to the hub's Zarr store over the Store service
(GetSyncState + PushChunk), and the hub is then read back as a resolver tier
(ListSources / GetCoverage / Query / ReadRaw). Verifies cold backfill mirrors
exactly, live tails upload incrementally, the hub refuses a stale offset
(ABORTED) and an offset-less replay (INVALID_ARGUMENT) without appending, the
hub's RollupScheduler finalizes a synced epoch once it is idle, the read RPCs
return the data, and a paged bulk read (small pages, so the hub refuses and the
client splits) equals the hub store's own read.

Run (from server/):  PYTHONPATH=..:.:gen python tests/sync_e2e.py
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time

os.environ.setdefault("GRPC_VERBOSITY", "NONE")

import grpc
import numpy as np

from ferrodac_contract.v1 import data_plane_pb2 as pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

from hub.main import build_server
from ferrodac.store import ChunkRejected, OffsetMismatch, ZarrStore, SyncEngine
from ferrodac.net.sync import GrpcSyncTransport

BASE = 1_000_000.0


def _make_local(path):
    st = ZarrStore(path)
    st.add_source("dev/g1")
    t = BASE + np.arange(400) * 0.1
    st.append("dev/g1", t, t - BASE, epoch="s1")           # value == seconds-from-base
    ax = np.linspace(1, 50, 64)
    st.add_source("rga/spec", dtype="trace")
    for i in range(12):
        st.append_trace("rga/spec", BASE + i, ax, np.exp(-((ax - 18) ** 2)), epoch="t1")
    return st


async def main() -> int:
    d = tempfile.mkdtemp()
    hub_store = ZarrStore(os.path.join(d, "hub.zarr"))
    server, _hub = build_server(store=hub_store)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    addr = f"127.0.0.1:{port}"

    local = _make_local(os.path.join(d, "local.zarr"))
    channel = grpc.insecure_channel(addr)
    engine = SyncEngine(local, GrpcSyncTransport(channel), chunk=100)

    # 1) cold connect → backfill everything over gRPC; hub mirrors local exactly
    n = await asyncio.to_thread(engine.sync_once)
    assert hub_store.epoch_lengths() == local.epoch_lengths(), \
        (hub_store.epoch_lengths(), local.epoch_lengths())
    lt, lv = local.read_raw("dev/g1", BASE, BASE + 100)
    ht, hv = hub_store.read_raw("dev/g1", BASE, BASE + 100)
    assert np.allclose(lt, ht) and np.allclose(lv, hv, equal_nan=True)
    print(f"✓ cold sync over gRPC: {n} samples; hub mirrors local (scalars + traces)")

    # 2) live tail: append locally, re-sync → only the new samples go up
    local.append("dev/g1", BASE + 40 + np.arange(200) * 0.1, np.zeros(200), epoch="s1")
    n = await asyncio.to_thread(engine.sync_once)
    assert n == 200 and hub_store.epoch_lengths()[("dev/g1", "s1")] == 600
    print(f"✓ live tail over gRPC: uploaded {n}; idempotent otherwise")

    # 2b) the hub appends a push only at its committed n: a raw Chunk claiming
    #     start=0 for the held epoch is ABORTED, an offset-less (legacy) replay of a
    #     held range is INVALID_ARGUMENT, and neither appends anything.
    stub = rpc.StoreStub(channel)
    held = local.read_epoch("dev/g1", "s1", 0, 100)
    raw = dict(source="dev/g1", epoch="s1", dtype="scalar",
               t=held["t"].tolist(), v=held["v"].tolist())
    for msg, want in ((pb.Chunk(start=0, **raw), grpc.StatusCode.ABORTED),
                      (pb.Chunk(**raw), grpc.StatusCode.INVALID_ARGUMENT)):
        try:
            await asyncio.to_thread(stub.PushChunk, msg, timeout=10)
        except grpc.RpcError as exc:
            assert exc.code() == want, (exc.code(), want, exc.details())
        else:
            raise AssertionError(f"hub accepted a replay (wanted {want})")
    tx = GrpcSyncTransport(channel)
    try:
        await asyncio.to_thread(tx.push, "dev/g1", "s1", held, start=0)
        raise AssertionError("transport did not raise OffsetMismatch")
    except OffsetMismatch as exc:
        assert exc.have == 600 and exc.start == 0, (exc.have, exc.start)
    try:
        await asyncio.to_thread(tx.push, "dev/g1", "s1", held)
        raise AssertionError("transport did not raise ChunkRejected")
    except ChunkRejected as exc:
        assert not isinstance(exc, OffsetMismatch), exc
    n = await asyncio.to_thread(engine.sync_once)
    assert n == 0 and hub_store.epoch_lengths() == local.epoch_lengths(), \
        (n, hub_store.epoch_lengths(), local.epoch_lengths())
    print("✓ stale offset → ABORTED, legacy replay → INVALID_ARGUMENT; nothing "
          "appended, next sync sends 0")

    # 2c) the hub finalizes what it was synced: the wire carries no final flag, so
    #     the hub's own RollupScheduler (built, not started, by build_server) gives
    #     an idle synced epoch its rollup pyramid. The trace epoch has none.
    st = hub_store.epoch_rollup_state("dev/g1", "s1")
    assert st["dirty"] is True and st["n"] == 600, st
    _hub.rollups.clock = lambda: time.monotonic() + 3600.0  # everything is idle
    done = await asyncio.to_thread(_hub.rollups.run_once)
    st = hub_store.epoch_rollup_state("dev/g1", "s1")
    assert done == 1 and st["dirty"] is False and st["rolled_n"] == 600, (done, st)
    assert _hub.rollups.pending() == set(), _hub.rollups.pending()
    print("✓ hub finalizes after sync: dev/g1/s1 rolled up (dirty False)")

    # 3) READ TIER: read the hub back via the Store service (as a resolver tier)
    srcs = await asyncio.to_thread(lambda: stub.ListSources(pb.SourcesRequest()))
    keys = {s.key for s in srcs.sources}
    assert {"dev/g1", "rga/spec"} <= keys, keys
    cov = await asyncio.to_thread(
        lambda: stub.GetCoverage(pb.CoverageRequest(source="dev/g1")))
    assert cov.intervals and cov.intervals[0].t0 <= BASE + 1
    raw = await asyncio.to_thread(
        lambda: stub.ReadRaw(pb.RawRequest(source="dev/g1", t0=BASE, t1=BASE + 5)))
    assert len(raw.t) > 0 and abs(raw.v[0]) < 1e-6        # value≈seconds-from-base≈0
    qy = await asyncio.to_thread(
        lambda: stub.Query(pb.QueryRequest(source="dev/g1", t0=BASE, t1=BASE + 60,
                                           max_points=200)))
    assert len(qy.x) > 0
    print(f"✓ read tier over gRPC: ListSources={len(keys)}, coverage, "
          f"ReadRaw={len(raw.t)} pts, Query={len(qy.x)} pts")

    # 3b) PAGED bulk read: pages of 100 values, so the hub refuses the window with
    #     its count and the client splits it; the stitched result equals the hub
    #     store's own read, scalars and trace blocks alike.
    from ferrodac.net.readtier import HubReadTier
    paged = HubReadTier(channel, page_values=100)
    bt, bv = await asyncio.to_thread(paged.read_raw_bulk, "dev/g1", BASE, BASE + 100)
    ht, hv = hub_store.read_raw("dev/g1", BASE, BASE + 100)
    assert len(ht) == 600 and np.array_equal(bt, ht) and np.array_equal(bv, hv), \
        (len(bt), len(ht))
    refused = await asyncio.to_thread(lambda: stub.ReadRaw(pb.RawRequest(
        source="dev/g1", t0=BASE, t1=BASE + 100, max_values=100)))
    assert len(refused.t) == 0 and refused.total_values == 600, refused.total_values
    tb = await asyncio.to_thread(paged.read_raw_trace_bulk, "rga/spec", BASE, BASE + 100)
    want = hub_store.read_raw_trace("rga/spec", BASE, BASE + 100)
    assert len(tb) == len(want) == 1, (len(tb), len(want))
    assert all(np.array_equal(a, b) for a, b in zip(tb[0], want[0], strict=True))
    print(f"✓ paged bulk read over gRPC: {len(bt)} samples + {len(tb[0][0])} scans "
          f"in pages of 100 values, equal to the hub store's read")

    # 4) HUB AS A RESOLVER TIER: a client with EMPTY local tiers reads the hub's
    #    history through the resolver (the wiped-local-store / viewer scenario).
    from ferrodac.store import RamTier, Resolver, ZarrStore as _ZS
    from ferrodac.core.history import HistoryBuffer
    from ferrodac.net.readtier import HubReadTier
    empty = _ZS(os.path.join(d, "client.zarr"))
    resolver = Resolver([RamTier(HistoryBuffer()), empty])
    assert resolver.coverage("dev/g1") == []                  # nothing locally
    resolver.set_remote(HubReadTier(channel))
    rcov = await asyncio.to_thread(lambda: resolver.coverage("dev/g1"))
    rx, _ = await asyncio.to_thread(
        lambda: resolver.query("dev/g1", BASE, BASE + 60, max_points=200))
    assert rcov and len(rx) > 0, (rcov, len(rx))
    # full-res TRACE read-back over the wire (the waterfall/replay path)
    resolver.set_remote(HubReadTier(channel))
    tblocks = await asyncio.to_thread(
        lambda: resolver.read_raw_trace("rga/spec", BASE, BASE + 100))
    nscan = sum(len(t) for t, _Y, _x in tblocks)
    assert tblocks and nscan == 12 and tblocks[0][1].shape[1] == 64, (nscan, tblocks[0][1].shape)
    dtv = await asyncio.to_thread(lambda: resolver.source_dtype("rga/spec"))
    assert dtv == "trace", dtv
    print(f"✓ hub TRACE read tier: ReadRawTrace → {nscan} full-res scans "
          f"(m={tblocks[0][1].shape[1]} bins), dtype classified")
    resolver.clear_remote()
    assert resolver.coverage("dev/g1") == []                  # detaches cleanly
    print(f"✓ hub as resolver tier: empty local → reads hub history "
          f"(coverage={len(rcov)}, query={len(rx)} pts), detaches clean")

    channel.close()
    await server.stop(grace=0)
    print("\nSYNC E2E PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
