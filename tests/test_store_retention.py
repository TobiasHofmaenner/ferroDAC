"""Store retention (roadmap v1 item 2): per-source usage and epoch spans, safe
epoch deletion, the prune plan that spares recorded spans and live epochs, and
the writer's free-space floor with its hysteresis. Qt-free.
"""

import logging
import math
import os
from types import SimpleNamespace

import numpy as np
import pytest

from faults import FakeClock
from ferrodac.core.reading import Reading
from ferrodac.store import StoreWriter, ZarrStore, retention
from ferrodac.store.retention import EpochSpan, fmt_bytes, prunable

KEY = "sim:gauge:A/p"            # ':' and '/' → exercises the percent-encoded group name
T0 = 1_700_000_000.0


def _epoch(store, key, epoch, t0, n=200, step=1.0):
    t = t0 + np.arange(n) * step
    store.append(key, t, np.linspace(1.0, 2.0, n), epoch=epoch)
    return float(t[0]), float(t[-1])


@pytest.fixture
def store(tmp_path):
    st = ZarrStore(str(tmp_path / "store.zarr"))
    st.add_source(KEY, name="Pressure", unit="mbar")
    return st


# -- the plan ---------------------------------------------------------------------- #

def _spans():
    return [EpochSpan("e3", 400, 500, 100, 30), EpochSpan("e1", 0, 100, 100, 10),
            EpochSpan("e2", 200, 300, 100, 20)]


def test_prunable_takes_the_old_oldest_first_and_spares_the_young():
    out = prunable(_spans(), cutoff=450)
    assert [s.epoch for s in out] == ["e1", "e2"]       # e3 ends after the cutoff
    assert prunable(_spans(), cutoff=50) == []           # nothing ended before 50
    assert [s.epoch for s in prunable(_spans(), cutoff=math.inf)] == ["e1", "e2", "e3"]


def test_prunable_spares_a_recorded_span_even_at_a_shared_instant():
    assert [s.epoch for s in prunable(_spans(), 1000, protected=[(250, 260)])] == ["e1", "e3"]
    assert [s.epoch for s in prunable(_spans(), 1000, protected=[(100, 150)])] == ["e2", "e3"]
    assert [s.epoch for s in prunable(_spans(), 1000, protected=[(300, math.inf)])] == ["e1"]
    assert [s.epoch for s in prunable(_spans(), 1000, protected=[(101, 199)])] == ["e1", "e2", "e3"]


def test_prunable_spares_live_epochs():
    assert [s.epoch for s in prunable(_spans(), 1000, live={"e1", "e3"})] == ["e2"]


def test_fmt_bytes():
    assert fmt_bytes(0) == "0 kB"
    assert fmt_bytes(2_500_000) == "2 MB"
    assert fmt_bytes(3_210_000_000) == "3.21 GB"


# -- usage + epoch spans ------------------------------------------------------------- #

def test_epoch_spans_usage_and_free_bytes(store, tmp_path):
    bounds = {ep: _epoch(store, KEY, ep, T0 + i * 1000) for i, ep in enumerate(("e1", "e2", "e3"))}
    spans = store.epoch_spans(KEY)
    assert [s.epoch for s in spans] == ["e1", "e2", "e3"]
    for s in spans:
        assert (s.t0, s.t1) == bounds[s.epoch] and s.n == 200 and s.bytes > 0
    assert store.usage(KEY) >= sum(s.bytes for s in spans)
    assert store.usage() >= store.usage(KEY)
    assert store.free_bytes() > 0
    assert store.path == str(tmp_path / "store.zarr")
    assert store.epoch_spans("nobody/here") == [] and store.usage("nobody/here") == 0


# -- deletion ---------------------------------------------------------------------- #

def test_delete_epochs_removes_the_data_everywhere_and_survives_a_reopen(store, tmp_path):
    b = {ep: _epoch(store, KEY, ep, T0 + i * 1000) for i, ep in enumerate(("e1", "e2", "e3"))}
    gdir = os.path.join(store.path, store._gname(KEY))
    assert os.path.isdir(os.path.join(gdir, "e1"))

    freed = store.delete_epochs(KEY, ["e1"])
    assert freed > 0
    assert [s.epoch for s in store.epoch_spans(KEY)] == ["e2", "e3"]
    assert not os.path.exists(os.path.join(gdir, "e1"))
    assert store.count_raw(KEY, *b["e1"]) == 0
    assert store.count_raw(KEY, *b["e2"]) == 200
    assert min(a for a, _ in store.coverage(KEY)) >= b["e2"][0]
    assert (KEY, "e1") not in store.epoch_lengths()
    assert (KEY, "e2") in store.epoch_lengths()
    assert store.delete_epochs(KEY, ["e1"]) == 0            # already gone
    assert store.delete_epochs("nobody/here", ["e1"]) == 0  # unknown source
    assert store.delete_epochs(KEY, []) == 0

    again = ZarrStore(store.path)                            # what a cold reopen sees
    assert [s.epoch for s in again.epoch_spans(KEY)] == ["e2", "e3"]
    assert again.count_raw(KEY, *b["e2"]) == 200
    assert again.count_raw(KEY, *b["e1"]) == 0


