"""The hub finalizes the epochs agents sync to it (SY-3).

A PushChunk appends through ZarrStore.apply_chunk, which leaves the hub's epoch
dirty with no rollup pyramid, so every hub-served Query of it took the O(N) raw
path. The wire carries no "final" flag, so the hub schedules the rebuild itself:
StoreServicer notes every accepted push with the RollupScheduler
(server/hub/rollups.py), which finalizes an epoch once no push reached it for
idle_s, or once it grew by max(min_new, growth * rolled) rows since its last
rollup, so a long backfill is rebuilt a bounded number of times. On start it
seeds every dirty scalar epoch already on disk, which heals an existing hub.

The scheduler is driven by run_once() with an injected clock; its thread is
started only by serve(), never by build_server.
"""

import asyncio
import threading
import time

import numpy as np
import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402
from hub.rollups import RollupScheduler                      # noqa: E402
from hub.service import StoreServicer                        # noqa: E402

from ferrodac.store import ZarrStore                         # noqa: E402

KEY = "dev/g1"
BASE = 1_700_000_000.0


def _scalar(t):
    t = np.asarray(t, dtype="f8")
    return {"dtype": "scalar", "t": t, "v": np.sin(t)}


def _trace(t, m=8):
    t = np.asarray(t, dtype="f8")
    return {"dtype": "trace", "t": t, "x": np.arange(float(m)),
            "y": np.ones((len(t), m))}


def _epoch_attrs(store, key, epoch):
    """The epoch's attrs as on disk (a fresh group open, no cached handle)."""
    return store.root[ZarrStore._gname(key)][epoch].attrs.asdict()


def _counting(store, monkeypatch):
    calls = []
    real = store.finalize_rollups

    def finalize_rollups(uuid, epoch=None):
        calls.append((uuid, epoch))
        return real(uuid, epoch)

    monkeypatch.setattr(store, "finalize_rollups", finalize_rollups)
    return calls


class _AbortError(Exception):
    pass


class _Ctx:
    """A grpc.aio context stand-in whose abort raises (as the real one does)."""

    def __init__(self):
        self.code = None

    async def abort(self, code, detail=""):
        self.code = code
        raise _AbortError(detail)


