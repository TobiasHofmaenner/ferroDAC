"""Trace scans land in the store as ONE block write per batch (perf-static-F13).

apply_chunk (the hub side of store-and-forward) and the prefetcher's durable pin
used to loop ``append_trace`` once per scan: every scan grew both arrays by one row
and rewrote the epoch's attrs doc under the store lock (~6-12 ms/scan, seconds per
pushed chunk). ``append_traces`` writes k scans in one resize/write per array and
one commit; ``append_trace`` is its k=1 case, so the live writer path and a batch
must leave byte-identical epochs behind.
"""

import logging

import numpy as np
import pytest

from ferrodac.store import zarrstore
from ferrodac.store.prefetch import PrefetchCache
from ferrodac.store.prefetcher import PlaybackPrefetcher
from ferrodac.store.resolver import Resolver
from ferrodac.store.zarrstore import ZarrStore

BASE = 1.7e9
M = 8
KEY = "rga/scan"


def _scans(n, m=M):
    t = BASE + np.arange(n, dtype="f8") * 0.5
    Y = np.arange(n * m, dtype="f8").reshape(n, m)
    return t, np.linspace(1.0, 50.0, m), Y


def _epoch_attrs(st, epoch):
    a = st.root[st._gname(KEY)][epoch].attrs
    return {k: a.get(k) for k in ("n", "t0", "t1", "m", "cidx", "modality",
                                   "schema_version")}