def test_store_keeps_working_after_a_delete(store):
    b = {ep: _epoch(store, KEY, ep, T0 + i * 1000) for i, ep in enumerate(("e1", "e2", "e3"))}
    store.delete_epochs(KEY, ["e3", "e1"])
    # appending to the surviving epoch and to a new one both work (no stale handle)
    store.append(KEY, np.array([b["e2"][1] + 1.0]), np.array([5.0]), epoch="e2")
    _epoch(store, KEY, "e4", T0 + 9000)
    assert [s.epoch for s in store.epoch_spans(KEY)] == ["e2", "e4"]
    assert store.count_raw(KEY, b["e2"][0], b["e2"][1] + 1.0) == 201
    assert store.count_raw(KEY, T0 + 9000, T0 + 9000 + 199) == 200
    store.finalize_rollups(KEY)                               # rollups over what is left
    assert store.query(KEY, T0, T0 + 10000)


# -- the writer's free-space floor -------------------------------------------------- #

def _key_of(store):
    keys = store.sources()
    assert len(keys) == 1
    return keys[0]


def test_writer_pauses_below_the_floor_and_resumes_above_floor_plus_margin(
        tmp_path, monkeypatch, caplog):
    st = ZarrStore(str(tmp_path / "s.zarr"))
    clk = FakeClock()
    w = StoreWriter(st, clock=clk, disk_floor_bytes=1_000_000_000)
    free = {"v": 500_000_000}
    monkeypatch.setattr(retention, "free_bytes", lambda path: free["v"])
    w.feed([Reading("d", "p", T0, 1.0)])

    with caplog.at_level(logging.INFO):
        assert len(w.flush_all()) == 1                       # refused: below the floor
    assert st.sources() == []
    st_ = w.stats()
    assert st_["low_disk"] is True and st_["free_bytes"] == 500_000_000
    assert st_["floor_bytes"] == 1_000_000_000
    assert sum("PAUSED" in r.getMessage() for r in caplog.records) == 1

    free["v"] = 1_100_000_000                                # above the floor…
    clk.advance(3)
    assert len(w.flush_all()) == 1                           # …but below floor + margin
    assert w.stats()["low_disk"] is True

    free["v"] = 1_300_000_000
    assert len(w.flush_all()) == 1                           # the check is throttled (2 s)
    clk.advance(3)
    with caplog.at_level(logging.INFO):
        assert w.flush_all() == []                           # written
    assert w.stats()["low_disk"] is False
    assert st.count_raw(_key_of(st), T0, T0) == 1
    assert any("resumed" in r.getMessage() for r in caplog.records)


def test_writer_floor_zero_or_no_disk_path_never_pauses(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "free_bytes", lambda path: 0)
    st = ZarrStore(str(tmp_path / "s.zarr"))
    w = StoreWriter(st, clock=FakeClock(), disk_floor_bytes=0)
    w.feed([Reading("d", "p", T0, 1.0)])
    assert w.flush_all() == [] and w.stats()["low_disk"] is False

    fake = SimpleNamespace(appended=[])                      # a store with no disk path
    fake.append = lambda *a, **k: fake.appended.append(a)
    fake.add_source = lambda *a, **k: None
    fake.set_source_meta = lambda *a, **k: None
    fake.put_device = lambda *a, **k: None
    fake.device_current = lambda *a, **k: {}
    w2 = StoreWriter(fake, clock=FakeClock(), disk_floor_bytes=10**12)
    w2.feed([Reading("d", "p", T0, 1.0)])
    assert w2.flush_all() == [] and fake.appended


def test_live_epochs_cover_pending_and_written_data(tmp_path):
    st = ZarrStore(str(tmp_path / "s.zarr"))
    w = StoreWriter(st, clock=FakeClock())
    assert w.live_epochs() == set()
    w.feed([Reading("d", "p", T0, 1.0)])
    live = w.live_epochs()
    assert len(live) == 1 and next(iter(live))[0] == "d/p"  # pending → already live
    assert w.flush_all() == []
    assert w.live_epochs() == live                           # written → still live
    assert [s.epoch for s in st.epoch_spans("d/p")] == [next(iter(live))[1]]
