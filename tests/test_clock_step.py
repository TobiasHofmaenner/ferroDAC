"""HistoryBuffer (the RAM hot tier) ingest, and the clock-step policy of both
live sinks: which readings they keep and how, when a source's timestamps step
backwards.

StoreWriter rolls the key to a new epoch on a strictly backward step (at most
``max_rolls`` per key, then drops and counts), so every stored epoch keeps
non-decreasing times; HistoryBuffer restarts the key's ring, so it stays sorted
and bounded. Qt-free (numpy + zarr); the writer runs on a FakeClock, so only the
chunk size and flush_all decide when it flushes.
"""

import threading

import numpy as np
import zarr
from faults import FakeClock

from ferrodac.core.history import HistoryBuffer
from ferrodac.core.reading import Reading
from ferrodac.core.trace import Trace
from ferrodac.store import StoreWriter, ZarrStore

T0 = 1_700_000_000.0


def test_history_accepts_numpy_scalars():
    """numpy scalar readings land in the ring as plain floats (they used to be
    dropped by an `isinstance(v, (int, float))` check, np.float64 aside)."""
    h = HistoryBuffer()
    h.feed([Reading("d", "f32", T0, np.float32(1.5)),
            Reading("d", "i64", T0 + 1, np.int64(3)),
            Reading("d", "b", T0 + 2, np.bool_(True)),
            Reading("d", "c", T0 + 3, np.complex64(1)),
            Reading("d", "s", T0 + 4, "n/a")])
    f32 = h.slice("d/f32", T0 - 1, T0 + 10)
    i64 = h.slice("d/i64", T0 - 1, T0 + 10)
    b = h.slice("d/b", T0 - 1, T0 + 10)
    assert f32 == [(T0, 1.5, 0)]
    assert i64 == [(T0 + 1, 3.0, 0)]
    assert b == [(T0 + 2, 1.0, 0)]
    for (_t, v, _s) in f32 + i64 + b:
        assert type(v) is float
    assert h.slice("d/c", T0 - 1, T0 + 10) == []
    assert h.slice("d/s", T0 - 1, T0 + 10) == []
    assert sorted(h.keys()) == ["d/b", "d/f32", "d/i64"]


def test_history_skips_unconvertible_reals_without_dropping_the_batch():
    """np.timedelta64 (a numbers.Integral) and a huge int (float() overflows) are
    skipped without raising; the good reading in the same batch is kept."""
    h = HistoryBuffer()
    h.feed([Reading("d", "td", T0, np.timedelta64(5, "s")),
            Reading("d", "big", T0 + 1, 10**400),
            Reading("e", "ok", T0 + 2, 2.5)])
    assert h.slice("e/ok", T0 - 1, T0 + 10) == [(T0 + 2, 2.5, 0)]
    assert h.slice("d/td", T0 - 1, T0 + 10) == []
    assert h.slice("d/big", T0 - 1, T0 + 10) == []
    assert sorted(h.keys()) == ["e/ok"]


# -- StoreWriter: a backward clock step rolls the key's epoch ----------------------
def _raw_epochs(store, key) -> dict:
    """{epoch: (attrs, committed t)} of ``key`` through a fresh raw zarr root (no
    store caches), in the order the source lists its epochs. Under the store's lock,
    like every read of the app: the rollup worker may be writing the epoch a roll just
    closed, and Windows does not open a file that is being replaced."""
    out = {}
    with store._lock:
        g = zarr.open_group(store=store.path, mode="r")[ZarrStore._gname(key)]
        for ep in g.attrs.get("epochs", []):
            eg = g[ep]
            a = dict(eg.attrs)
            out[ep] = (a, np.asarray(eg["t"][:int(a.get("n", 0))]))
    return out


def _feed(w, key, ts, vs, step=100):
    dev, src = key.split("/", 1)
    rs = [Reading(dev, src, float(t), float(v)) for t, v in zip(ts, vs, strict=True)]
    for i in range(0, len(rs), step):            # the pump delivers batches
        w.feed(rs[i:i + step])


