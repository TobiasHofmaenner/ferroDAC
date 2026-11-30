"""StoreWriter robustness: what the durable write path accepts and refuses, and
how it survives a failing store.

Qt-free (numpy + zarr). Readings are fed straight into `StoreWriter.feed` (the
bus pump's entry point), then `flush_all` and read back from the ZarrStore.
Store failures are injected with `FlakyStore` (a proxy whose append /
append_trace raise for chosen keys) or `faults.flaky_array_setitem` (a real
zarr write fault); time is a `faults.FakeClock` passed in as the writer's clock.
"""

import errno
import logging
import time
from types import SimpleNamespace

import numpy as np
import pytest
from faults import FakeClock, flaky_array_setitem, zarr_epoch

from ferrodac.core.bus import Bus
from ferrodac.core.reading import Reading
from ferrodac.core.trace import Trace
from ferrodac.store import StoreWriter, ZarrStore

T0 = 1_700_000_000.0


def _writer(tmp_path):
    store = ZarrStore(str(tmp_path / "store.zarr"))
    return store, StoreWriter(store)


def test_numpy_scalars_persisted(tmp_path):
    """numpy scalar readings (what drivers built on numpy emit) are persisted like
    Python floats — np.float64 used to pass only because it subclasses float, the
    rest were silently dropped while the hub (net/convert.py) accepted them."""
    store, w = _writer(tmp_path)
    values = {"f32": np.float32(1.5), "i64": np.int64(3), "u8": np.uint8(7),
              "f16": np.float16(0.5), "b": np.bool_(True)}
    w.feed([Reading("d", src, T0 + i, v) for i, (src, v) in enumerate(values.items())])
    w.flush_all()
    want = {"f32": 1.5, "i64": 3.0, "u8": 7.0, "f16": 0.5, "b": 1.0}
    for i, (src, expect) in enumerate(want.items()):
        t, v = store.read_raw(f"d/{src}", T0 - 1, T0 + 10)
        assert t.tolist() == [T0 + i], src
        assert v.tolist() == [expect], src


def test_complex_and_text_skipped(tmp_path):
    """A complex or text value is not a scalar sample: nothing reaches the store."""
    store, w = _writer(tmp_path)
    w.feed([Reading("d", "c", T0, np.complex64(1)), Reading("d", "s", T0 + 1, "n/a")])
    w.flush_all()
    assert store.sources() == []
    for src in ("c", "s"):
        t, _v = store.read_raw(f"d/{src}", T0 - 1, T0 + 10)
        assert len(t) == 0, src


def test_unconvertible_reals_skipped_without_dropping_the_batch(tmp_path):
    """np.timedelta64 registers as numbers.Integral and a huge int overflows float():
    neither may raise out of `feed` (the bus pump would drop the rest of the batch
    for every device). They are skipped; the good reading in the same batch lands."""
    store, w = _writer(tmp_path)
    w.feed([Reading("d", "td", T0, np.timedelta64(5, "s")),
            Reading("d", "big", T0 + 1, 10**400),
            Reading("e", "ok", T0 + 2, 2.5)])
    w.flush_all()
    t, v = store.read_raw("e/ok", T0 - 1, T0 + 10)
    assert t.tolist() == [T0 + 2]
    assert v.tolist() == [2.5]
    assert store.sources() == ["e/ok"]
    for key in ("d/td", "d/big"):
        t, _v = store.read_raw(key, T0 - 1, T0 + 10)
        assert len(t) == 0, key