# -- the store API the scheduler reads -------------------------------------------
def test_epoch_rollup_state(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    assert hub.epoch_rollup_state(KEY, "s1") is None          # no such source
    hub.apply_chunk(KEY, "s1", _scalar(BASE + np.arange(100.0)), expect_start=0)
    assert hub.epoch_rollup_state(KEY, "nope") is None        # no such epoch
    assert hub.epoch_rollup_state(KEY, "s1") == {
        "n": 100, "rolled_n": None, "dirty": True, "modality": "scalar"}
    hub.finalize_rollups(KEY, "s1")
    assert hub.epoch_rollup_state(KEY, "s1") == {
        "n": 100, "rolled_n": 100, "dirty": False, "modality": "scalar"}
    hub.apply_chunk("rga/spec", "t1", _trace(BASE + np.arange(3.0)), expect_start=0)
    st = hub.epoch_rollup_state("rga/spec", "t1")
    assert st["modality"] == "trace" and st["n"] == 3
    # a reopened store answers the same from disk
    assert ZarrStore(tmp_path / "hub").epoch_rollup_state(KEY, "s1") == {
        "n": 100, "rolled_n": 100, "dirty": False, "modality": "scalar"}


# -- the scheduler policy --------------------------------------------------------
def test_scheduler_finalizes_synced_epoch_after_idle(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    now = [0.0]
    sched = RollupScheduler(hub, clock=lambda: now[0])
    hub.apply_chunk(KEY, "s1", _scalar(BASE + np.arange(30_000) * 0.1), expect_start=0)
    sched.note_push(KEY, "s1")
    assert sched.run_once() == 0                     # 30k < min_new, not idle yet
    assert sched.pending() == {(KEY, "s1")}
    assert hub.epoch_rollup_state(KEY, "s1")["dirty"] is True
    now[0] = 10.0
    assert sched.run_once() == 0                     # 10 s < idle_s: a live tail
    now[0] = 20.0
    assert sched.run_once() == 1                     # idle: finalized
    st = hub.epoch_rollup_state(KEY, "s1")
    assert st["dirty"] is False and st["rolled_n"] == 30_000
    a = _epoch_attrs(hub, KEY, "s1")
    assert a["dirty"] is False and a["rolled_n"] == 30_000
    assert a["levels"] >= 1 and a["intervals"]
    assert sched.pending() == set()
    assert sched.run_once() == 0


def test_scheduler_amortizes_during_backfill(tmp_path, monkeypatch):
    hub = ZarrStore(tmp_path / "hub")
    calls = _counting(hub, monkeypatch)
    now = [0.0]
    sched = RollupScheduler(hub, clock=lambda: now[0])
    rows = 20_000
    for i in range(100):                             # the clock never advances
        t = BASE + (i * rows + np.arange(rows)) * 0.01
        hub.apply_chunk(KEY, "s1", _scalar(t), expect_start=i * rows)
        sched.note_push(KEY, "s1")
        sched.run_once()
    assert 1 <= len(calls) <= 15, len(calls)
    st = hub.epoch_rollup_state(KEY, "s1")
    assert st["n"] == 100 * rows
    assert st["n"] - st["rolled_n"] <= 0.2 * st["n"]   # the unrolled tail stays bounded
    assert sched.pending() == {(KEY, "s1")}            # still live: not idle yet
    now[0] = 20.0
    assert sched.run_once() == 1                       # the tail heals once idle
    assert hub.epoch_rollup_state(KEY, "s1")["dirty"] is False
    assert sched.pending() == set()


def test_scheduler_sweeps_dirty_epochs_on_start(tmp_path, monkeypatch):
    path = tmp_path / "hub"
    old = ZarrStore(path)                            # a hub from before SY-3
    old.apply_chunk("a/x", "s1", _scalar(BASE + np.arange(50.0)), expect_start=0)
    old.apply_chunk("b/y", "s2", _scalar(BASE + np.arange(70.0)), expect_start=0)
    old.apply_chunk("c/z", "s3", _scalar(BASE + np.arange(10.0)), expect_start=0)
    old.finalize_rollups("c/z", "s3")                # already clean
    old.apply_chunk("rga/spec", "t1", _trace(BASE + np.arange(4.0)), expect_start=0)
    trace0 = _epoch_attrs(old, "rga/spec", "t1")
    del old

    hub = ZarrStore(path)                            # the restarted hub
    calls = _counting(hub, monkeypatch)
    sched = RollupScheduler(hub, clock=lambda: 0.0)  # seeds count as idle at once
    sched._sweep()
    assert sched.pending() == {("a/x", "s1"), ("b/y", "s2")}
    assert sched.run_once() == 2
    assert sorted(calls) == [("a/x", "s1"), ("b/y", "s2")]
    for key, ep, n in (("a/x", "s1", 50), ("b/y", "s2", 70)):
        st = hub.epoch_rollup_state(key, ep)
        assert st["dirty"] is False and st["rolled_n"] == n, (key, st)
    assert _epoch_attrs(hub, "rga/spec", "t1") == trace0   # trace epoch untouched
    assert sched.pending() == set()


def test_scheduler_keeps_a_key_pushed_during_its_finalize(tmp_path, monkeypatch):
    """An idle key is dropped only when no push re-noted it meanwhile: a push that
    lands while its finalize runs keeps it pending for the next pass."""
    hub = ZarrStore(tmp_path / "hub")
    now = [0.0]
    sched = RollupScheduler(hub, clock=lambda: now[0])
    hub.apply_chunk(KEY, "s1", _scalar(BASE + np.arange(100.0)), expect_start=0)
    sched.note_push(KEY, "s1")
    real = hub.finalize_rollups

    def finalize_rollups(uuid, epoch=None):
        real(uuid, epoch)
        hub.apply_chunk(KEY, "s1", _scalar(BASE + 100.0 + np.arange(5.0)),
                        expect_start=100)
        sched.note_push(KEY, "s1")                   # at now = 20.0

    monkeypatch.setattr(hub, "finalize_rollups", finalize_rollups)
    now[0] = 20.0
    assert sched.run_once() == 1
    assert sched.pending() == {(KEY, "s1")}
    assert hub.epoch_rollup_state(KEY, "s1")["dirty"] is True
    monkeypatch.setattr(hub, "finalize_rollups", real)
    now[0] = 40.0
    assert sched.run_once() == 1
    assert sched.pending() == set()
    assert hub.epoch_rollup_state(KEY, "s1") == {
        "n": 105, "rolled_n": 105, "dirty": False, "modality": "scalar"}


def test_scheduler_failing_finalize_spares_the_other_epochs(tmp_path, monkeypatch,
                                                            caplog):
    hub = ZarrStore(tmp_path / "hub")
    for key in ("a/x", "b/y"):
        hub.apply_chunk(key, "s1", _scalar(BASE + np.arange(100.0)), expect_start=0)
    now = [0.0]
    sched = RollupScheduler(hub, clock=lambda: now[0])
    sched.note_push("a/x", "s1")
    sched.note_push("b/y", "s1")
    now[0] = 20.0                                    # both idle
    real = hub.finalize_rollups

    def finalize_rollups(uuid, epoch=None):
        if uuid == "a/x":
            raise OSError(5, "I/O error")
        return real(uuid, epoch)

    monkeypatch.setattr(hub, "finalize_rollups", finalize_rollups)
    with caplog.at_level("WARNING", logger="hub.rollups"):
        assert sched.run_once() == 1
    assert any("a/x/s1 failed" in r.getMessage() for r in caplog.records)
    assert hub.epoch_rollup_state("a/x", "s1")["dirty"] is True    # left dirty
    assert hub.epoch_rollup_state("b/y", "s1")["dirty"] is False
    assert sched.pending() == set()                  # not retried every pass


def test_scheduler_thread_sweeps_and_finalizes(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    hub.apply_chunk(KEY, "s1", _scalar(BASE + np.arange(100.0)), expect_start=0)
    sched = RollupScheduler(hub, interval=0.01)
    sched.start()
    try:
        deadline = time.monotonic() + 10.0
        while hub.epoch_rollup_state(KEY, "s1")["dirty"]:
            assert time.monotonic() < deadline, "the scheduler never finalized"
            time.sleep(0.01)
        assert any(t.name == "hub-rollup" for t in threading.enumerate())
    finally:
        sched.stop()
    assert all(t.name != "hub-rollup" for t in threading.enumerate())


# -- the hub wiring --------------------------------------------------------------
def test_pushchunk_notes_rollup(tmp_path):
    hub = ZarrStore(tmp_path / "hub")

    class _Fake:
        def __init__(self):
            self.calls = []

        def note_push(self, source, epoch):
            self.calls.append((source, epoch))

    fake = _Fake()
    svc = StoreServicer(hub, rollups=fake)
    t = BASE + np.arange(10.0)
    msg = pb.Chunk(source=KEY, epoch="s1", dtype="scalar", t=t.tolist(),
                   v=np.sin(t).tolist(), start=0)
    ack = asyncio.run(svc.PushChunk(msg, _Ctx()))
    assert ack.n == 10
    assert fake.calls == [(KEY, "s1")]
    with pytest.raises(_AbortError):                 # a refused push notes nothing
        asyncio.run(svc.PushChunk(msg, _Ctx()))
    assert fake.calls == [(KEY, "s1")]
    assert StoreServicer(hub).rollups is None        # the default: no scheduler


def test_build_server_wires_an_unstarted_scheduler(tmp_path):
    from hub.main import build_server

    async def build(store):
        server, hub = build_server(store=store)
        await server.stop(grace=0)
        return hub

    hub = asyncio.run(build(ZarrStore(tmp_path / "hub")))
    assert isinstance(hub.rollups, RollupScheduler)
    assert not hub.rollups.running                   # serve() starts it, not build
    assert asyncio.run(build(None)).rollups is None