def _assert_same_epoch(a, b, epoch):
    assert _epoch_attrs(a, epoch) == _epoch_attrs(b, epoch)
    assert a.epoch_lengths() == b.epoch_lengths()
    ra, rb = a.read_raw_trace(KEY, 0.0, 1e12), b.read_raw_trace(KEY, 0.0, 1e12)
    assert len(ra) == len(rb) == 1
    for xa, xb in zip(ra[0], rb[0], strict=True):
        np.testing.assert_array_equal(xa, xb)
    # a windowed read bisects cidx — it must agree too, mid-chunk on both sides
    t = ra[0][0]
    w0, w1 = float(t[len(t) // 3]), float(t[2 * len(t) // 3])
    wa, wb = a.read_raw_trace(KEY, w0, w1), b.read_raw_trace(KEY, w0, w1)
    assert len(wa) == len(wb) == 1 and len(wa[0][0]) > 1
    for xa, xb in zip(wa[0], wb[0], strict=True):
        np.testing.assert_array_equal(xa, xb)


def test_append_traces_equals_per_scan_appends(monkeypatch, tmp_path):
    """Per-scan appends and batches leave identical epochs (rows, n/t0/t1/m/cidx,
    epoch_lengths). The t-chunk is shrunk to 64 scans so the per-scan reference
    stays fast while the batches still start mid-chunk, start exactly on a chunk
    boundary, span a whole chunk and cross several boundaries in one write."""
    monkeypatch.setattr(zarrstore, "_TCHUNK", 64)
    t, x, Y = _scans(300)
    one, many = ZarrStore(tmp_path / "one"), ZarrStore(tmp_path / "many")
    for st in (one, many):
        st.add_source(KEY, dtype="trace")
        st.epoch_lengths()                           # build the map so appends keep it
    for i in range(len(t)):
        one.append_trace(KEY, t[i], x, Y[i], epoch="e__t0")
    i = 0
    for k in (16, 62, 50, 64, 1, 107):               # 0-16-78-128-192-193-300
        many.append_traces(KEY, t[i:i + k], x, Y[i:i + k], epoch="e__t0")
        i += k
    assert i == len(t)
    _assert_same_epoch(one, many, "e__t0")
    assert _epoch_attrs(many, "e__t0")["cidx"] == list(t[::64])
    # ...and both survive a reopen (the attrs on disk, not just the mirrors)
    _assert_same_epoch(ZarrStore(tmp_path / "one"), ZarrStore(tmp_path / "many"),
                       "e__t0")


def test_append_traces_crosses_the_real_chunk_boundary(tmp_path):
    """The real 4096-scan t-chunk: 1000 then 4000 scans (the second batch crosses
    4096) commit n=5000 and a two-entry cidx, read back unchanged."""
    assert zarrstore._TCHUNK == 4096
    t, x, Y = _scans(5000)
    st = ZarrStore(tmp_path / "s")
    st.add_source(KEY, dtype="trace")
    st.append_traces(KEY, t[:1000], x, Y[:1000], epoch="e")
    st.append_traces(KEY, t[1000:], x, Y[1000:], epoch="e")
    a = _epoch_attrs(st, "e")
    assert a["n"] == 5000 and a["m"] == M and a["modality"] == "trace"
    assert a["t0"] == t[0] and a["t1"] == t[-1]
    assert a["cidx"] == [t[0], t[4096]]
    assert st.epoch_lengths() == {(KEY, "e"): 5000}
    (rt, rY, rx), = st.read_raw_trace(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, t)
    np.testing.assert_array_equal(rY, Y)
    np.testing.assert_array_equal(rx, x)


def test_apply_chunk_trace_is_one_write(monkeypatch, tmp_path):
    """A 1250-scan synced chunk is ONE commit on the hub, not 1250."""
    t, x, Y = _scans(1250)
    hub = ZarrStore(tmp_path / "hub")
    calls = []
    real = hub._note_epoch_n
    monkeypatch.setattr(hub, "_note_epoch_n",
                        lambda *a, **k: (calls.append(a), real(*a, **k)))
    n = hub.apply_chunk(KEY, "e__t0", {"dtype": "trace", "t": t, "y": Y, "x": x})
    assert n == 1250
    assert len(calls) == 1
    (rt, rY, _rx), = hub.read_raw_trace(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, t)
    np.testing.assert_array_equal(rY, Y)


def test_apply_chunk_empty_trace_chunk_is_a_no_op(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    chunk = {"dtype": "trace", "t": np.zeros(0), "y": np.zeros((0, 0)),
             "x": np.zeros(0)}
    assert hub.apply_chunk(KEY, "e__t0", chunk) == 0
    assert hub.epoch_lengths() == {}


def test_append_traces_width_mismatch_is_skipped(tmp_path, caplog):
    t, x, Y = _scans(10)
    st = ZarrStore(tmp_path / "s")
    st.add_source(KEY, dtype="trace")
    st.append_traces(KEY, t[:4], x, Y[:4], epoch="e")
    with caplog.at_level(logging.WARNING, logger=zarrstore.__name__):
        st.append_traces(KEY, t[4:], x[:4], Y[4:, :4], epoch="e")
    assert any("width" in r.getMessage() for r in caplog.records)
    eg = st.root[st._gname(KEY)]["e"]
    assert eg.attrs["n"] == 4
    assert eg["t"].shape == (zarrstore._capacity(4, eg["t"].chunks[0]),)   # capacities
    assert eg["y"].shape == (zarrstore._capacity(4, eg["y"].chunks[0]), M)
    assert st.epoch_lengths() == {(KEY, "e"): 4}
    (rt, rY, _rx), = st.read_raw_trace(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, t[:4])
    np.testing.assert_array_equal(rY, Y[:4])


def test_append_traces_rejects_a_row_count_mismatch(tmp_path):
    t, x, Y = _scans(10)
    st = ZarrStore(tmp_path / "s")
    st.add_source(KEY, dtype="trace")
    with pytest.raises(ValueError):
        st.append_traces(KEY, t[:9], x, Y, epoch="e")
    assert st.epoch_lengths() == {}


class _TraceHub:
    """Stand-in hub: one trace block of 20 scans over [BASE, BASE+9.5]."""

    def __init__(self):
        self.t, self.x, self.Y = _scans(20)

    def coverage(self, s):
        return [(float(self.t[0]), float(self.t[-1]))]

    def source_dtype(self, s):
        return "trace"

    def read_raw_trace(self, s, t0, t1):
        k = (self.t >= t0) & (self.t <= t1)
        return [(self.t[k], self.Y[k], self.x)]


def test_pin_writes_each_hub_trace_block_in_one_batch(monkeypatch, tmp_path):
    """The durable pin appends a hub trace block as ONE append_traces call, minus
    the scans the store already holds (no duplicate rows)."""
    hub = _TraceHub()
    store = ZarrStore(str(tmp_path / "pin.zarr"))
    store.add_source(KEY, dtype="trace")
    store.append_traces(KEY, hub.t[:5], hub.x, hub.Y[:5], epoch="local")
    calls = []
    real = store.append_traces
    monkeypatch.setattr(store, "append_traces",
                        lambda *a, **k: (calls.append(len(a[1])), real(*a, **k)))
    pf = PlaybackPrefetcher(resolver=Resolver([]), hub=hub, cache=PrefetchCache(),
                            tc=None, sources_fn=lambda: [KEY], store=store)
    assert pf._pin_source(KEY, float(hub.t[0]), float(hub.t[-1]), "pin-1")
    assert calls == [15]                             # one write, the 15 fresh scans
    blocks = store.read_raw_trace(KEY, 0.0, 1e12)
    rt = np.concatenate([b[0] for b in blocks])
    np.testing.assert_array_equal(np.sort(rt), hub.t)   # every scan exactly once
    rY = np.concatenate([b[1] for b in blocks])[np.argsort(rt)]
    np.testing.assert_array_equal(rY, hub.Y)
    assert pf._pin_source(KEY, float(hub.t[0]), float(hub.t[-1]), "pin-2") is False
