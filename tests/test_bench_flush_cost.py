"""bench.flush_cost: the measurement behind the store write-amplification decision (M7).

The StoreWriter flushes each source every 2 s; every flush appends a few samples
to the store, and the store rewrites the tail chunks and metadata documents it
touches whole. flush_cost measures that per flush: the time of one append and the
bytes it writes to disk against the bytes the store grows by. These pin that the
byte accounting is right: replaced files count whole, in-place appends count their
growth (the shape a tail log would write), and for the store as it is the count
equals what zarr actually writes.
"""

import os

import numpy as np
import pytest
from zarr.storage import LocalStore

from ferrodac.bench import _files, _written, flush_cost
from ferrodac.store import ZarrStore


def _write(path, data: bytes, mode="wb"):
    with open(path, mode) as f:
        f.write(data)


def test_written_counts_replaced_files_whole_and_in_place_appends_by_growth(tmp_path):
    _write(tmp_path / "replaced.bin", b"a" * 100)
    _write(tmp_path / "appended.bin", b"b" * 50)
    _write(tmp_path / "untouched.bin", b"c" * 70)
    before = _files(tmp_path)
    _write(tmp_path / "replaced.tmp", b"A" * 120)          # zarr's atomic rewrite:
    os.replace(tmp_path / "replaced.tmp", tmp_path / "replaced.bin")   # temp + rename
    _write(tmp_path / "appended.bin", b"B" * 30, mode="ab")  # an append-only log
    _write(tmp_path / "new.bin", b"d" * 10)
    assert _written(before, _files(tmp_path)) == (120 + 30 + 10, 3)


def test_written_equals_the_bytes_zarr_writes_for_one_append(tmp_path, monkeypatch):
    st = ZarrStore(tmp_path / "s.zarr")
    st.add_source("dev/a")
    st.append("dev/a", 1e9 + np.arange(100.0), np.arange(100.0))
    sets = []
    orig = LocalStore.set

    async def counting_set(self, key, value):
        sets.append((key, len(value)))
        await orig(self, key, value)

    monkeypatch.setattr(LocalStore, "set", counting_set)
    before = _files(tmp_path / "s.zarr")
    st.append("dev/a", 1e9 + 100 + np.arange(20.0), np.arange(20.0))
    after = _files(tmp_path / "s.zarr")
    assert len({k for k, _ in sets}) == len(sets)          # no file written twice
    assert _written(before, after) == (sum(n for _, n in sets), len(sets))


def test_flush_cost_reports_one_source_flushing_into_a_growing_epoch(tmp_path):
    r = flush_cost(tmp_path / "s.zarr", rate_hz=10, interval=2.0, flushes=6)
    assert (r["samples_per_flush"], r["flushes"]) == (20, 6)
    assert r["written_b_per_sample"] == pytest.approx(r["written_b_per_flush"] / 20)
    assert r["files_per_flush"] >= 1 and r["stored_b_per_sample"] > 0
    # Every flush rewrites the tail chunks of t and v whole: far more than it adds.
    assert r["amplification"] > 1
    assert r["flush_ms_median"] > 0 and r["max_sources"] > 0
    st = ZarrStore(tmp_path / "s.zarr", mode="r")
    assert st.epoch_lengths()[("dev/a", "e0")] == 7 * 20   # the first flush + 6


def test_flush_cost_default_covers_one_raw_chunk_and_rejects_no_flushes(tmp_path):
    from ferrodac.store.zarrstore import _CHUNK
    with pytest.raises(ValueError):
        flush_cost(tmp_path / "none.zarr", flushes=0)
    r = flush_cost(tmp_path / "s.zarr", rate_hz=_CHUNK / 8, interval=2.0)
    assert r["samples_per_flush"] == _CHUNK // 4 and r["flushes"] == 4