def test_writer_rolls_epoch_on_backward_step(tmp_path):
    """20 min at 10 Hz, a 10 min step back, 10 more min: the writer continues the
    source in a second epoch (both exactly as stamped), so each epoch's raw t is
    non-decreasing and neither is flagged nonmono; windows inside the overlap
    read the sorted union of both, and coverage spans both epochs."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, clock=FakeClock())
    key = "d/p"
    ta = T0 + np.arange(12_000) * 0.1                # 20 min
    va = np.arange(12_000, dtype="f8")
    tb = T0 + 600.05 + np.arange(6_000) * 0.1        # back 10 min, 10 min more,
    vb = 1e6 + np.arange(6_000, dtype="f8")          # interleaved with the first
    _feed(w, key, ta, va)
    _feed(w, key, tb, vb)
    assert w.flush_all() == []
    eps = _raw_epochs(store, key)
    assert list(eps) == [w._epoch, f"{w._epoch}-c1"]
    for ep, (a, t) in eps.items():
        assert np.all(np.diff(t) >= 0), ep
        assert not a.get("nonmono"), ep
    np.testing.assert_array_equal(eps[w._epoch][1], ta)
    np.testing.assert_array_equal(eps[f"{w._epoch}-c1"][1], tb)
    st = w.stats()
    assert st["clock_steps"] == 1 and st["ooo_dropped"] == 0

    t_all = np.concatenate([ta, tb])
    v_all = np.concatenate([va, vb])
    rng = np.random.default_rng(5)
    for _ in range(30):                              # windows inside the overlap
        a, b = np.sort(rng.uniform(T0 + 600.0, T0 + 1200.0, 2))
        m = (t_all >= a) & (t_all <= b)
        order = np.argsort(t_all[m], kind="stable")
        t, v = store.read_raw(key, a, b)
        np.testing.assert_array_equal(t, t_all[m][order])
        np.testing.assert_array_equal(v, v_all[m][order])

    cov = store.coverage(key)
    for lo_t, hi_t in ((ta[0], ta[-1]), (tb[0], tb[-1])):
        assert any(lo <= lo_t and hi_t <= hi for lo, hi in cov), (lo_t, hi_t, cov)
    w.stop()


def test_equal_timestamps_do_not_roll(tmp_path):
    """Equal timestamps are legal (only a STRICTLY backward step rolls): one
    epoch, both samples persisted."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, clock=FakeClock())
    w.feed([Reading("d", "p", T0, 1.0), Reading("d", "p", T0, 2.0)])
    assert w.flush_all() == []
    eps = _raw_epochs(store, "d/p")
    assert list(eps) == [w._epoch]
    t, v = store.read_raw("d/p", T0 - 1, T0 + 1)
    assert t.tolist() == [T0, T0] and v.tolist() == [1.0, 2.0]
    assert w.stats()["clock_steps"] == 0
    w.stop()


