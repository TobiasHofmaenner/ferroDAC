"""The two cheap flush-cost levers from M7 (decision D2, 2026-11-30): the source
group handle is cached, and epoch arrays are grown to the end of their tail chunk
so the per-array metadata rewrite happens once per chunk, not once per flush. The
commit discipline is unchanged: every reader is bounded by the committed n, an
array's shape is a capacity.
"""

import logging

import numpy as np
import pytest
import zarr

from faults import tear_epoch, zarr_epoch
from ferrodac.store import ZarrStore, zarrstore
from ferrodac.store.zarrstore import _CHUNK, _TCHUNK, _capacity

KEY = "sim:gauge:A/p"
T0 = 1_700_000_000.0


def _append(store, n0, count, epoch="e0"):
    if not store.has(KEY):
        store.add_source(KEY, name="Pressure")
    t = T0 + n0 + np.arange(count, dtype="f8")
    store.append(KEY, t, t - T0, epoch=epoch)


@pytest.fixture
def resizes(monkeypatch):
    """Count zarr Array.resize calls."""
    calls = []
    real = zarr.Array.resize

    def counting(self, *a, **k):
        calls.append(self.name)
        return real(self, *a, **k)

    monkeypatch.setattr(zarr.Array, "resize", counting)
    return calls


def test_capacity_is_the_end_of_the_tail_chunk():
    assert _capacity(0, 16) == 16
    assert _capacity(1, 16) == 16
    assert _capacity(16, 16) == 16
    assert _capacity(17, 16) == 32
    assert _capacity(_CHUNK + 1, _CHUNK) == 2 * _CHUNK


def test_arrays_grow_once_per_chunk_and_readers_see_only_n(tmp_path, resizes):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    for i in range(20):                                  # 20 flushes inside one chunk
        _append(st, 20 * i, 20)
    assert len(resizes) == 2                             # t and v, on the first append only
    eg = zarr_epoch(path, KEY, "e0")
    assert int(eg.attrs["n"]) == 400
    assert eg["t"].shape[0] == eg["v"].shape[0] == _CHUNK
    assert st.count_raw(KEY, 0, 1e12) == 400
    t, v = st.read_raw(KEY, 0, 1e12)
    assert len(t) == 400 and v[-1] == 399.0
    assert st.epoch_lengths()[(KEY, "e0")] == 400

    _append(st, 400, _CHUNK)                             # crosses into the second chunk
    assert len(resizes) == 4
    assert zarr_epoch(path, KEY, "e0")["t"].shape[0] == 2 * _CHUNK
    assert st.count_raw(KEY, 0, 1e12) == 400 + _CHUNK


def test_reopen_keeps_the_capacity_without_a_tear_warning(tmp_path, caplog):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    _append(st, 0, 30)
    with caplog.at_level(logging.WARNING):
        again = ZarrStore(path)
        _append(again, 30, 5)                            # first append in a new process
    assert not [r for r in caplog.records if "uncommitted" in r.getMessage()]
    eg = zarr_epoch(path, KEY, "e0")
    assert int(eg.attrs["n"]) == 35 and eg["t"].shape[0] == _CHUNK
    assert again.count_raw(KEY, 0, 1e12) == 35
    np.testing.assert_array_equal(again.read_raw(KEY, 0, 1e12)[1], np.arange(35.0))


def test_torn_rows_inside_the_tail_chunk_are_overwritten_silently(tmp_path, caplog):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    _append(st, 0, 30)
    # a torn append left 10 rows past n but inside the chunk: capacity does not change
    eg = zarr_epoch(path, KEY, "e0")
    eg["t"][30:40] = 777.0
    eg["v"][30:40] = 777.0
    with caplog.at_level(logging.WARNING):
        again = ZarrStore(path)
        assert again.count_raw(KEY, 0, 1e12) == 30       # bounded by n
        _append(again, 30, 10)                           # overwrites the torn rows
    assert not [r for r in caplog.records if "uncommitted" in r.getMessage()]
    assert zarr_epoch(path, KEY, "e0")["v"][30:40].tolist() == list(range(30, 40))


def test_torn_rows_beyond_the_tail_chunk_are_cut_back_with_a_warning(tmp_path, caplog):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    _append(st, 0, 30)
    tear_epoch(path, KEY, "e0", 5)                       # shape → _CHUNK + 5: past the chunk
    with caplog.at_level(logging.WARNING):
        again = ZarrStore(path)
        _append(again, 30, 1)
    assert [r for r in caplog.records if "beyond its tail chunk" in r.getMessage()]
    eg = zarr_epoch(path, KEY, "e0")
    assert int(eg.attrs["n"]) == 31 and eg["t"].shape[0] == _CHUNK


def test_trace_arrays_grow_per_their_own_chunks(tmp_path, resizes):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    st.add_source("rga/scan", dtype="trace")
    x = np.arange(8.0)
    for i in range(5):
        st.append_trace("rga/scan", T0 + i, x, np.full(8, float(i)), epoch="e__t0")
    assert len(resizes) == 2                             # t and y, first scan only
    eg = zarr_epoch(path, "rga/scan", "e__t0")
    assert int(eg.attrs["n"]) == 5
    assert eg["t"].shape[0] == _TCHUNK and eg["y"].shape == (256, 8)
    blocks = st.read_raw_trace("rga/scan", 0, 1e12)      # one (t, Y, x) block per epoch
    assert sum(len(b[0]) for b in blocks) == 5


def test_source_group_handle_is_cached_and_coherent(tmp_path):
    path = str(tmp_path / "s.zarr")
    st = ZarrStore(path)
    st.add_source(KEY, name="Pressure")
    g1 = st._source(KEY)
    assert st._source(KEY) is g1
    st.emit_config(KEY, T0, "range", "high")             # written through the cache
    assert st.config_at(KEY, T0 + 1) == {"range": "high"}
    fresh = zarr.open_group(store=path, mode="r")[zarrstore.ZarrStore._gname(KEY)]
    assert fresh.attrs["config"] == [[T0, "range", "high"]]   # on disk at once
    _append(st, 0, 3)
    assert zarr.open_group(store=path, mode="r")[zarrstore.ZarrStore._gname(KEY)].attrs["epochs"] == ["e0"]
    with pytest.raises(KeyError):
        st._source("nobody/here")
    assert "nobody%2Fhere" not in st._sgroups                # never cached