def test_bad_reading_is_isolated_from_its_batch(tmp_path):
    """feed()'s per-reading backstop: a reading that fails to ingest for a reason
    other than the store (here a timestamp float() refuses) is counted and
    skipped; it neither raises out of feed() (the bus pump would drop the rest
    of the batch for every source) nor holds back the readings after it."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    w.feed([Reading("d", "a", T0, 1.0),
            Reading("d", "bad", "not-a-time", 1.0),      # float(r.t) raises ValueError
            Reading("d", "b", T0 + 1, 2.0)])
    assert w.flush_all() == []
    assert _rows(store, "d/a") == ([T0], [1.0])
    assert _rows(store, "d/b") == ([T0 + 1], [2.0])
    assert "d/bad" not in store.sources()
    st = w.stats()
    assert st["errors"] == 1 and st["pending"] == 0 and st["failing_keys"] == []


# -- failed readings are not data ------------------------------------------------
def _trace_epochs(store, key):
    """The epoch names the store lists for ``key`` (its source group's ``epochs``)."""
    return list(store._source(key).attrs.get("epochs", []))


def test_failed_trace_scans_skipped_and_no_epoch_roll(tmp_path):
    """A failed sweep (status 1 with an all-NaN y on the driver's coarse
    1-point-per-amu fallback axis, as QMS200's _empty() builds it) is not
    persisted and does not roll the trace epoch: good, good, failed, good,
    failed, good lands as ONE epoch of 4 finite scans, not 5 epochs with the
    NaN scans in their own."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    good_x = np.linspace(1.0, 50.0, 200)
    fail_x = np.linspace(1.0, 50.0, 50)
    good = [i for i, ok in enumerate((1, 1, 0, 1, 0, 1)) if ok]
    for i in range(6):
        if i in good:
            r = Reading("d", "spec", T0 + i, Trace(x=good_x, y=np.full(200, float(i))))
        else:
            r = Reading("d", "spec", T0 + i, Trace(x=fail_x, y=np.full(50, np.nan)), status=1)
        w.feed([r])
    assert w.flush_all() == []
    assert _trace_epochs(store, "d/spec") == [f"{w._epoch}__t0"]
    assert int(zarr_epoch(tmp_path / "store.zarr", "d/spec", f"{w._epoch}__t0").attrs["n"]) == 4
    blocks = store.read_raw_trace("d/spec", T0 - 1, T0 + 10)
    assert len(blocks) == 1
    bt, by, bx = blocks[0]
    assert bt.tolist() == [T0 + i for i in good]
    assert np.isfinite(by).all() and by[:, 0].tolist() == [float(i) for i in good]
    np.testing.assert_array_equal(bx, good_x)
    assert w.stats()["skipped_failed"] == 2


def test_all_nan_trace_with_status_0_skipped(tmp_path):
    """A scan with no finite bin carries no data even when its status is 0:
    nothing is persisted (not even the source) and it is counted as skipped."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    x = np.linspace(1.0, 50.0, 16)
    w.feed([Reading("d", "spec", T0, Trace(x=x, y=np.full(16, np.nan)))])
    assert w.flush_all() == []
    assert store.sources() == []
    assert store.read_raw_trace("d/spec", T0 - 1, T0 + 10) == []
    st = w.stats()
    assert st["skipped_failed"] == 1 and st["pending_scans"] == 0 and st["errors"] == 0


def test_all_nan_status_0_scan_on_other_axis_rolls_no_epoch(tmp_path):
    """The no-finite-bin check runs BEFORE the axis comparison: an all-NaN
    status-0 scan on a different (coarse) axis between two good scans on the
    same axis leaves _trace_x/_trace_gen untouched, so both good scans land in
    ONE epoch instead of rolling to a new one and back."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    axis_a = np.linspace(1.0, 50.0, 200)
    axis_b = np.linspace(1.0, 50.0, 50)
    w.feed([Reading("d", "spec", T0, Trace(x=axis_a, y=np.full(200, 1.0)))])
    w.feed([Reading("d", "spec", T0 + 1, Trace(x=axis_b, y=np.full(50, np.nan)))])
    w.feed([Reading("d", "spec", T0 + 2, Trace(x=axis_a, y=np.full(200, 2.0)))])
    assert w.flush_all() == []
    assert _trace_epochs(store, "d/spec") == [f"{w._epoch}__t0"]
    assert int(zarr_epoch(tmp_path / "store.zarr", "d/spec", f"{w._epoch}__t0").attrs["n"]) == 2
    assert w.stats()["skipped_failed"] == 1
    assert w._trace_gen[("d/spec", False)] == 0          # the key's local stream


def test_partially_nan_trace_persisted(tmp_path):
    """A status-0 scan with SOME finite bins is data: it is persisted as it is,
    NaN bins included."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    x = np.linspace(1.0, 50.0, 16)
    y = np.arange(16, dtype="f8")
    y[5] = np.nan
    w.feed([Reading("d", "spec", T0, Trace(x=x, y=y))])
    assert w.flush_all() == []
    blocks = store.read_raw_trace("d/spec", T0 - 1, T0 + 10)
    assert len(blocks) == 1
    bt, by, _bx = blocks[0]
    assert bt.tolist() == [T0]
    np.testing.assert_array_equal(by[0], y)               # NaN bin kept (NaN == NaN here)
    assert np.isnan(by[0, 5]) and w.stats()["skipped_failed"] == 0


def test_scalar_status_nonzero_skipped_even_if_finite(tmp_path):
    """status != 0 means a failed read: a finite value with a non-zero status is
    not persisted (the RAM tier hides it too) and is counted as skipped."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, clock=FakeClock())
    w.feed([Reading("d", "a", T0, 3.0, status=1)])
    assert w.flush_all() == []
    assert store.sources() == []
    assert _rows(store, "d/a") == ([], [])
    st = w.stats()
    assert st["skipped_failed"] == 1 and st["pending"] == 0 and st["errors"] == 0


# -- a failing store -------------------------------------------------------------
class FlakyStore:
    """A real ZarrStore whose ``append`` / ``append_trace`` raise ``OSError`` for
    chosen keys: ``fail[key] = n`` fails that key's next n appends (``-1``: every
    one until healed with ``fail[key] = 0``); ``trace_fail`` does the same for
    scans. A failing call writes nothing. ``calls`` logs every (method, key) and
    ``finalized`` every finalize_rollups (key, epoch). Anything else is the real
    store's."""

    def __init__(self, inner, fail=None, trace_fail=None):
        self.inner = inner
        self.fail = dict(fail or {})
        self.trace_fail = dict(trace_fail or {})
        self.calls: list = []
        self.finalized: list = []

    @staticmethod
    def _take(table, key) -> None:
        left = table.get(key, 0)
        if left:
            if left > 0:
                table[key] = left - 1
            raise OSError(errno.EIO, "I/O error")

    def append(self, key, t, v, epoch=None, origin=""):
        self.calls.append(("append", key))
        self._take(self.fail, key)
        return self.inner.append(key, t, v, epoch=epoch, origin=origin)

    def append_trace(self, key, t, x, y, epoch, origin=""):
        self.calls.append(("append_trace", key))
        self._take(self.trace_fail, key)
        return self.inner.append_trace(key, t, x, y, epoch=epoch, origin=origin)

    def finalize_rollups(self, key, epoch=None):
        self.finalized.append((key, epoch))
        return self.inner.finalize_rollups(key, epoch)

    def __getattr__(self, name):
        if name == "inner":                      # not set yet: no recursion
            raise AttributeError(name)
        return getattr(self.inner, name)