def test_roll_cap_then_drop(tmp_path):
    """max_rolls=2 and timestamps that alternate between two clocks: the first
    two backward steps roll (three epochs in all), every later out-of-order
    reading is dropped and counted in ooo_dropped; every epoch stays sorted."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, clock=FakeClock(), max_rolls=2)
    ts = []
    for k in range(10):                              # T0+100, T0, T0+101, T0+1, ...
        ts += [T0 + 100 + k, T0 + k]
    w.feed([Reading("d", "p", t, float(i)) for i, t in enumerate(ts)])
    assert w.flush_all() == []
    eps = _raw_epochs(store, "d/p")
    assert list(eps) == [w._epoch, f"{w._epoch}-c1", f"{w._epoch}-c2"]
    for ep, (a, t) in eps.items():
        assert np.all(np.diff(t) >= 0) and not a.get("nonmono"), ep
    assert eps[w._epoch][1].tolist() == [T0 + 100]
    assert eps[f"{w._epoch}-c1"][1].tolist() == [T0, T0 + 101]
    assert eps[f"{w._epoch}-c2"][1].tolist() == [T0 + 1] + [T0 + 100 + k for k in range(2, 10)]
    st = w.stats()
    assert st["clock_steps"] == 2
    assert st["ooo_dropped"] == 8                    # the lows T0+2 .. T0+9
    w.stop()


def test_rolled_epochs_finalized_on_stop(tmp_path):
    """After a clock step, stop() leaves both epochs finalized (dirty False)."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, chunk=256, clock=FakeClock())
    _feed(w, "d/p", T0 + np.arange(1000.0), np.arange(1000.0))
    _feed(w, "d/p", T0 + 500.5 + np.arange(1000.0), np.arange(1000.0))
    w.stop()
    eps = _raw_epochs(store, "d/p")
    assert list(eps) == [w._epoch, f"{w._epoch}-c1"]
    for ep, (a, _t) in eps.items():
        assert a["dirty"] is False, ep


def test_closed_epoch_rollup_queued_once_flushed(tmp_path):
    """The epoch a roll closes gets its final rollup from the rollup worker as
    soon as its last pending samples are flushed, without waiting for stop();
    the live epoch is not finalized."""
    store = ZarrStore(str(tmp_path / "store.zarr"))
    done, ev = [], threading.Event()
    orig = store.finalize_rollups

    def finalize(key, epoch=None):
        orig(key, epoch)
        done.append((key, epoch))
        ev.set()

    store.finalize_rollups = finalize
    w = StoreWriter(store, chunk=256, clock=FakeClock())
    _feed(w, "d/p", T0 + np.arange(1000.0), np.arange(1000.0))
    _feed(w, "d/p", T0 + 500.5 + np.arange(10.0), np.arange(10.0))
    assert done == []                                # the old tail (232) is still pending
    assert w.flush_all() == []
    assert ev.wait(10.0)
    assert done == [("d/p", w._epoch)]
    w.stop()