def _flaky(tmp_path, **kw):
    inner = ZarrStore(str(tmp_path / "store.zarr"))
    return inner, FlakyStore(inner, **kw)


def _rows(store, key):
    t, v = store.read_raw(key, T0 - 1e6, T0 + 1e6)
    return t.tolist(), v.tolist()


def _scalars(key, ts, vs=None):
    dev, src = key.split("/", 1)
    vs = ts if vs is None else vs
    return [Reading(dev, src, T0 + float(a), float(b)) for a, b in zip(ts, vs, strict=True)]


def test_failing_key_does_not_drop_other_sources(tmp_path):
    """One source's failed append neither escapes feed() (the bus pump would drop
    the rest of the batch for every source) nor holds back the others; the
    failed samples stay buffered and land exactly once, in order."""
    inner, fs = _flaky(tmp_path, fail={"d/a": 1})
    w = StoreWriter(fs, chunk=1, clock=FakeClock())
    batch = _scalars("d/a", range(5)) + _scalars("d/b", range(5)) + _scalars("d/c", range(5))
    w.feed(batch)
    want = [T0 + i for i in range(5)]
    assert _rows(inner, "d/b")[0] == want
    assert _rows(inner, "d/c")[0] == want
    assert _rows(inner, "d/a")[0] == []
    st = w.stats()
    assert st["errors"] == 1 and st["failing_keys"] == ["d/a"] and st["pending"] == 5
    assert w.flush_all() == []
    t, v = _rows(inner, "d/a")
    assert t == want and v == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert w.stats()["failing_keys"] == [] and w.stats()["pending"] == 0


def test_failed_flush_retry_has_no_zeros_or_duplicates(monkeypatch, tmp_path):
    """A real zarr write fault (the epoch's v array) through the writer: the
    retry rewrites the same cells from the committed n, so the store holds the
    inputs exactly: no fill-value zeros, no duplicated rows."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, chunk=5, flush_interval=1e9, clock=FakeClock())
    ts = np.arange(15, dtype="f8")
    vs = 1.0 + ts
    fault = flaky_array_setitem(monkeypatch, "/v", times=1)
    for i in range(3):
        w.feed(_scalars("d/a", ts[5 * i:5 * i + 5], vs[5 * i:5 * i + 5]))
    assert fault.raised == 1 and w.stats()["errors"] == 1
    assert w.flush_all() == []
    t, v = _rows(store, "d/a")
    assert t == (T0 + ts).tolist() and v == vs.tolist()
    eg = zarr_epoch(tmp_path / "store.zarr", "d/a", w._epoch)
    assert int(eg.attrs["n"]) == 15 and eg["v"].shape[0] >= 15   # shape is a capacity


def test_backoff_limits_retry_rate(tmp_path):
    """Under a persistent failure the key is retried with exponential backoff
    (1, 2, 4, 8 s ...), not on every reading: 100 batches over 10 s of fake time
    make a handful of append attempts, not 100."""
    _inner, fs = _flaky(tmp_path, fail={"d/a": -1})
    clock = FakeClock()
    w = StoreWriter(fs, chunk=1, clock=clock)
    for i in range(100):
        w.feed(_scalars("d/a", [i]))
        clock.advance(0.1)
    attempts = fs.calls.count(("append", "d/a"))
    assert 3 <= attempts <= 7, attempts
    st = w.stats()
    assert st["errors"] == attempts and st["pending"] == 100 and st["failing_keys"] == ["d/a"]


def test_flush_due_respects_backoff(tmp_path):
    """The fd-store-flush thread's flush_due() honours a failing key's backoff:
    once a quiet key is due it is retried at the backoff rate (1, 2, 4 s ...),
    not on every periodic call. 100 calls over 10 s of fake time make a handful
    of attempts per key; a forced flush would make one per call."""
    x = np.linspace(1.0, 50.0, 16)
    _inner, fs = _flaky(tmp_path, fail={"d/a": -1}, trace_fail={"d/spec": -1})
    clock = FakeClock()
    w = StoreWriter(fs, flush_interval=2.0, clock=clock)
    w.feed(_scalars("d/a", [0]) + [Reading("d", "spec", T0, Trace(x=x, y=np.ones(16)))])
    for _ in range(100):
        clock.advance(0.1)
        w.flush_due()
    scalar = fs.calls.count(("append", "d/a"))
    scans = fs.calls.count(("append_trace", "d/spec"))
    assert 3 <= scalar <= 6, scalar              # due at 2 s, then 3, 5, 9 s
    assert 3 <= scans <= 6, scans                # inline at 0 s, then 1, 3, 7 s
    st = w.stats()
    assert st["pending"] == 1 and st["pending_scans"] == 1
    assert st["failing_keys"] == ["d/a", "d/spec"] and st["errors"] == scalar + scans


def test_backoff_survives_unbounded_consecutive_failures(tmp_path):
    """The failure count grows without bound under a store that never heals, but
    the backoff delay stays capped at 30 s: 2.0 ** (k - 1) overflows a float at
    k = 1025, which must not raise out of flush_all()/stop() nor defeat the
    backoff (an append attempt on every reading)."""
    _inner, fs = _flaky(tmp_path, fail={"d/a": -1})
    w = StoreWriter(fs, chunk=1, clock=FakeClock())
    w.feed(_scalars("d/a", [0]))                          # first failure, inline
    for _ in range(1100):
        assert w.flush_all() == ["d/a"]                   # forced: one retry each
    attempts = fs.calls.count(("append", "d/a"))
    assert attempts == 1101
    st = w.stats()
    assert st["failing_keys"] == ["d/a"] and st["errors"] == attempts
    w.feed(_scalars("d/a", [1]))                          # same fake instant
    assert fs.calls.count(("append", "d/a")) == attempts  # the backoff still holds
    assert w.stats()["pending"] == 2
    w.stop()


def test_pending_cap_drops_oldest_and_counts(tmp_path, caplog):
    """A source that cannot be written keeps at most max_pending samples: the
    oldest are dropped and counted, with one error logged for the episode; once
    the store heals, the newest max_pending land."""
    inner, fs = _flaky(tmp_path, fail={"d/a": -1})
    w = StoreWriter(fs, chunk=1, clock=FakeClock(), max_pending=100)
    with caplog.at_level(logging.WARNING, logger="ferrodac.store.writer"):
        for i in range(250):
            w.feed(_scalars("d/a", [i]))
    st = w.stats()
    assert st["dropped"] == 150 and st["pending"] == 100
    drops = [r for r in caplog.records if r.levelno >= logging.ERROR and "dropping" in r.getMessage()]
    assert len(drops) == 1
    fs.fail["d/a"] = 0                                    # the store heals
    assert w.flush_all() == []
    t, v = _rows(inner, "d/a")
    assert t == [T0 + i for i in range(150, 250)]
    assert v == [float(i) for i in range(150, 250)]


def test_quiet_source_flushed_by_flush_due(tmp_path):
    """A source that goes quiet below the chunk size is still persisted once its
    oldest unflushed sample is flush_interval old: flush_due() needs no new reading."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    clock = FakeClock()
    w = StoreWriter(store, flush_interval=2.0, clock=clock)
    w.feed(_scalars("d/a", [0, 1, 2]))
    w.flush_due()
    assert _rows(store, "d/a")[0] == []                   # younger than the interval
    clock.advance(2.1)
    w.flush_due()
    assert _rows(store, "d/a")[0] == [T0, T0 + 1, T0 + 2]