def test_trace_backward_step_rolls_trace_epoch(tmp_path):
    """A trace source whose scan times step back continues in a '-c1__t0'
    epoch (same axis, so the same generation); read_raw_trace returns both
    blocks exactly as fed, neither flagged nonmono."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, clock=FakeClock())
    x = np.linspace(1.0, 50.0, 32)
    ta = T0 + np.arange(10.0)
    tb = T0 + 4.5 + np.arange(10.0)
    ya = np.arange(10.0)[:, None] + np.zeros(32)
    yb = 100.0 + np.arange(10.0)[:, None] + np.zeros(32)
    for t, y in zip(ta, ya, strict=True):
        w.feed([Reading("d", "spec", float(t), Trace(x=x, y=y))])
    for t, y in zip(tb, yb, strict=True):
        w.feed([Reading("d", "spec", float(t), Trace(x=x, y=y))])
    assert w.flush_all() == []
    eps = _raw_epochs(store, "d/spec")
    assert list(eps) == [f"{w._epoch}__t0", f"{w._epoch}-c1__t0"]
    for ep, (a, _t) in eps.items():
        assert not a.get("nonmono"), ep
    blocks = store.read_raw_trace("d/spec", T0 - 1, T0 + 20)
    assert len(blocks) == 2
    for (bt, by, bx), (t, y) in zip(blocks, ((ta, ya), (tb, yb)), strict=True):
        np.testing.assert_array_equal(bt, t)
        np.testing.assert_array_equal(by, y)
        np.testing.assert_array_equal(bx, x)
    assert w.stats()["clock_steps"] == 1
    w.stop()


# -- HistoryBuffer: a backward step restarts the ring ----------------------------
def test_history_backward_step_restarts_ring():
    """Readings stamped before the ring's newest restart the key's ring on the
    new clock: span() starts at the post-step t and slice() stays sorted."""
    h = HistoryBuffer(window_s=300.0)
    h.feed([Reading("d", "p", T0 + i, float(i)) for i in range(100)])
    h.feed([Reading("d", "p", T0 + 50.5 + i, float(i)) for i in range(10)])
    assert h.span("d/p") == (T0 + 50.5, T0 + 59.5)
    got = [t for (t, _v, _s) in h.slice("d/p", T0 - 1e6, T0 + 1e6)]
    assert got == sorted(got)
    assert got == [T0 + 50.5 + i for i in range(10)]


def test_history_future_stamp_bounded():
    """One reading stamped a day ahead used to block eviction from the front, so
    the ring grew without bound (6001 entries against a nominal 3000). The next
    normal reading restarts the ring, which then stays bounded by the window."""
    h = HistoryBuffer(window_s=300.0)
    t = T0 + np.arange(3000) * 0.1
    h.feed([Reading("d", "p", float(x), 1.0) for x in t])
    h.feed([Reading("d", "p", float(t[-1]) + 86_400.0, 2.0)])
    t2 = t[-1] + 0.1 + np.arange(6000) * 0.1
    for i in range(0, 6000, 100):
        h.feed([Reading("d", "p", float(x), 3.0) for x in t2[i:i + 100]])
    got = [e[0] for e in h.slice("d/p", -np.inf, np.inf)]
    assert len(got) <= 3001
    assert got == sorted(got)
    assert h.span("d/p")[1] == float(t2[-1])


def test_history_skips_partial_readings():
    """A partial (preview) reading is not a sample: it never enters the ring."""
    h = HistoryBuffer()
    h.feed([Reading("d", "p", T0, 1.0, partial=True), Reading("d", "p", T0 + 1, 2.0)])
    assert h.slice("d/p", T0 - 1, T0 + 10) == [(T0 + 1, 2.0, 0)]


def test_non_finite_timestamp_never_poisons_the_clock_check(tmp_path):
    """A NaN (or inf) timestamp is not a sample: it is counted in errors and
    never persisted, and it does not become the key's last accepted time (t <
    nan is always False, which would silently disable the roll for good): the
    reading after it still rolls the epoch on its backward step. Scalar and
    trace paths alike."""
    path = tmp_path / "store.zarr"
    store = ZarrStore(str(path))
    w = StoreWriter(store, clock=FakeClock())
    w.feed([Reading("d", "p", T0 + 5.0, 1.0),
            Reading("d", "p", float("nan"), 2.0),
            Reading("d", "p", float("inf"), 3.0),
            Reading("d", "p", T0, 4.0)])
    x = np.linspace(1.0, 50.0, 8)
    w.feed([Reading("d", "spec", T0 + 5.0, Trace(x=x, y=np.ones(8))),
            Reading("d", "spec", float("nan"), Trace(x=x, y=np.ones(8))),
            Reading("d", "spec", T0, Trace(x=x, y=2 * np.ones(8)))])
    assert w.flush_all() == []
    st = w.stats()
    assert st["errors"] == 3 and st["clock_steps"] == 2 and st["ooo_dropped"] == 0
    eps = _raw_epochs(store, "d/p")
    assert list(eps) == [w._epoch, f"{w._epoch}-c1"]
    assert eps[w._epoch][1].tolist() == [T0 + 5.0]
    assert eps[f"{w._epoch}-c1"][1].tolist() == [T0]
    t, v = store.read_raw("d/p", T0 - 1, T0 + 10)
    assert t.tolist() == [T0, T0 + 5.0] and v.tolist() == [4.0, 1.0]
    teps = _raw_epochs(store, "d/spec")
    assert list(teps) == [f"{w._epoch}__t0", f"{w._epoch}-c1__t0"]
    assert sum(len(b[0]) for b in store.read_raw_trace("d/spec", T0 - 1, T0 + 10)) == 2
    w.stop()