def test_flusher_thread_flushes_quiet_source(tmp_path):
    """attach() starts the fd-store-flush thread: a quiet source's tail reaches
    the store on the interval without flush_all() or stop()."""

    class _Eng:                                  # duck-typed engine: subscribe only
        def __init__(self):
            self.bus = Bus()

        def subscribe(self, sink, **kw):
            return self.bus.subscribe(sink, **kw)

    eng = _Eng()
    store = ZarrStore(str(tmp_path / "store.zarr"))
    w = StoreWriter(store, flush_interval=0.05)
    w.attach(eng)
    try:
        for r in _scalars("d/a", [0, 1, 2]):
            eng.bus.publish(r)
        eng.bus.drain()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(_rows(store, "d/a")[0]) < 3:
            time.sleep(0.02)
        assert _rows(store, "d/a")[0] == [T0, T0 + 1, T0 + 2]
    finally:
        w.stop()
    assert w._flusher is None


def test_flush_all_tries_every_key_and_returns_failures(tmp_path):
    """flush_all() never stops at (or raises for) a failing key: it attempts every
    key and returns the ones that could not be written."""
    inner, fs = _flaky(tmp_path, fail={"d/a": -1})
    w = StoreWriter(fs, clock=FakeClock())
    w.feed(_scalars("d/a", [0, 1]) + _scalars("d/b", [0, 1]))
    assert w.flush_all() == ["d/a"]
    assert _rows(inner, "d/b")[0] == [T0, T0 + 1]
    assert w.stats()["pending"] == 2                      # a's samples are kept
    fs.fail["d/a"] = 0
    assert w.flush_all() == []
    assert _rows(inner, "d/a")[0] == [T0, T0 + 1]


def test_trace_append_failure_keeps_scan_for_retry(tmp_path):
    """A failed scan append no longer raises out of feed() and loses the scan: it
    stays pending and is written, in order, by the next flush."""
    inner, fs = _flaky(tmp_path, trace_fail={"d/spec": 1})
    w = StoreWriter(fs, clock=FakeClock())
    x = np.linspace(1.0, 50.0, 16)
    w.feed([Reading("d", "spec", T0, Trace(x=x, y=np.full(16, 1.0)))])
    st = w.stats()
    assert st["pending_scans"] == 1 and st["failing_keys"] == ["d/spec"]
    w.feed([Reading("d", "spec", T0 + 1, Trace(x=x, y=np.full(16, 2.0)))])  # backing off
    assert inner.read_raw_trace("d/spec", T0 - 1, T0 + 10) == []
    assert w.flush_all() == []
    blocks = inner.read_raw_trace("d/spec", T0 - 1, T0 + 10)
    assert len(blocks) == 1
    bt, by, bx = blocks[0]
    assert bt.tolist() == [T0, T0 + 1]
    assert by[:, 0].tolist() == [1.0, 2.0]
    np.testing.assert_array_equal(bx, x)
    eg = zarr_epoch(tmp_path / "store.zarr", "d/spec", f"{w._epoch}__t0")
    assert int(eg.attrs["n"]) == 2
    assert w.stats()["pending_scans"] == 0 and w.stats()["failing_keys"] == []


def test_stop_finalizes_every_written_epoch(tmp_path, caplog):
    """stop() finalizes the rollups of every (key, epoch) this writer appended to,
    not just the current session epoch of each key, and never runs the scalar
    finalize on a trace key (its epochs are named <epoch>__t<gen>)."""
    inner, fs = _flaky(tmp_path)
    w = StoreWriter(fs, chunk=256, clock=FakeClock())
    first = w._epoch
    w.feed(_scalars("d/a", range(1000)) + _scalars("d/b", range(10)))
    w.flush_all()
    w._epoch = first + "-next"                   # a later epoch for the same keys
    w.feed(_scalars("d/a", range(1000, 1100)))
    x = np.linspace(1.0, 50.0, 16)
    w.feed([Reading("d", "spec", T0 + i, Trace(x=x, y=np.full(16, float(i)))) for i in range(3)])
    with caplog.at_level(logging.WARNING, logger="ferrodac.store.writer"):
        w.stop()
    assert w._written == {("d/a", first), ("d/b", first), ("d/a", first + "-next")}
    assert sorted(fs.finalized) == sorted(w._written)     # nothing for the trace key
    for key, ep in w._written:
        a = zarr_epoch(tmp_path / "store.zarr", key, ep).attrs
        assert a["dirty"] is False, (key, ep)
    assert zarr_epoch(tmp_path / "store.zarr", "d/a", first).attrs["levels"] >= 1
    assert not [r for r in caplog.records if r.name == "ferrodac.store.writer"]
    assert w.stats()["rollup_errors"] == 0
    assert len(inner.read_raw_trace("d/spec", T0 - 1, T0 + 10)[0][0]) == 3


# -- one epoch per app launch (SI-12 decision) -----------------------------------
def _launch(monkeypatch, path, wall):
    """A fresh ZarrStore + StoreWriter on ``path``, as an app launched at wall-clock
    ``wall`` builds them (the writer names its epoch from time.time() at init)."""
    with monkeypatch.context() as m:
        m.setattr("ferrodac.store.writer.time",
                  SimpleNamespace(time=lambda: wall, monotonic=time.monotonic))
        store = ZarrStore(path)
        return store, StoreWriter(store, clock=FakeClock())


@pytest.mark.parametrize("pause", [120.0, 5.0])
def test_each_launch_writes_its_own_epoch(monkeypatch, tmp_path, pause):
    """Decided (SI-12): one epoch per app launch; continuing the previous launch's
    epoch waits for incremental rollups. A second writer lifecycle on the same
    store opens a new epoch, the first launch's epoch keeps its n (the hub's
    (source, epoch) sync identity is untouched), and the restart stays a
    coverage gap. A 120 s pause would also be cut inside one epoch; a 5 s pause
    at a 1 s cadence is under the in-epoch gap threshold (30 s), so only the
    epoch boundary breaks it."""
    path = str(tmp_path / "store.zarr")
    _s1, first = _launch(monkeypatch, path, T0)
    first.feed(_scalars("d/a", range(10)))
    first.stop()
    t2 = 9.0 + pause                              # first sample of the second launch
    store, second = _launch(monkeypatch, path, T0 + t2)
    second.feed(_scalars("d/a", [t2 + i for i in range(10)]))
    second.stop()
    assert first._epoch != second._epoch
    lengths = {ep: n for (key, ep), n in store.epoch_lengths().items() if key == "d/a"}
    assert lengths == {first._epoch: 10, second._epoch: 10}
    assert store.coverage("d/a") == [(T0, T0 + 9.0), (T0 + t2, T0 + t2 + 9.0)]
    want = [T0 + i for i in range(10)] + [T0 + t2 + i for i in range(10)]
    assert _rows(store, "d/a")[0] == want
